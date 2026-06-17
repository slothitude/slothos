extends Control
## SlothOS Phase 3.5 — Search scene.
##
## Split out of library.gd so the slot-wheel state machine no longer lives
## inside the browse script. Two input paths converge on the same _query:
##
##   1. Gamepad (RG35XX H): D-pad cycles a QWERTY grid of Buttons; A on a cell
##      "types" that letter into _query. ⌫ deletes, ↵ (or the Go button)
##      submits POST /api/search.
##   2. Desktop (Rog Ally): physical keypresses land in the focused hidden
##      LineEdit; we mirror its text into _query and the QueryLabel.
##
## Results render in a GridContainer using the shared RomCell builder so browse
## and search visuals stay identical. B (or Esc) returns to library.tscn.

const LOG_PREFIX := "slothos-search:"

# Explicit preload — Godot 4.5's class_name global resolution is flaky; doing
# this explicitly is portable across 4.5 and 4.6.
const RomCell = preload("res://rom_cell.gd")

const KB_ROWS := [["Q","W","E","R","T","Y","U","I","O","P"],
				  ["A","S","D","F","G","H","J","K","L","⌫"],
				  ["Z","X","C","V","B","N","M",".","_","↵"]]

@onready var top_bar: HBoxContainer = $Margin/Column/TopBar
@onready var query_label: Label = $Margin/Column/TopBar/QueryLabel
@onready var go_button: Button = $Margin/Column/TopBar/GoButton
@onready var hidden_edit: LineEdit = $HiddenEdit
@onready var keyboard: GridContainer = $Margin/Column/Keyboard
@onready var page_header: Label = $Margin/Column/PageHeader
@onready var grid: GridContainer = $Margin/Column/Grid
@onready var footer: Label = $Margin/Column/Footer

var _server_url: String = ""
var _auto_search: bool = false

var _query: String = ""
var _kb_buttons: Array[Button] = []
var _kb_index: int = 0    # flat index into _kb_buttons

var _cells: Array[PanelContainer] = []
var _results: Array = []
var _total: int = 0
var _offset: int = 0
var _cell_index: int = 0
var _focus_in_kb: bool = true

const GRID_COLUMNS := 3
const PAGE_SIZE := 18  # 3 cols × 6 rows

var _search_request: HTTPRequest = null

# Boxart prefetch pool — mirrors library.gd's design. See comments there.
const PREFETCH_LIMIT := 6
var _boxart_cache: Dictionary = {}
var _boxart_inflight: Array[HTTPRequest] = []
var _boxart_queue: Array[Dictionary] = []

# Auto-search debounce (disabled by default — see settings.cfg).
var _auto_search_accum: float = 0.0
var _auto_search_armed: bool = false


func _ready() -> void:
	_load_settings()
	_build_keyboard()
	_build_cells()
	go_button.pressed.connect(_submit_search)
	hidden_edit.text_changed.connect(_on_hidden_edit_changed)
	hidden_edit.text_submitted.connect(func(_t): _submit_search())
	# Focus the hidden LineEdit so physical keypresses land there on desktop.
	hidden_edit.grab_focus()
	_update_query_label()
	DisplayServer.window_set_mode(DisplayServer.WINDOW_MODE_FULLSCREEN)
	set_process(true)


# ─── Settings ──────────────────────────────────────────────────────────────

func _load_settings() -> void:
	var cfg := ConfigFile.new()
	var err := cfg.load("res://settings.cfg")
	if err != OK:
		_server_url = "http://192.168.0.33:8444"
		return
	_server_url = cfg.get_value("net", "server_url", "http://192.168.0.33:8444")
	_auto_search = cfg.get_value("catalog", "auto_search", false)


# ─── Cells ─────────────────────────────────────────────────────────────────

func _build_cells() -> void:
	for i in PAGE_SIZE:
		var cell := RomCell.build_cell(grid, i)
		_cells.append(cell)
		cell.gui_input.connect(_on_cell_gui_input.bind(i))
	for cell in _cells:
		RomCell.clear_cell(cell)


# ─── Keyboard grid ─────────────────────────────────────────────────────────

