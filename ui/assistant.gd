extends Control
## SlothOS Assistant — on-device chat UI.
##
## Talks to the localhost daemon at 127.0.0.1:8446 (slothos-assistant.service).
## The daemon runs the agent loop in a worker thread; we poll its event ring
## buffer every 200 ms and append token/tool/done events to the history view.
##
## Input paths:
##   1. Gamepad: D-pad cycles a QWERTY grid; A "types" a letter into _draft.
##      ↵ submits. ⌫ deletes.
##   2. Desktop: physical keypresses land in the focused hidden LineEdit.
##
## B (or Esc) returns to main.tscn. Cancel of an in-flight job: B during a
## pending job hits POST /api/chat/jobs/{id}/cancel instead of leaving.

const LOG_PREFIX := "slothos-assistant:"

const DAEMON_URL := "http://127.0.0.1:8446"
const POLL_INTERVAL := 0.2

# Reuse search.gd's keyboard layout — proven to work on the RG35XX H D-pad.
const KB_ROWS := [["Q","W","E","R","T","Y","U","I","O","P"],
				  ["A","S","D","F","G","H","J","K","L","⌫"],
				  ["Z","X","C","V","B","N","M",".","_","↵"]]

# Patterns that gate the *user's* submitted text. The agent itself can still
# request these via run_shell — this gate only fires at the trust boundary we
# own (the user's text input).
const DESTRUCTIVE_REGEX := "rm\\s+-rf|dd\\s+if=|mkfs|reboot|shutdown|>\\s*/dev/sd"

@onready var history: RichTextLabel = $Margin/Column/History
@onready var status_label: Label = $Margin/Column/StatusBar
@onready var draft_label: Label = $Margin/Column/InputRow/DraftLabel
@onready var send_button: Button = $Margin/Column/InputRow/SendButton
@onready var hidden_edit: LineEdit = $HiddenEdit
@onready var keyboard: GridContainer = $Margin/Column/Keyboard

var _draft: String = ""
var _kb_buttons: Array[Button] = []
var _kb_index: int = 0
var _focus_in_kb: bool = true

# Conversation continuity — the daemon returns one on first POST.
var _conversation_id: String = ""

# In-flight job state.
var _job_id: String = ""
var _events_seen: int = 0
var _poll_accum: float = 0.0
var _chat_request: HTTPRequest = null
var _poll_request: HTTPRequest = null
var _cancel_request: HTTPRequest = null

# Pending user message awaiting confirmation (destructive regex gate).
var _pending_message: String = ""
var _confirm_dialog: AcceptDialog = null

var _destructive_re: RegEx = null


func _ready() -> void:
	print(LOG_PREFIX, " ready")
	_destructive_re = RegEx.new()
	_destructive_re.compile(DESTRUCTIVE_REGEX)
	_build_keyboard()
	send_button.pressed.connect(_on_send_pressed)
	hidden_edit.text_changed.connect(_on_hidden_edit_changed)
	hidden_edit.text_submitted.connect(func(_t): _on_send_pressed())
	hidden_edit.grab_focus()
	_append_history("SlothOS Assistant ready. Type a question, then ↵.", Color(0.6, 0.75, 0.9, 0.7))
	status_label.text = "ready"
	_update_draft_label()
	DisplayServer.window_set_mode(DisplayServer.WINDOW_MODE_FULLSCREEN)
	set_process(true)


# ─── Keyboard ──────────────────────────────────────────────────────────────

func _build_keyboard() -> void:
	for row in KB_ROWS:
		for letter in row:
			var btn := Button.new()
			btn.text = letter
			btn.custom_minimum_size = Vector2(0, 32)
			btn.focus_mode = Control.FOCUS_NONE
			btn.add_theme_font_size_override("font_size", 14)
			_kb_buttons.append(btn)
			keyboard.add_child(btn)
			btn.pressed.connect(_on_kb_button_pressed.bind(btn.text))


func _on_kb_button_pressed(label: String) -> void:
	_apply_key(label)


func _apply_key(label: String) -> void:
	match label:
		"⌫":
			if _draft.length() > 0:
				_draft = _draft.substr(0, _draft.length() - 1)
		"↵":
			_on_send_pressed()
			return
		"_":
			_draft += " "
		".":
			_draft += "."
		_:
			_draft += label.to_lower()
	_sync_hidden_edit()
	_update_draft_label()


func _sync_hidden_edit() -> void:
	if hidden_edit.text != _draft:
		hidden_edit.text = _draft
		hidden_edit.caret_column = _draft.length()


