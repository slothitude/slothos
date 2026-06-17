#!/bin/bash
# slothos-launch.sh — SlothOS front-end launcher.
#
# Replaces /mnt/vendor/ctrl/loadapp.sh in the Anbernic boot chain.
# Starts X11 (fbdev) + matchbox, runs Godot SlothOS UI in a relaunch
# loop so game launches return to SlothOS instead of falling back to
# stock.
#
# SlothOS UI exits:
#   code 0  — power action (reboot/poweroff) — exit launcher.
#   code 42 — "Resume Stock UI"  → exec real loadapp.sh (terminal).
#   code 43 — "Launch game"      → exec /tmp/slothos-launch-game.sh,
#             wait for it to exit, then loop back and restart Godot.
#   other   — Godot crashed → fall back to stock UI (terminal).
#
# Wired into /etc/init.d/launcher.sh: see $Load_app substitution.

set -u

LOG_TAG="slothos"
GODOT="/usr/local/slothos/godot"
UI_DIR="/usr/local/slothos/ui"
STOCK_LOADAPP="/mnt/vendor/ctrl/loadapp.sh"
LAUNCH_SCRIPT="/tmp/slothos-launch-game.sh"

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

# Relaunch loop: rc=43 (game launch) restarts Godot after the game exits.
# rc=0/42/other break out of the loop as terminal actions.
while true; do
	"$GODOT" --path . --rendering-driver opengl3
	RC=$?
	log "godot exited rc=$RC"

	case "$RC" in
		43)
			# Game-launch handoff. /tmp/slothos-launch-game.sh was written by
			# library.gd before quit(43). Run it in the foreground so we wait
			# for retroarch to exit, then loop back to relaunch Godot.
			if [ -x "$LAUNCH_SCRIPT" ]; then
				log "launching game via $LAUNCH_SCRIPT"
				"$LAUNCH_SCRIPT"
				game_rc=$?
				log "game exited rc=$game_rc"
				rm -f "$LAUNCH_SCRIPT"
				log "restarting SlothOS UI"
				continue
			else
				log "rc=43 but $LAUNCH_SCRIPT missing/not executable — restarting UI"
				continue
			fi
			;;
		42)
			log "resume stock UI"
			if [ -x "$STOCK_LOADAPP" ]; then
				exec "$STOCK_LOADAPP"
			else
				log "stock loadapp.sh missing at $STOCK_LOADAPP"
				exit 42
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
done
