#!/usr/bin/env bash
set -euo pipefail

HIVEGATE_URL="${HIVEGATE_URL:-http://localhost:8000}"
API_KEY="${HIVEGATE_API_KEY:-}"
AGENT_ID="${AGENT_ID:-db-assistant}"
TOOLBOX_URL="${TOOLBOX_URL:-http://localhost:5000/mcp}"

if [[ -z "$API_KEY" ]]; then
  echo "ERROR: Set HIVEGATE_API_KEY before running verify.sh" >&2
  exit 1
fi

echo "1. Registering MCP Toolbox server..."
curl -fsS -X POST "${HIVEGATE_URL}/v2/mcp-servers" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${API_KEY}" \
  -d "{
    \"id\": \"toolbox-db\",
    \"name\": \"MCP Toolbox DB\",
    \"type\": \"streamable-http\",
    \"url\": \"${TOOLBOX_URL}\",
    \"headers\": {\"X-HiveGate-Auth\": \"delegated-jwt\"}
  }" || true

echo "2. Querying Alice's customers..."
curl -fsS -X POST "${HIVEGATE_URL}/v2/agents/${AGENT_ID}/chat" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${API_KEY}" \
  -d '{
    "user_id": "alice",
    "session_id": "verify-alice",
    "message": "List my customers."
  }'

echo ""
echo "3. Querying Bob's customers..."
curl -fsS -X POST "${HIVEGATE_URL}/v2/agents/${AGENT_ID}/chat" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${API_KEY}" \
  -d '{
    "user_id": "bob",
    "session_id": "verify-bob",
    "message": "List my customers."
  }'

echo ""
echo "Verification requests completed."