func _build_keyboard() -> void:
	for row in KB_ROWS:
		for letter in row:
			var btn := Button.new()
			btn.text = letter
			btn.custom_minimum_size = Vector2(0, 36)
			btn.focus_mode = Control.FOCUS_NONE
			btn.add_theme_font_size_override("font_size", 16)
			_kb_buttons.append(btn)
			keyboard.add_child(btn)
			btn.pressed.connect(_on_kb_button_pressed.bind(btn.text))


func _on_kb_button_pressed(label: String) -> void:
	_apply_key(label)


func _apply_key(label: String) -> void:
	match label:
		"⌫":
			if _query.length() > 0:
				_query = _query.substr(0, _query.length() - 1)
		"↵":
			_submit_search()
			return
		"_":
			_query += " "
		".":
			_query += "."
		_:
			_query += label.to_lower()
	_sync_hidden_edit()
	_update_query_label()
	_arm_auto_search()


func _sync_hidden_edit() -> void:
	# Keep the LineEdit's text mirrored so the cursor/UI stays coherent.
	if hidden_edit.text != _query:
		hidden_edit.text = _query
		hidden_edit.caret_column = _query.length()


func _on_hidden_edit_changed(new_text: String) -> void:
	if new_text != _query:
		_query = new_text
		_update_query_label()
		_arm_auto_search()


func _update_query_label() -> void:
	query_label.text = _query if _query != "" else "(empty)"


func _arm_auto_search() -> void:
	if not _auto_search:
		return
	if _query.length() >= 3:
		_auto_search_accum = 0.0
		_auto_search_armed = true
	else:
		_auto_search_armed = false


# ─── Input / navigation ────────────────────────────────────────────────────

func _input(event: InputEvent) -> void:
	if event.is_action_pressed("ui_cancel"):
		_mark_input_handled()
		_back_to_library()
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
				_cell_index = 0
				_update_focus_visual()
			else:
				_move_kb(10)
			_mark_input_handled()
		elif event.is_action_pressed("ui_accept"):
			var lbl := _kb_buttons[_kb_index].text
			_apply_key(lbl)
			_mark_input_handled()
	else:
		if event.is_action_pressed("ui_left"):
			_move_cell(-1, 0)
			_mark_input_handled()
		elif event.is_action_pressed("ui_right"):
			_move_cell(1, 0)
			_mark_input_handled()
		elif event.is_action_pressed("ui_up"):
			if _cell_index < GRID_COLUMNS:
				_focus_in_kb = true
				_update_focus_visual()
			else:
				_move_cell(0, -1)
			_mark_input_handled()
		elif event.is_action_pressed("ui_down"):
			_move_cell(0, 1)
			_mark_input_handled()
		elif event.is_action_pressed("ui_accept"):
			_activate_cell(_cell_index)
			_mark_input_handled()


# Null-safe wrapper — get_viewport() can return null if input arrives during
# a scene transition (change_scene_to_file or quit), in which case the node
# has already been detached from the tree.
func _mark_input_handled() -> void:
	var vp := get_viewport()
	if vp != null:
		vp.set_input_as_handled()


func _process(delta: float) -> void:
	if _auto_search_armed and _search_request == null:
		_auto_search_accum += delta
		if _auto_search_accum >= 0.4:
			_auto_search_armed = false
			_submit_search()


func _move_kb(delta: int) -> void:
	var n := _kb_buttons.size()
	_kb_index = posmod(_kb_index + delta, n)
	_update_focus_visual()


func _move_cell(dx: int, dy: int) -> void:
	var visible_count := _items_slice_size()
	if visible_count == 0:
		return
	var col: int = _cell_index % GRID_COLUMNS
	var row: int = _cell_index / GRID_COLUMNS
	var new_col: int = clampi(col + dx, 0, GRID_COLUMNS - 1)
	var new_row: int = clampi(row + dy, 0, maxi(0, (visible_count - 1) / GRID_COLUMNS))
	var new_idx: int = new_row * GRID_COLUMNS + new_col
	if new_idx >= visible_count:
		new_idx = visible_count - 1
	_cell_index = new_idx
	_update_focus_visual()


