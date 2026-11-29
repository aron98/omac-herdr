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
echo "SPAWN2 $(post /agents '{"branch":"helper-two","task":"INBOX: must never start"}')"
i=0
while [ $i -lt 60 ]; do
  case "$(curl -s -H "$H" "$B/agents")" in *'"denied"'*) echo "DENIED-OK"; break ;; esac
  sleep 2; i=$((i + 1))
done
echo "SCRIPT-DONE"
