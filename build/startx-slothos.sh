#!/bin/bash
# startx-slothos.sh — bring up Xorg + matchbox on fbdev, then run SlothOS UI.
#
# Called from /etc/init.d/launcher.sh. Idempotent: if X is already up
# (e.g. launcher restarted), reuse it.

set -u

LOG_TAG="slothos-x"
export DISPLAY=:0
export HOME=/root
export XAUTHORITY=/root/.Xauthority
export XDG_RUNTIME_DIR=/tmp

log() { logger -t "$LOG_TAG" -- "$*"; echo "$LOG_TAG: $*" >&2; }

# Already up?
if pgrep -x Xorg >/dev/null; then
	log "Xorg already running, reusing"
else
	log "starting Xorg on fbdev"
	/usr/bin/startx /usr/local/slothos/slothos-launch.sh \
		-- /usr/bin/Xorg :0 -config /etc/X11/xorg.conf \
		> /tmp/slothos-x.log 2>&1 &
	# Wait for X socket
	for _ in 1 2 3 4 5 6 7 8 9 10; do
		[ -S /tmp/.X11-unix/X0 ] && break
		sleep 0.5
	done
fi

exit 0
