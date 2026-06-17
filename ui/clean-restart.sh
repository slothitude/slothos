#!/bin/bash
# clean-restart.sh - kill everything, restart X, run godot, log everything
set -u

LOG=/tmp/clean-restart.log
echo "=== clean-restart $(date) ===" > $LOG

pkill -9 godot matchbox-window-manager Xorg xinit startx dmenu.bin 2>/dev/null
sleep 2

# Kill any zombie bash sessions from earlier attempts
ps -ef | grep -E 'bash -c .*(godot|Xorg)' | grep -v grep | awk '{print $2}' | xargs -r kill -9 2>/dev/null

# Start fresh Xorg
export HOME=/root
/usr/lib/xorg/Xorg :0 -config /etc/X11/xorg.conf >> $LOG 2>&1 &
X_PID=$!
echo "Xorg pid=$X_PID" >> $LOG

# Wait for X socket
for i in $(seq 1 20); do
	[ -S /tmp/.X11-unix/X0 ] && break
	sleep 0.5
done
echo "X socket ready after $i half-seconds" >> $LOG

# Start matchbox
DISPLAY=:0 /usr/bin/matchbox-window-manager >> $LOG 2>&1 &
MB_PID=$!
sleep 2
echo "matchbox pid=$MB_PID state=$(ps -p $MB_PID -o stat= 2>/dev/null || echo dead)" >> $LOG

# Start godot
export DISPLAY=:0 HOME=/root GODOT_SILENCE_ROOT_WARNING=1
cd /usr/local/slothos/ui
/usr/local/slothos/godot --path . --rendering-driver opengl3 >> $LOG 2>&1 &
G_PID=$!
echo "godot pid=$G_PID" >> $LOG

# Sample state at intervals
for t in 2 4 6 8 10 14 18 24; do
	sleep $(( t > 4 ? 4 : 2 ))
	STATE=$(ps -p $G_PID -o stat=,rss= 2>/dev/null || echo "DEAD")
	echo "t=$(( $(date +%s) - START )) godot=$STATE" >> $LOG
done 2>/dev/null
echo "=== final log ===" >> $LOG
cat $LOG
