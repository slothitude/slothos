#!/bin/bash
# slothos-launch.sh — SlothOS front-end launcher.
#
# Replaces /mnt/vendor/ctrl/loadapp.sh in the Anbernic boot chain.
# Starts X11 (fbdev) + matchbox, runs Godot SlothOS UI.
# SlothOS UI exits:
#   code 0  — power action (reboot/poweroff) or user-cancel fall-through
#   code 42 — "Resume Stock UI"  → exec's real loadapp.sh
# Any other exit: drop to console (kernel continues, no UI).
#
# Wired into /etc/init.d/launcher.sh: see $Load_app substitution.

set -u

LOG_TAG="slothos"
GODOT="/usr/local/slothos/godot"
UI_DIR="/usr/local/slothos/ui"
STOCK_LOADAPP="/mnt/vendor/ctrl/loadapp.sh"

export DISPLAY=:0
export HOME=/root
export GODOT_SILENCE_ROOT_WARNING=1
export LIBGL_ALWAYS_SOFTWARE=1   # llvmpipe; device has no DRI
export MESA_GL_VERSION_OVERRIDE="3.3"  # keep llvmpipe on GL 3.3 for compat

log() { logger -t "$LOG_TAG" -- "$*"; echo "$LOG_TAG: $*" >&2; }

log "starting (X11 + Godot)"

# Matchbox is optional but tames fullscreen swap.
if ! pgrep -x matchbox-window-manager >/dev/null; then
	/usr/bin/matchbox-window-manager >/tmp/slothos-mb.log 2>&1 &
	sleep 1
fi

cd "$UI_DIR" || { log "missing $UI_DIR"; exit 1; }

# Godot is the foreground UI. Block here until it exits.
"$GODOT" --path . --rendering-driver opengl3
RC=$?
log "godot exited rc=$RC"

case "$RC" in
	42)
		log "resume stock UI"
		if [ -x "$STOCK_LOADAPP" ]; then
			exec "$STOCK_LOADAPP"
		else
			log "stock loadapp.sh missing at $STOCK_LOADAPP"
			exit 42
		fi
		;;
	43)
		log "launch game script"
		if [ -x /tmp/slothos-launch-game.sh ]; then
			exec /tmp/slothos-launch-game.sh
		else
			log "missing /tmp/slothos-launch-game.sh — back to stock UI"
			exec "$STOCK_LOADAPP"
		fi
		;;
	0)
		log "normal exit (power action dispatched inside Godot)"
		exit 0
		;;
	*)
		log "godot crashed rc=$RC — falling back to stock UI"
		if [ -x "$STOCK_LOADAPP" ]; then
			exec "$STOCK_LOADAPP"
		fi
		exit $RC
		;;
esac
