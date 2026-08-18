#!/usr/bin/env python3
# freebase.cloud — free cloud databases, MCP-ready: https://freebase.cloud
"""invoice_ledger.py — build and query a freelance invoicing ledger on a
freebase.cloud MySQL 8.0.36 instance, entirely over MCP.

Standard library only: urllib + json. No pip install.

    export FREEBASE_MCP_URL="https://freebase.cloud/api/mcp/YOUR_TOKEN"
    export FREEBASE_CONN="billing"        # your connection name
    python3 examples/invoice_ledger.py --setup      # DDL + seed rows
    python3 examples/invoice_ledger.py              # reports only

Money is stored as integer minor units (EUR cents). Nothing here uses floats.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

ENDPOINT = os.environ.get("FREEBASE_MCP_URL")
CONN = os.environ.get("FREEBASE_CONN", "billing")
PROTOCOL_VERSION = "2026-07-28"


class MCPError(RuntimeError):
    pass


class MCPSession:
    """Minimal JSON-RPC 2.0 client for MCP over Streamable HTTP."""

    def __init__(self, endpoint: str) -> None:
        self.endpoint = endpoint
        self.session_id: str | None = None
        self._next_id = 0

    # -- transport ---------------------------------------------------------
    def _post(self, payload: dict, expect_reply: bool = True) -> dict | None:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.endpoint, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        if self.session_id:
            req.add_header("Mcp-Session-Id", self.session_id)

        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                body = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:  # 4xx/5xx carry a useful body
            raise MCPError(f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')}") from None

        if not expect_reply or not body.strip():
            return None
        return _parse_sse(body) if "text/event-stream" in ctype else json.loads(body)

    def request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        reply = self._post(
            {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}}
        )
        if reply is None:
            raise MCPError(f"{method}: empty response")
        if "error" in reply:
            err = reply["error"]
            raise MCPError(f"{method}: {err.get('code')} {err.get('message')}")
        return reply.get("result", {})

    def notify(self, method: str, params: dict | None = None) -> None:
        self._post({"jsonrpc": "2.0", "method": method, "params": params or {}}, expect_reply=False)

    # -- MCP ---------------------------------------------------------------
    def handshake(self) -> None:
        self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "invoice-ledger", "version": "1.0.0"},
            },
        )
        self.notify("notifications/initialized")

    def call_tool(self, name: str, arguments: dict) -> str:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        return "\n".join(parts).strip()

    def sql(self, statement: str) -> str:
        return self.call_tool(f"{CONN}_query", {"query": " ".join(statement.split())})


def _parse_sse(body: str) -> dict | None:
    for line in body.splitlines():
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if chunk:
                parsed = json.loads(chunk)
                if "result" in parsed or "error" in parsed:
                    return parsed
    return None


# ---------------------------------------------------------------------------
# Schema: clients / invoices / line_items / payments
# ---------------------------------------------------------------------------

DDL = [
    """
    CREATE TABLE IF NOT EXISTS clients (
      client_id     INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
      legal_name    VARCHAR(160) NOT NULL,
      contact_email VARCHAR(190) NOT NULL,
      vat_number    VARCHAR(32)  NULL,
      payment_terms SMALLINT UNSIGNED NOT NULL DEFAULT 30,
      country_code  CHAR(2)      NOT NULL DEFAULT 'IE',
      created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE KEY uq_clients_email (contact_email)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS invoices (
      invoice_id  INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
      client_id   INT UNSIGNED NOT NULL,
      reference   VARCHAR(24)  NOT NULL,
      status      ENUM('draft','sent','paid','void') NOT NULL DEFAULT 'draft',
      issued_on   DATE         NOT NULL,
      due_on      DATE         NOT NULL,
      currency    CHAR(3)      NOT NULL DEFAULT 'EUR',
      total_cents BIGINT       NOT NULL DEFAULT 0,
      tax_cents   BIGINT       NOT NULL DEFAULT 0,
      notes       JSON         NULL,
      UNIQUE KEY uq_invoice_ref (reference),
      KEY idx_invoice_status_due (status, due_on),
      CONSTRAINT fk_invoice_client FOREIGN KEY (client_id)
        REFERENCES clients (client_id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS line_items (
      line_id          BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
      invoice_id       INT UNSIGNED NOT NULL,
      description      VARCHAR(255) NOT NULL,
      quantity         DECIMAL(9,2) NOT NULL DEFAULT 1.00,
      unit_price_cents BIGINT       NOT NULL,
      amount_cents     BIGINT AS (CAST(quantity * unit_price_cents AS SIGNED)) STORED,
      KEY idx_line_invoice (invoice_id),
      CONSTRAINT fk_line_invoice FOREIGN KEY (invoice_id)
        REFERENCES invoices (invoice_id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS payments (
      payment_id    BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
      invoice_id    INT UNSIGNED NOT NULL,
      processor_ref VARCHAR(64)  NOT NULL,
      paid_cents    BIGINT       NOT NULL,
      received_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
      method        VARCHAR(24)  NOT NULL DEFAULT 'sepa',
      UNIQUE KEY uq_processor_ref (processor_ref),
      CONSTRAINT fk_payment_invoice FOREIGN KEY (invoice_id)
        REFERENCES invoices (invoice_id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    # Balance is derived, never stored.
    """
    CREATE OR REPLACE VIEW invoice_balances AS
    SELECT i.invoice_id,
           i.reference,
           c.legal_name,
           i.status,
           i.due_on,
           i.total_cents,
           COALESCE(p.paid_cents, 0)                    AS paid_cents,
           i.total_cents - COALESCE(p.paid_cents, 0)    AS balance_cents
    FROM invoices i
    JOIN clients c USING (client_id)
    LEFT JOIN (SELECT invoice_id, SUM(paid_cents) AS paid_cents
               FROM payments GROUP BY invoice_id) p USING (invoice_id)
    """,
]

SEED = [
    """
    INSERT IGNORE INTO clients (legal_name, contact_email, vat_number, payment_terms, country_code) VALUES
      ('Halloran Architecture Ltd', 'accounts@halloran-arch.example',  'IE4821991T', 30, 'IE'),
      ('Nordvind Studio AS',        'faktura@nordvind.example',        'NO993811224',14, 'NO'),
      ('Petrichor Coffee Roasters', 'finance@petrichor.example',       NULL,          45, 'IE'),
      ('Kestrel Analytics GmbH',    'rechnung@kestrel-analytics.example','DE811299330',30,'DE')
    """,
    """
    INSERT IGNORE INTO invoices (client_id, reference, status, issued_on, due_on, total_cents, tax_cents, notes)
    SELECT c.client_id, v.reference, v.status, v.issued_on,
           DATE_ADD(v.issued_on, INTERVAL c.payment_terms DAY),
           v.total_cents, v.tax_cents, v.notes
    FROM (
      SELECT 'accounts@halloran-arch.example' AS email, '2026-0141' AS reference, 'paid' AS status,
             DATE_SUB(CURDATE(), INTERVAL 96 DAY) AS issued_on, 214000 AS total_cents, 40000 AS tax_cents,
             JSON_OBJECT('po','HA-77120') AS notes
      UNION ALL SELECT 'accounts@halloran-arch.example','2026-0163','sent',
             DATE_SUB(CURDATE(), INTERVAL 41 DAY), 145000, 27100, JSON_OBJECT('po','HA-77455')
      UNION ALL SELECT 'faktura@nordvind.example','2026-0170','sent',
             DATE_SUB(CURDATE(), INTERVAL 27 DAY),  89000, 16600, NULL
      UNION ALL SELECT 'finance@petrichor.example','2026-0175','sent',
             DATE_SUB(CURDATE(), INTERVAL 12 DAY),  27500,  5100, JSON_OBJECT('project','roastery fitout')
      UNION ALL SELECT 'rechnung@kestrel-analytics.example','2026-0181','draft',
             CURDATE(), 321000, 60900, NULL
    ) v
    JOIN clients c ON c.contact_email = v.email
    """,
    """
    INSERT IGNORE INTO line_items (invoice_id, description, quantity, unit_price_cents)
    SELECT i.invoice_id, v.description, v.quantity, v.unit_price_cents
    FROM (
      SELECT '2026-0141' AS reference, 'Concept design, phase 1' AS description, 12.00 AS quantity, 12500 AS unit_price_cents
      UNION ALL SELECT '2026-0141','Site survey',            2.00,  17000
      UNION ALL SELECT '2026-0163','Detail drawings',       10.00,  12500
      UNION ALL SELECT '2026-0170','Brand system audit',     8.00,  11125
      UNION ALL SELECT '2026-0175','Espresso bar layout',    5.00,   5500
      UNION ALL SELECT '2026-0181','Data pipeline retainer',24.00,  13375
    ) v
    JOIN invoices i ON i.reference = v.reference
    """,
    """
    INSERT INTO payments (invoice_id, processor_ref, paid_cents, method)
    SELECT i.invoice_id, 'sepa_9f31c2', 214000, 'sepa'
    FROM invoices i WHERE i.reference = '2026-0141'
    ON DUPLICATE KEY UPDATE paid_cents = VALUES(paid_cents)
    """,
]

REPORTS: list[tuple[str, str]] = [
    (
        "receivables ageing",
        """
        SELECT CASE
                 WHEN due_on >= CURDATE()                                        THEN 'current'
                 WHEN due_on >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)             THEN '1-30 days'
                 WHEN due_on >= DATE_SUB(CURDATE(), INTERVAL 60 DAY)             THEN '31-60 days'
                 ELSE '60+ days'
               END                                     AS bucket,
               COUNT(*)                                AS invoices,
               FORMAT(SUM(balance_cents) / 100, 2)     AS outstanding
        FROM invoice_balances
        WHERE status = 'sent' AND balance_cents > 0
        GROUP BY bucket
        ORDER BY MIN(due_on)
        """,
    ),
    (
        "revenue by client, running total",
        """
        SELECT c.legal_name,
               FORMAT(SUM(i.total_cents) / 100, 2) AS invoiced,
               FORMAT(SUM(SUM(i.total_cents)) OVER (ORDER BY SUM(i.total_cents) DESC) / 100, 2)
                                                   AS running_total
        FROM invoices i
        JOIN clients c USING (client_id)
        WHERE i.status <> 'void'
        GROUP BY c.legal_name
        ORDER BY SUM(i.total_cents) DESC
        """,
    ),
    (
        "line totals vs invoice header (should be empty)",
        """
        SELECT i.reference,
               i.total_cents,
               SUM(li.amount_cents) + i.tax_cents AS computed
        FROM invoices i
        JOIN line_items li USING (invoice_id)
        GROUP BY i.reference, i.total_cents, i.tax_cents
        HAVING computed <> i.total_cents
        """,
    ),
    (
        "invoices overdue right now",
        """
        SELECT reference, legal_name, due_on,
               DATEDIFF(CURDATE(), due_on)     AS days_late,
               FORMAT(balance_cents / 100, 2)  AS owed
        FROM invoice_balances
        WHERE status = 'sent' AND balance_cents > 0 AND due_on < CURDATE()
        ORDER BY days_late DESC
        """,
    ),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", action="store_true", help="create tables and seed rows first")
    args = parser.parse_args()

    if not ENDPOINT:
        print("Set FREEBASE_MCP_URL to https://freebase.cloud/api/mcp/YOUR_TOKEN", file=sys.stderr)
        return 1

    session = MCPSession(ENDPOINT)
    session.handshake()

    tools = [t["name"] for t in session.request("tools/list").get("tools", [])]
    print("tools:", ", ".join(tools), "\n")

    if args.setup:
        for statement in DDL + SEED:
            session.sql(statement)
        session.call_tool(
            f"{CONN}_annotate_table",
            {
                "table": "invoices",
                "description": (
                    "total_cents and tax_cents are EUR cents as integers, never floats. "
                    "status is one of draft/sent/paid/void. due_on = issued_on + the client's "
                    "payment_terms in days. Outstanding balance lives in the invoice_balances "
                    "view, not in this table."
                ),
            },
        )
        print("schema applied\n")

    print("tables:", session.call_tool(f"{CONN}_list_tables", {}), "\n")

    for title, statement in REPORTS:
        print(f"— {title} —")
        print(session.sql(statement) or "(no rows)")
        print()

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except MCPError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
