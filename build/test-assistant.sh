#!/bin/bash
# SlothOS assistant deploy smoke test. Runs ON the device.
# Usage: test-assistant.sh "your question"
set -u
MSG="${1:-give me the system info}"
RESP=$(curl -s -X POST http://127.0.0.1:8446/api/chat \
    -H "Content-Type: application/json" \
    -d "{\"message\":\"$MSG\"}")
echo "RESP=$RESP"
JOB=$(echo "$RESP" | python3 -c "import sys,json;print(json.load(sys.stdin)['job_id'])")
echo "JOB=$JOB"
for i in $(seq 1 30); do
    sleep 8
    EVENTS=$(curl -s "http://127.0.0.1:8446/api/chat/jobs/$JOB/events?since=0")
    if [ -n "$EVENTS" ]; then
        echo "=== tick $i ($(echo "$EVENTS" | wc -l) events) ==="
        echo "$EVENTS"
    fi
    if echo "$EVENTS" | grep -q '"done"'; then
        echo "[finished at tick $i]"
        break
    fi
done
