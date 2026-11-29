# Run by the fake parent agent inside the sandbox (.fake-script): what a real agent would do
# with the herdr-bridge skill. Prints lines the e2e scenario looks for.
B="${OMAC_HERDR_BRIDGE_BASE:-$OMAC_G_HERDR_BRIDGE_BASE}"
H="X-Omac-Facade-Token: $OMAC_FACADE_TOKEN"
post() { curl -s -H "$H" -H 'Content-Type: application/json' "$B$1" -d "$2"; }
echo "SPAWN1 $(post /agents '{"branch":"helper-one","task":"INBOX: hello from the helper"}')"
i=0
while [ $i -lt 60 ]; do
  m=$(curl -s -H "$H" "$B/inbox")
  case "$m" in *hello*) echo "INBOX $m"; break ;; esac
  sleep 2; i=$((i + 1))
done
echo "LIST $(curl -s -H "$H" "$B/agents")"
S1=$(curl -s -H "$H" "$B/agents")
ID=$(echo "$S1" | sed -n 's/.*"id": "\([a-z0-9]*\)".*/\1/p' | head -1)
sleep 20   # let the e2e scenario look at the running helper first
echo "STOP1 $(post "/agents/$ID/stop" '{"remove_worktree": true}')"
echo "SPAWN2 $(post /agents '{"branch":"helper-two","task":"INBOX: must never start"}')"
i=0
while [ $i -lt 60 ]; do
  case "$(curl -s -H "$H" "$B/agents")" in *'"denied"'*) echo "DENIED-OK"; break ;; esac
  sleep 2; i=$((i + 1))
done
echo "SCRIPT-DONE"
