#!/bin/bash
set -u
export DISPLAY=:0 HOME=/root GODOT_SILENCE_ROOT_WARNING=1
cd /usr/local/slothos/ui
echo "=== starting godot ==="
/usr/local/slothos/godot --path . --rendering-driver opengl3 > /tmp/godot-test.log 2>&1 &
GODOT_PID=$!
echo "godot pid=$GODOT_PID"
sleep 5
echo "=== ps ==="
ps -p $GODOT_PID -o pid,stat,rss,cmd 2>&1 || echo DEAD
echo "=== log ==="
cat /tmp/godot-test.log
echo "=== kill ==="
kill $GODOT_PID 2>/dev/null
wait $GODOT_PID 2>/dev/null
echo "exit=$?"
