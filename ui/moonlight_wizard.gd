extends Control
## SlothOS Phase 3.7 — Moonlight setup wizard.
##
## Five-step state machine. Auto-forwards to moonlight_games.tscn when the
## device is healthy, walks the user through fixes when not. Pattern matches
## bt_controller.gd — single status Label, single primary Button, _process()
## polls state.
##
## Steps:
##   1. Binary check        — `moonlight --version` rc==0?
##   2. Sunshine reachable   — GET /api/moonlight/status sunshine_reachable?
##   3. Pairing state        — `moonlight list <host>` rc==0 → skip to 5
##   4. Pairing flow         — write /tmp/slothos-ml-pair.sh, spawn sh,
##                             poll for PIN + RC, show PIN large
##   5. Verify + forward     — re-run `moonlight list`, scene change on rc=0
##
## Input: D-pad not used (single button). A = activate primary, B = back.

const LOG_PREFIX := "slothos-ml:"

const POLL_INTERVAL := 0.5           # _process tick for steps that poll
const PAIR_TIMEOUT := 70.0           # sunshine pair window
const PAIR_WRAPPER := "/tmp/slothos-ml-pair.sh"
const PAIR_OUT := "/tmp/slothos-ml-pair.out"
# moonlight-embedded on the RG35XX H loads libgamestream.so.4 / libmoonlight-common.so.4
# from /mnt/vendor/lib (stock Anbernic userland). Without this the binary dies with
# loader error rc=127 before doing anything useful.
const ML_LD_PATH := "/usr/lib32:/usr/lib:/mnt/vendor/lib"


# Run moonlight with the LD_LIBRARY_PATH it needs. Returns [rc, stdout_text].
# Uses `sh -c` so the env export applies; OS.execute has no env-override API.
func _run_moonlight(args: String) -> Array:
	var cmd := "export LD_LIBRARY_PATH=%s\n%s %s" % [ML_LD_PATH, _binary, args]
	var out := []
	var rc := OS.execute("sh", ["-c", cmd], out, true)
	# Explicit type — GDScript can't infer the ternary (out[] is untyped).
	var txt: String = (String(out[0]) if out.size() > 0 else "").strip_edges()
	print(LOG_PREFIX, " exec: ", cmd, " rc=", rc)
	return [rc, txt]

@onready var status_label: Label = $Layout/V/Status
@onready var primary: Button = $Layout/V/Menu/Primary
@onready var back: Button = $Layout/V/Menu/Back

var _buttons: Array[Button] = []
var _idx: int = 1                    # start on Primary

var _server_url: String = "http://192.168.0.33:8444"
var _host: String = "192.168.0.33"
var _binary: String = "/usr/bin/moonlight"
var _resolution: String = "640x480"
var _fps: int = 30
var _codec: String = "h264"

# Wizard state.
var _step: int = 1
var _poll_accum: float = 0.0

# Step 2 — status fetch.
var _status_request: HTTPRequest = null
var _sunshine_reachable: bool = false
var _app_count: int = 0

# Step 4 — pairing.
var _pair_pid: int = 0
var _pair_elapsed: float = 0.0
var _pair_done: bool = false
var _pair_rc: int = -1
var _pair_pin: String = ""


func _ready() -> void:
	print(LOG_PREFIX, " wizard ready")
	_load_settings()
	_buttons = [primary, back]
	for i in _buttons.size():
		_buttons[i].pressed.connect(_on_button_pressed.bind(i))
	_focus(_idx)
	_enter_step(1)
	DisplayServer.window_set_mode(DisplayServer.WINDOW_MODE_FULLSCREEN)
	set_process(true)


func _load_settings() -> void:
	var cfg := ConfigFile.new()
	var err := cfg.load("res://settings.cfg")
	if err != OK:
		return
	_server_url = cfg.get_value("net", "server_url", _server_url)
	_host = cfg.get_value("moonlight", "host", _host)
	_binary = cfg.get_value("moonlight", "binary", _binary)
	_resolution = cfg.get_value("moonlight", "resolution", _resolution)
	_fps = int(cfg.get_value("moonlight", "fps", _fps))
	_codec = cfg.get_value("moonlight", "codec", _codec)