func _update_focus_visual() -> void:
	for i in _kb_buttons.size():
		_kb_buttons[i].modulate = Color(1, 0.85, 0.35, 1) if (i == _kb_index and _focus_in_kb) else Color(1, 1, 1, 1)
	for i in _cells.size():
		_cells[i].modulate = Color(0.7, 0.7, 0.7, 0.85) if (i != _cell_index or _focus_in_kb) else Color(1, 1, 1, 1)
	if not _focus_in_kb and _cell_index < _items_slice_size():
		_request_boxart_for(_cell_index)


func _on_cell_gui_input(event: InputEvent, cell_index: int) -> void:
	if event is InputEventMouseButton and event.pressed and event.button_index == MOUSE_BUTTON_LEFT:
		if cell_index < 0 or cell_index >= _items_slice_size():
			return
		_cell_index = cell_index
		_focus_in_kb = false
		_update_focus_visual()
		_activate_cell(cell_index)


# ─── Search ────────────────────────────────────────────────────────────────

func _submit_search() -> void:
	_auto_search_armed = false
	var q := _query.strip_edges()
	if q == "":
		page_header.text = "Type at least one letter"
		return
	if _search_request != null:
		print(LOG_PREFIX, " search already in progress")
		return
	_search_request = HTTPRequest.new()
	_search_request.use_threads = true
	add_child(_search_request)
	_search_request.request_completed.connect(_on_search_completed)
	var payload := JSON.stringify({"query": q, "limit": PAGE_SIZE * 2})
	var headers := PackedStringArray(["Content-Type: application/json"])
	page_header.text = "Searching \"%s\"…" % q
	print(LOG_PREFIX, " POST /api/search ", payload)
	var err := _search_request.request(
		"%s/api/search" % _server_url, headers, HTTPClient.METHOD_POST, payload
	)
	if err != OK:
		page_header.text = "Search request err: %d" % err
		_search_request.queue_free()
		_search_request = null


func _on_search_completed(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray) -> void:
	_search_request.queue_free()
	_search_request = null
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		page_header.text = "Search failed (result=%d code=%d)" % [result, code]
		return
	var json := JSON.new()
	if json.parse(body.get_string_from_utf8()) != OK:
		page_header.text = "Bad JSON from /api/search"
		return
	var parsed: Dictionary = json.data
	var items = parsed.get("items", [])
	_results = items
	_total = items.size()
	_offset = 0
	_cell_index = 0
	_render_results()


func _render_results() -> void:
	for cell in _cells:
		RomCell.clear_cell(cell)
	if _results.is_empty():
		page_header.text = "No matches for \"%s\"" % _query if _query != "" else "Type to search"
		return
	var page_end := mini(_offset + PAGE_SIZE, _total)
	for i in range(_offset, page_end):
		var cell_idx := i - _offset
		var row: Dictionary = _results[i]
		RomCell.populate_cell(_cells[cell_idx], row, false)
	var page_num := (_offset / PAGE_SIZE) + 1
	var total_pages := maxi(1, ceili(float(_total) / float(PAGE_SIZE)))
	page_header.text = "Page %d/%d · %d results for \"%s\"" % [page_num, total_pages, _total, _query]
	_update_focus_visual()
	_prefetch_page_boxarts()


func _items_slice_size() -> int:
	return mini(PAGE_SIZE, maxi(0, _total - _offset))


# ─── Boxart lazy-load (pooled prefetch) ─────────────────────────────────────

func _request_boxart_for(cell_index: int) -> void:
	if cell_index < 0 or cell_index >= _items_slice_size():
		return
	var abs_idx := _offset + cell_index
	if abs_idx >= _results.size():
		return
	var row: Dictionary = _results[abs_idx]
	var sys := String(row.get("system", ""))
	var title := String(row.get("title", ""))
	var cache_key := "%s/%s" % [sys, title]
	if _boxart_cache.has(cache_key):
		RomCell.set_boxart(_cells[cell_index], _boxart_cache[cache_key])
		return
	RomCell.set_boxart(_cells[cell_index], null)
	if _is_boxart_pending(cache_key):
		return
	var url := "%s/boxart/%s/%s" % [_server_url, sys, title.uri_encode()]
	_spawn_boxart_request(cell_index, cache_key, title, url)