func _on_hidden_edit_changed(new_text: String) -> void:
	if new_text != _draft:
		_draft = new_text
		_update_draft_label()


func _update_draft_label() -> void:
	draft_label.text = _draft if _draft != "" else "(type a question…)"


# ─── Input ─────────────────────────────────────────────────────────────────

func _input(event: InputEvent) -> void:
	if event.is_action_pressed("ui_cancel"):
		_mark_input_handled()
		_back()
		return
	# While a job is running, A = cancel; otherwise A = activate the focused key.
	if event.is_action_pressed("ui_accept"):
		_mark_input_handled()
		if _job_id != "":
			_cancel_job()
			return
		if _focus_in_kb:
			_apply_key(_kb_buttons[_kb_index].text)
		else:
			_on_send_pressed()
		return
	if _focus_in_kb:
		if event.is_action_pressed("ui_left"):
			_move_kb(-1)
			_mark_input_handled()
		elif event.is_action_pressed("ui_right"):
			_move_kb(1)
			_mark_input_handled()
		elif event.is_action_pressed("ui_up"):
			_move_kb(-10)
			_mark_input_handled()
		elif event.is_action_pressed("ui_down"):
			if _kb_index / 10 >= 2:
				_focus_in_kb = false
				send_button.grab_focus()
				_update_focus_visual()
			else:
				_move_kb(10)
			_mark_input_handled()
	else:
		if event.is_action_pressed("ui_up"):
			_focus_in_kb = true
			_update_focus_visual()
			_mark_input_handled()


func _mark_input_handled() -> void:
	var vp := get_viewport()
	if vp != null:
		vp.set_input_as_handled()


func _move_kb(delta: int) -> void:
	var n := _kb_buttons.size()
	_kb_index = posmod(_kb_index + delta, n)
	_update_focus_visual()


func _update_focus_visual() -> void:
	for i in _kb_buttons.size():
		_kb_buttons[i].modulate = Color(1, 0.85, 0.35, 1) if (i == _kb_index and _focus_in_kb) else Color(1, 1, 1, 1)


func _back() -> void:
	# Drop any in-flight request cleanly before leaving the scene.
	if _job_id != "":
		_cancel_job()
	get_tree().change_scene_to_file("res://main.tscn")


# ─── Submit ────────────────────────────────────────────────────────────────

func _on_send_pressed() -> void:
	if _job_id != "":
		# Already running — ignore; user must cancel first.
		return
	var msg := _draft.strip_edges()
	if msg == "":
		status_label.text = "(empty message)"
		return
	# Destructive-shell pattern gate at the user-trust boundary.
	if _destructive_re.search(msg) != null:
		_pending_message = msg
		_show_destructive_confirm(msg)
		return
	_submit_message(msg)


func _show_destructive_confirm(msg: String) -> void:
	if _confirm_dialog != null:
		_confirm_dialog.queue_free()
	var dlg := ConfirmationDialog.new()
	dlg.title = "Destructive action"
	dlg.dialog_text = (
		"Your message looks like it could destroy data or reboot the device:\n\n" +
		"\"%s\"\n\n" % msg +
		"Forward it to the agent anyway? The agent runs as root."
	)
	dlg.confirmed.connect(func(): _submit_message(_pending_message); _pending_message = "")
	dlg.canceled.connect(func(): _pending_message = "")
	add_child(dlg)
	dlg.popup_centered(Vector2i(520, 240))
	_confirm_dialog = dlg


func _submit_message(msg: String) -> void:
	# Reset polling state.
	_job_id = ""
	_events_seen = 0
	_poll_accum = 0.0
	_draft = ""
	_sync_hidden_edit()
	_update_draft_label()
	_append_history("You: " + msg, Color(0.9, 0.95, 1.0, 1.0))
	status_label.text = "thinking…"
	if _chat_request != null:
		_chat_request.queue_free()
	_chat_request = HTTPRequest.new()
	_chat_request.use_threads = true
	add_child(_chat_request)
	_chat_request.request_completed.connect(_on_chat_submitted)
	var payload := JSON.stringify({"message": msg, "conversation_id": _conversation_id})
	var headers := PackedStringArray(["Content-Type: application/json"])
	var err := _chat_request.request(
		"%s/api/chat" % DAEMON_URL, headers, HTTPClient.METHOD_POST, payload
	)
	if err != OK:
		status_label.text = "POST /api/chat err=%d" % err
		_chat_request.queue_free()
		_chat_request = null