# ─── Input ─────────────────────────────────────────────────────────────────

func _input(event: InputEvent) -> void:
	if event.is_action_pressed("ui_up") or event.is_action_pressed("ui_down"):
		_mark_input_handled()
		_focus(1 if _idx == 0 else 0)
	elif event.is_action_pressed("ui_accept"):
		_mark_input_handled()
		_activate()
	elif event.is_action_pressed("ui_cancel"):
		_mark_input_handled()
		get_tree().change_scene_to_file("res://main.tscn")


func _mark_input_handled() -> void:
	var vp := get_viewport()
	if vp != null:
		vp.set_input_as_handled()


func _focus(new_idx: int) -> void:
	_idx = clamp(new_idx, 0, _buttons.size() - 1)
	for b in _buttons:
		b.release_focus()
	_buttons[_idx].grab_focus()


func _on_button_pressed(idx: int) -> void:
	_idx = idx
	_activate()


func _activate() -> void:
	# idx 0 = Primary, idx 1 = Back
	if _idx == 1:
		get_tree().change_scene_to_file("res://main.tscn")
		return
	_on_primary()


# ─── Step machine ──────────────────────────────────────────────────────────

func _enter_step(step: int) -> void:
	_step = step
	print(LOG_PREFIX, " enter step ", step)
	match step:
		1:
			_step1_check_binary()
		2:
			_step2_check_sunshine()
		3:
			_step3_check_pairing()
		4:
			_step4_show_pair_instructions()
		5:
			_step5_verify()


# --- Step 1: binary ---
func _step1_check_binary() -> void:
	# `moonlight --version` on moonlight-embedded 2.7+ exits 0 with a usage
	# banner (it doesn't recognise --version but treats it as a no-op). What
	# we really want is "loader was happy, binary ran" — non-empty stdout +
	# rc==0 is a reliable proxy.
	var res := _run_moonlight("--version")
	var rc: int = res[0]
	var txt: String = res[1]
	if rc == 0 and txt != "":
		_enter_step(2)
		return
	status_label.text = (
		"moonlight binary broken.\n" +
		"Missing libgamestream.so.4 / libmoonlight-common.so.4.\n" +
		"Fix steps: %s/static/moonlight-setup.md\n" % _server_url +
		"Press B to return."
	)
	primary.disabled = true
	primary.text = "Binary broken"


# --- Step 2: sunshine reachability ---
func _step2_check_sunshine() -> void:
	primary.disabled = true
	primary.text = "Checking host…"
	status_label.text = "Contacting Sunshine at %s…" % _host
	if _status_request == null:
		_status_request = HTTPRequest.new()
		_status_request.use_threads = true
		add_child(_status_request)
		_status_request.request_completed.connect(_on_status_completed)
	var err := _status_request.request("%s/api/moonlight/status" % _server_url)
	if err != OK:
		status_label.text = "Network error reaching SlothOS server (%d)." % err
		primary.disabled = false
		primary.text = "Retry"


func _on_status_completed(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray) -> void:
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		_sunshine_reachable = false
		_app_count = 0
		status_label.text = (
			"Sunshine host unreachable.\n" +
			"Check Lappy is up and Sunshine is running (port 47990)."
		)
		primary.disabled = false
		primary.text = "Retry"
		return
	var json := JSON.new()
	if json.parse(body.get_string_from_utf8()) != OK or typeof(json.data) != TYPE_DICTIONARY:
		status_label.text = "Bad status response from server."
		primary.disabled = false
		primary.text = "Retry"
		return
	_sunshine_reachable = bool(json.data.get("sunshine_reachable", false))
	_app_count = int(json.data.get("app_count", 0))
	if not _sunshine_reachable:
		status_label.text = (
			"Sunshine host unreachable.\n" +
			"Check Lappy is up and Sunshine is running (port 47990)."
		)
		primary.disabled = false
		primary.text = "Retry"
		return
	if _app_count == 0:
		status_label.text = (
			"Sunshine reachable, but no apps configured.\n" +
			"Add an app at https://%s:47990 first.\n" % _host +
			"Press Retry once added."
		)
		primary.disabled = false
		primary.text = "Retry"
		return
	# Healthy — proceed to pairing check.
	_enter_step(3)


