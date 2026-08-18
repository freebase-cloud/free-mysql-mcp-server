# Examples — invoicing ledger

Three files, one dataset: a freelance invoicing ledger (`clients`, `invoices`, `line_items`,
`payments`) on MySQL 8.0.36.

```
invoice_ledger.py     Python 3.9+, stdlib only   → MCP tool calls
wire_query.sh         bash + curl (+ optional jq) → HTTP query API
client-configs.json   reference configs for 8 MCP clients
```

## 1. Environment

```bash
# MCP endpoint — the token is part of the path, so this string is a secret
export FREEBASE_MCP_URL="https://freebase.cloud/api/mcp/YOUR_TOKEN"
export FREEBASE_CONN="billing"        # connection name; MCP tools are prefixed with it

# For the bash script, which uses the HTTP query API rather than MCP
export FREEBASE_NAMESPACE="billing"   # database / namespace name from the dashboard
```

## 2. Create the schema and seed it

```bash
python3 examples/invoice_ledger.py --setup
```

That runs five DDL statements plus seed data, annotates the `invoices` table so a model knows
`total_cents` is minor units, and then prints four reports. Re-running it is safe: the DDL is
`CREATE TABLE IF NOT EXISTS` / `CREATE OR REPLACE VIEW`, and the seeds are `INSERT IGNORE` or
`ON DUPLICATE KEY UPDATE`.

Afterwards, reports only:

```bash
python3 examples/invoice_ledger.py
```

## 3. The same database from bash

```bash
chmod +x examples/wire_query.sh

./examples/wire_query.sh version
./examples/wire_query.sh describe invoices
./examples/wire_query.sh sql "SELECT reference, status, due_on FROM invoices ORDER BY due_on"
./examples/wire_query.sh check                 # three integrity assertions
./examples/wire_query.sh export clients > clients.sql
```

`check` is written to be dropped into CI: it looks for orphaned line items, overpaid invoices,
and due dates that precede their issue date.

## 4. Wire up an MCP client

Open `client-configs.json`, find your client, copy that one block into the file named in the
key. The `_gotchas` array at the bottom lists the config mistakes that account for most
"my MCP server won't connect" reports — `type` required in Claude Code, forbidden in Cursor,
`serverUrl` in Windsurf, `httpUrl` in Gemini CLI, and so on.

## What the schema demonstrates

- Integer minor units for money (`BIGINT` cents) — no `DECIMAL` rounding surprises, no floats.
- A `STORED` generated column so `line_items.amount_cents` cannot disagree with
  `quantity * unit_price_cents`.
- A view (`invoice_balances`) that derives outstanding balance instead of storing it.
- `UNIQUE KEY uq_processor_ref` plus `ON DUPLICATE KEY UPDATE` to make payment ingest
  idempotent when the processor retries a webhook.
- A `JSON` column (`invoices.notes`) for the per-client fields nobody wants a migration for.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `error: HTTP 404` from the Python script | `FREEBASE_MCP_URL` is wrong or the token was rotated |
| `unknown tool: billing_query` | your connection is not called `billing` — set `FREEBASE_CONN` |
| Python script prints tools but no rows | schema not created yet; run with `--setup` |
| `wire_query.sh: export needs jq` | install `jq`, or use `sql` and format the JSON yourself |
| Empty result from `describe` | `FREEBASE_NAMESPACE` points at a different database |