func _on_chat_submitted(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray) -> void:
	_chat_request.queue_free()
	_chat_request = null
	if result != HTTPRequest.RESULT_SUCCESS or code != 202:
		status_label.text = "chat submit failed (result=%d code=%d)" % [result, code]
		_append_history("[error: daemon unreachable, code=%d]" % code, Color(1, 0.5, 0.5, 1))
		return
	var json := JSON.new()
	if json.parse(body.get_string_from_utf8()) != OK:
		status_label.text = "bad JSON from /api/chat"
		return
	var parsed: Dictionary = json.data
	_job_id = String(parsed.get("job_id", ""))
	_conversation_id = String(parsed.get("conversation_id", ""))
	# Kick off the first poll immediately.
	_poll_accum = POLL_INTERVAL


# ─── Polling the daemon's event stream ─────────────────────────────────────

func _process(delta: float) -> void:
	if _job_id == "" or _poll_request != null:
		return
	_poll_accum += delta
	if _poll_accum < POLL_INTERVAL:
		return
	_poll_accum = 0.0
	_poll_request = HTTPRequest.new()
	_poll_request.use_threads = true
	add_child(_poll_request)
	_poll_request.request_completed.connect(_on_poll_completed)
	var url := "%s/api/chat/jobs/%s/events?since=%d" % [DAEMON_URL, _job_id, _events_seen]
	var err := _poll_request.request(url)
	if err != OK:
		_poll_request.queue_free()
		_poll_request = null


func _on_poll_completed(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray) -> void:
	_poll_request.queue_free()
	_poll_request = null
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		return
	var text := body.get_string_from_utf8()
	# Each line is one JSON event. The trailing newline yields an empty last split.
	for raw_line in text.split("\n"):
		var line := raw_line.strip_edges()
		if line == "":
			continue
		var json := JSON.new()
		if json.parse(line) != OK:
			continue
		var ev: Dictionary = json.data
		_events_seen += 1
		_consume_event(ev)


func _consume_event(ev: Dictionary) -> void:
	var t := String(ev.get("t", ""))
	match t:
		"token":
			_append_history(str(ev.get("v", "")), Color(0.85, 0.85, 0.85, 1.0))
		"tool":
			var name := String(ev.get("name", ""))
			var result := str(ev.get("result", ""))
			var short_result := result
			if short_result.length() > 200:
				short_result = short_result.substr(0, 200) + "…"
			_append_history(
				"[tool %s → %s]" % [name, short_result],
				Color(0.6, 0.6, 0.6, 0.8)
			)
		"done":
			_append_history("\nAssistant: " + str(ev.get("v", "")), Color(0.95, 0.95, 0.95, 1.0))
			status_label.text = "ready"
			_job_id = ""
			_events_seen = 0
		"error":
			_append_history("[error: " + str(ev.get("v", "")) + "]", Color(1, 0.5, 0.5, 1))
			status_label.text = "error"
			_job_id = ""
			_events_seen = 0


func _append_history(text: String, color: Color) -> void:
	# RichTextLabel's append_text respects current default_color only when
	# bbcode_enabled; we explicitly set color via a [color] tag if bbcode is on,
	# otherwise just append plain text and accept the label's theme color.
	if history.bbcode_enabled:
		var hex := "#%02x%02x%02x" % [int(color.r * 255), int(color.g * 255), int(color.b * 255)]
		history.append_text("[color=%s]%s[/color]\n" % [hex, text])
	else:
		history.append_text(text + "\n")


# ─── Cancel ────────────────────────────────────────────────────────────────

func _cancel_job() -> void:
	if _job_id == "":
		return
	var jid := _job_id
	_job_id = ""
	status_label.text = "cancelling…"
	if _cancel_request != null:
		_cancel_request.queue_free()
	_cancel_request = HTTPRequest.new()
	_cancel_request.use_threads = true
	add_child(_cancel_request)
	_cancel_request.request_completed.connect(
		func(_r: int, _c: int, _h: PackedStringArray, _b: PackedByteArray):
			_cancel_request.queue_free()
			_cancel_request = null
			status_label.text = "cancelled"
			_append_history("[cancelled]", Color(0.8, 0.7, 0.4, 1))
	)
	var url := "%s/api/chat/jobs/%s/cancel" % [DAEMON_URL, jid]
	_cancel_request.request(url, PackedStringArray(), HTTPClient.METHOD_POST, "")