# --- Step 3: pairing state ---
func _step3_check_pairing() -> void:
	primary.disabled = true
	primary.text = "Checking pairing…"
	status_label.text = "Checking pairing state with %s…" % _host
	var res := _run_moonlight("list %s" % _host)
	var rc: int = res[0]
	var txt: String = res[1]
	# When not paired: rc=255, "You must pair with the PC first".
	# When paired: rc=0 with "N apps available on <host>".
	if rc == 0:
		var n := _parse_app_count(txt)
		_forward_to_games(n)
		return
	_enter_step(4)


# --- Step 4: pairing flow ---
func _step4_show_pair_instructions() -> void:
	_pair_elapsed = 0.0
	_pair_done = false
	_pair_rc = -1
	_pair_pin = ""
	status_label.text = (
		"On another device, open:\n" +
		"https://%s:47990\n" % _host +
		"and log into Sunshine.\n" +
		"When ready, press Continue to generate a PIN."
	)
	primary.disabled = false
	primary.text = "Continue"


# Called when the user presses Primary during step 4 (before pairing starts).
func _begin_pairing() -> void:
	primary.disabled = true
	primary.text = "Pairing…"
	# Write the wrapper. `moonlight pair` prints a PIN to stdout then waits
	# for the user to enter it in the Sunshine web UI (up to 60s).
	var wrapper := (
		"#!/bin/sh\n" +
		"export LD_LIBRARY_PATH=%s\n" % ML_LD_PATH +
		"%s pair %s > %s 2>&1\n" % [_binary, _host, PAIR_OUT] +
		"echo RC=$? >> %s\n" % PAIR_OUT
	)
	var f := FileAccess.open(PAIR_WRAPPER, FileAccess.WRITE)
	if f == null:
		status_label.text = "Cannot write %s" % PAIR_WRAPPER
		primary.disabled = false
		primary.text = "Retry"
		return
	f.store_string(wrapper)
	f.close()
	OS.execute("chmod", ["0755", PAIR_WRAPPER])
	# Clear any previous output file so we don't read a stale PIN.
	if FileAccess.file_exists(PAIR_OUT):
		DirAccess.remove_absolute(PAIR_OUT)
	_pair_pid = OS.create_process("sh", [PAIR_WRAPPER])
	print(LOG_PREFIX, " pair spawned pid=", _pair_pid)
	status_label.text = "Waiting for PIN…"


# --- Step 5: verify + forward ---
func _step5_verify() -> void:
	primary.disabled = true
	primary.text = "Verifying…"
	status_label.text = "Verifying pairing…"
	var res := _run_moonlight("list %s" % _host)
	var rc: int = res[0]
	var txt: String = res[1]
	if rc != 0:
		status_label.text = (
			"Pairing verification failed.\n" +
			"%s\n" % txt +
			"Press Retry to start over."
		)
		primary.disabled = false
		primary.text = "Retry"
		return
	var n := _parse_app_count(txt)
	_forward_to_games(n)


func _forward_to_games(n: int) -> void:
	var count_str := str(n) if n > 0 else str(_app_count)
	status_label.text = "Paired. %s apps available.\nPress A to browse." % count_str
	primary.disabled = false
	primary.text = "Browse games"
	# Re-purpose _step as a "ready to forward" marker so _on_primary's match
	# can route A → games. Avoids signal rebinding.
	_step = 6


func _go_to_games() -> void:
	get_tree().change_scene_to_file("res://moonlight_games.tscn")


# ─── Primary button dispatch ──────────────────────────────────────────────
#
# The Primary button does something different per step — branched on _step
# rather than rebound, so the .tscn's signal wiring stays stable.


func _on_primary() -> void:
	# Branch by step. (Signal re-binding on a Button created in .tscn is fragile
	# across Godot versions; a match here is more robust.)
	match _step:
		2:
			_step2_check_sunshine()
		3:
			_step3_check_pairing()
		4:
			if not _pair_done and _pair_pid == 0:
				_begin_pairing()
		5:
			_step5_verify()
		6:
			# Forwarded-state: A → games
			_go_to_games()
		# Step 1 has no primary action (binary is broken).


