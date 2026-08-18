#!/usr/bin/env bash
# freebase.cloud — free cloud databases, MCP-ready: https://freebase.cloud
# wire_query.sh — run MySQL statements against a freebase.cloud instance from
# bash, using the HTTP query API. No MySQL client, no Python, no drivers.
#
#   export FREEBASE_NAMESPACE="billing"     # the namespace / database from the dashboard
#
#   ./examples/wire_query.sh version
#   ./examples/wire_query.sh sql "SELECT reference, status FROM invoices LIMIT 5"
#   ./examples/wire_query.sh describe invoices
#   ./examples/wire_query.sh export clients > clients.sql
#   ./examples/wire_query.sh check
#
# Requires: curl. jq is used for pretty output when present, and skipped when not.

set -euo pipefail

API="${FREEBASE_API:-https://freebase.cloud/api/wire/query}"
NAMESPACE="${FREEBASE_NAMESPACE:?set FREEBASE_NAMESPACE to your database name}"

have_jq() { command -v jq >/dev/null 2>&1; }

# Send one statement. Everything else in this script is built on top of it.
run_sql() {
  local statement="$1"
  local payload
  payload=$(
    if have_jq; then
      jq -nc --arg ns "$NAMESPACE" --arg q "$statement" \
        '{namespace:$ns, protocol:"mysql", query:$q}'
    else
      # Minimal manual escaping for the no-jq path: quotes and backslashes only.
      local escaped=${statement//\\/\\\\}
      escaped=${escaped//\"/\\\"}
      escaped=${escaped//$'\n'/ }
      printf '{"namespace":"%s","protocol":"mysql","query":"%s"}' "$NAMESPACE" "$escaped"
    fi
  )

  curl --silent --show-error --fail-with-body \
       --request POST "$API" \
       --header 'Content-Type: application/json' \
       --data "$payload"
}

pretty() {
  if have_jq; then jq '.'; else cat; fi
}

cmd_version() {
  run_sql "SELECT VERSION() AS server, @@default_storage_engine AS engine, @@character_set_server AS charset" | pretty
}

cmd_sql() {
  local statement="${1:?usage: sql \"SELECT ...\"}"
  run_sql "$statement" | pretty
}

cmd_describe() {
  local table="${1:?usage: describe <table>}"
  run_sql "SELECT column_name, column_type, is_nullable, column_key, extra
           FROM information_schema.columns
           WHERE table_schema = DATABASE() AND table_name = '${table}'
           ORDER BY ordinal_position" | pretty
}

# Dump a table as INSERT statements. Rough and cheerful — good enough to move a
# lookup table between environments, not a replacement for a real backup.
cmd_export() {
  local table="${1:?usage: export <table>}"
  have_jq || { echo "export needs jq" >&2; exit 127; }

  local rows
  rows=$(run_sql "SELECT * FROM \`${table}\`")

  printf -- '-- %s, exported %s\n' "$table" "$(date -u +%FT%TZ)"
  echo "$rows" | jq -r --arg t "$table" --arg q "'" '
    (if type == "object" then (.rows // .data // []) else . end)
    | if type == "array" then . else [] end
    | .[]
    | "INSERT INTO `\($t)` ("
      + ([keys_unsorted[] | "`\(.)`"] | join(", "))
      + ") VALUES ("
      + ([.[] | if . == null then "NULL"
                elif type == "number" then tostring
                else $q + (tostring | gsub($q; $q + $q)) + $q end] | join(", "))
      + ");"
  '
}

# Cheap data-integrity pass you can run from CI.
cmd_check() {
  echo "== orphan line items =="
  run_sql "SELECT COUNT(*) AS orphans FROM line_items li
           LEFT JOIN invoices i USING (invoice_id) WHERE i.invoice_id IS NULL" | pretty

  echo "== overpaid invoices =="
  run_sql "SELECT reference, total_cents, paid_cents FROM invoice_balances
           WHERE paid_cents > total_cents" | pretty

  echo "== invoices due before they were issued =="
  run_sql "SELECT reference, issued_on, due_on FROM invoices WHERE due_on < issued_on" | pretty
}

case "${1:-help}" in
  version)  cmd_version ;;
  sql)      shift; cmd_sql "$@" ;;
  describe) shift; cmd_describe "$@" ;;
  export)   shift; cmd_export "$@" ;;
  check)    cmd_check ;;
  *)        sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//' ;;
esac