func _prefetch_page_boxarts() -> void:
	var slice_size := _items_slice_size()
	for cell_idx in range(slice_size):
		var abs_idx := _offset + cell_idx
		if abs_idx >= _results.size():
			break
		var row: Dictionary = _results[abs_idx]
		var sys := String(row.get("system", ""))
		var title := String(row.get("title", ""))
		var cache_key := "%s/%s" % [sys, title]
		if _boxart_cache.has(cache_key):
			RomCell.set_boxart(_cells[cell_idx], _boxart_cache[cache_key])
			continue
		if _is_boxart_pending(cache_key):
			continue
		var url := "%s/boxart/%s/%s" % [_server_url, sys, title.uri_encode()]
		_spawn_boxart_request(cell_idx, cache_key, title, url)


func _is_boxart_pending(cache_key: String) -> bool:
	for req in _boxart_inflight:
		if String(req.get_meta("cache_key", "")) == cache_key:
			return true
	for entry in _boxart_queue:
		if String(entry.get("cache_key", "")) == cache_key:
			return true
	return false


func _spawn_boxart_request(cell_idx: int, cache_key: String, title_at_request: String, url: String) -> void:
	var entry := {
		"cell_idx": cell_idx,
		"cache_key": cache_key,
		"title_at_request": title_at_request,
		"url": url,
	}
	if _boxart_inflight.size() >= PREFETCH_LIMIT:
		_boxart_queue.append(entry)
		return
	_do_boxart_request(entry)


func _do_boxart_request(entry: Dictionary) -> void:
	var cell_idx: int = entry["cell_idx"]
	var cache_key: String = entry["cache_key"]
	var title_at_request: String = entry["title_at_request"]
	var url: String = entry["url"]
	var req := HTTPRequest.new()
	req.use_threads = true
	req.set_meta("cell_idx", cell_idx)
	req.set_meta("cache_key", cache_key)
	req.set_meta("title_at_request", title_at_request)
	add_child(req)
	req.request_completed.connect(_on_boxart_completed.bind(req))
	_boxart_inflight.append(req)
	var err := req.request(url)
	if err != OK:
		print(LOG_PREFIX, " boxart request err ", err)
		_finish_boxart_request(req)


func _on_boxart_completed(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray, req: HTTPRequest) -> void:
	var cell_idx: int = req.get_meta("cell_idx", -1)
	var cache_key: String = req.get_meta("cache_key", "")
	var title_at_request: String = req.get_meta("title_at_request", "")
	_finish_boxart_request(req)
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		return
	var img := Image.new()
	if img.load_png_from_buffer(body) != OK:
		return
	var tex := ImageTexture.create_from_image(img)
	_boxart_cache[cache_key] = tex
	if cell_idx < 0 or cell_idx >= _items_slice_size():
		return
	var abs_idx := _offset + cell_idx
	if abs_idx >= _results.size():
		return
	var current_title := String(_results[abs_idx].get("title", ""))
	if current_title != title_at_request:
		return
	if cell_idx < _cells.size() and _cells[cell_idx].visible:
		RomCell.set_boxart(_cells[cell_idx], tex)


func _finish_boxart_request(req: HTTPRequest) -> void:
	_boxart_inflight.erase(req)
	req.queue_free()
	_drain_boxart_queue()


func _drain_boxart_queue() -> void:
	while _boxart_queue.size() > 0 and _boxart_inflight.size() < PREFETCH_LIMIT:
		var entry: Dictionary = _boxart_queue.pop_front()
		_do_boxart_request(entry)


# ─── Download + launch ─────────────────────────────────────────────────────

func _activate_cell(cell_index: int) -> void:
	# Reuse library.gd's launch path: jump back to library.tscn which performs
	# the actual download. For now just print — device-side launch from search
	# is a follow-up; browse path remains the canonical download entry point.
	if cell_index < 0 or cell_index >= _items_slice_size():
		return
	var abs_idx := _offset + cell_index
	var row: Dictionary = _results[abs_idx]
	print(LOG_PREFIX, " result activated: ", row.get("title", ""), " (", row.get("system", ""), ")")
	# TODO: port the download + launch path here, or hand row back to library.


func _back_to_library() -> void:
	get_tree().change_scene_to_file("res://library.tscn")
