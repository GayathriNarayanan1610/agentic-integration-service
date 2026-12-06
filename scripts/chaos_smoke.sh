#!/usr/bin/env bash
# End-to-end chaos check with a real process kill.
#   1. start the API with a crash armed after the ticket insert
#   2. submit a high-value request, approve it -> crash fires mid-approval
#   3. kill -9 the server
#   4. start a fresh server; startup recovery resumes the orphaned run
#   5. verify: run completed, exactly one ticket, no second approval needed
# Needs DATABASE_URL pointing at a Postgres and the app's requirements installed.
set -euo pipefail
PORT=${PORT:-8765}
BASE="http://127.0.0.1:$PORT"
EXT="chaos-$(date +%s)-$RANDOM"
# Throwaway keys for this drill only: one requester, one approver.
export API_KEYS="chaos-req=chaos-intake:requester,chaos-appr=chaos-approver:approver"
REQ=(-H 'x-api-key: chaos-req')
APPR=(-H 'x-api-key: chaos-appr')

start() {
  env "$@" python -m uvicorn app.main:app --port "$PORT" --log-level warning >/tmp/chaos_api.log 2>&1 &
  PID=$!
  for _ in $(seq 1 50); do curl -sf "$BASE/healthz" >/dev/null && return; sleep 0.2; done
  echo "server did not start"; cat /tmp/chaos_api.log; exit 1
}

start LLM_MODE=mock RUN_LEASE_SECONDS=1 ALLOW_FAULT_INJECTION=true FAULT_INJECT=after_ticket_insert
RUN=$(curl -s -X POST "$BASE/agent/runs" "${REQ[@]}" -H 'content-type: application/json' \
  -d "{\"support_request\":{\"external_id\":\"$EXT\",\"customer_id\":\"C-1001\",\"subject\":\"Cannot log in\",\"message\":\"500 on login\"}}")
RUN_ID=$(echo "$RUN" | python -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')
echo "run $RUN_ID: $(echo "$RUN" | python -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
curl -s -o /dev/null -w "approve -> HTTP %{http_code} (crash fired)\n" -X POST "$BASE/agent/runs/$RUN_ID/approve" \
  "${APPR[@]}" -H 'content-type: application/json' -d '{"approved":true}' || true
kill -9 "$PID"; wait "$PID" 2>/dev/null || true
echo "server killed with SIGKILL"
sleep 1.5  # let the lease expire

start LLM_MODE=mock RUN_LEASE_SECONDS=1 RECOVER_ON_STARTUP=true
for _ in $(seq 1 25); do
  STATUS=$(curl -s "${REQ[@]}" "$BASE/agent/runs/$RUN_ID" | python -c 'import json,sys; print(json.load(sys.stdin)["status"])')
  [ "$STATUS" = "completed" ] && break; sleep 0.2
done
FINAL=$(curl -s "${REQ[@]}" "$BASE/agent/runs/$RUN_ID")
AUDIT=$(curl -s "${REQ[@]}" "$BASE/agent/runs/$RUN_ID/audit")
kill "$PID"
python - "$FINAL" "$AUDIT" <<'PY'
import json, sys
final, audit = json.loads(sys.argv[1]), json.loads(sys.argv[2])
types = [e["event_type"] for e in audit["events"]]
path = next(e["data"]["path"] for e in audit["events"] if e["event_type"] == "run_recovered")
checks = {
    "status completed": final["status"] == "completed",
    "exactly one ticket": len(final["tickets"]) == 1,
    "one approval decision": types.count("approval_resolved") == 1,
    "recovered after restart": "run_recovered" in types,
}
for k, v in checks.items():
    print(("PASS " if v else "FAIL ") + k)
print("recovery path:", path, "| events:", len(types))
sys.exit(0 if all(checks.values()) else 1)
PY