# ─── _process: poll output for in-flight pairing ───────────────────────────

func _process(delta: float) -> void:
	if _step != 4 or _pair_pid == 0 or _pair_done:
		return
	_poll_accum += delta
	_pair_elapsed += delta
	if _poll_accum < POLL_INTERVAL:
		return
	_poll_accum = 0.0
	if not FileAccess.file_exists(PAIR_OUT):
		return
	var f := FileAccess.open(PAIR_OUT, FileAccess.READ)
	if f == null:
		return
	var txt := f.get_as_text()
	f.close()
	# Capture PIN as soon as it's printed.
	if _pair_pin == "":
		var pin := _extract_pin(txt)
		if pin != "":
			_pair_pin = pin
			status_label.text = "Enter PIN %s\nin Sunshine's web UI." % pin
	# Check for RC= marker (process exited).
	if "RC=" in txt:
		_pair_done = true
		var rc := _extract_rc(txt)
		_pair_rc = rc
		_on_pair_finished(rc)
		return
	# Timeout — moonlight pair's own window is ~60s; give 10s grace.
	if _pair_elapsed >= PAIR_TIMEOUT:
		_pair_done = true
		_pair_rc = -1
		_on_pair_finished(-1)


func _on_pair_finished(rc: int) -> void:
	print(LOG_PREFIX, " pair finished rc=", rc)
	# If the pair process is still alive (e.g. on timeout), kill it so we
	# don't leave a zombie waiting on Sunshine's web UI forever.
	if _pair_pid != 0:
		OS.kill(_pair_pid)
		_pair_pid = 0
	if rc == 0:
		_enter_step(5)
		return
	# Failed — surface stderr tail and let user retry.
	var stderr_tail := _read_stderr_tail()
	if rc == -1 and stderr_tail == "":
		stderr_tail = "Timed out waiting for PIN entry."
	status_label.text = (
		"Pairing failed (rc=%d).\n" % rc +
		"%s\n" % stderr_tail +
		"Press Retry to try again."
	)
	primary.disabled = false
	primary.text = "Retry"


func _read_stderr_tail() -> String:
	if not FileAccess.file_exists(PAIR_OUT):
		return ""
	var f := FileAccess.open(PAIR_OUT, FileAccess.READ)
	if f == null:
		return ""
	var txt := f.get_as_text()
	f.close()
	# Strip the trailing RC= line we appended in the wrapper.
	var lines := txt.split("\n")
	var out := PackedStringArray()
	for ln in lines:
		if not ln.begins_with("RC="):
			out.append(ln)
	var joined := "\n".join(out).strip_edges()
	if joined.length() > 200:
		joined = joined.substr(joined.length() - 200)
	return joined


# ─── Helpers ───────────────────────────────────────────────────────────────

# `moonlight list` on moonlight-embedded 2.7 prints a numbered list:
#   "1. Mortal Kombat\n2. Steam Big Picture\n..."
# Older builds may print "N apps available on <host>". Handle both — count
# numbered lines first (most reliable), fall back to the summary line.
func _parse_app_count(txt: String) -> int:
	var re_list := RegEx.new()
	re_list.compile("(?m)^\\s*\\d+\\.")
	var count := 0
	for m in re_list.search_all(txt):
		count += 1
	if count > 0:
		return count
	var re_summary := RegEx.new()
	re_summary.compile("(\\d+)\\s+apps?\\s+available")
	var m := re_summary.search(txt)
	if m:
		return int(m.get_string(1))
	return 0


# Sunshine prints the PIN as a 4-digit number on its own line: "1234"
func _extract_pin(txt: String) -> String:
	var re := RegEx.new()
	re.compile("(?m)(\\d{4})")
	var m := re.search(txt)
	if m:
		return m.get_string(1)
	return ""


func _extract_rc(txt: String) -> int:
	var idx := txt.rfind("RC=")
	if idx < 0:
		return -1
	var tail := txt.substr(idx + 3).strip_edges().split("\n")[0].strip_edges()
	return tail.to_int()
