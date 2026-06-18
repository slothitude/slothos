extends Control
## SlothOS Phase 3.7 — Moonlight games grid.
##
## Trimmed clone of library.gd. No system tabs, no download bar, no save sync.
## Cache-first paint from user://moonlight_apps.json, then background re-fetch
## of GET /api/moonlight/apps. Covers load via the pooled boxart prefetch
## (verbatim from library.gd) — only the URL builder changes.
##
## A selects the focused app → writes /tmp/slothos-launch-game.sh → quit(43),
## identical path to library.gd._launch. slothos-launch.sh execs the script.

const LOG_PREFIX := "slothos-ml-games:"

const RomCell = preload("res://rom_cell.gd")

const LAUNCH_SCRIPT_PATH := "/tmp/slothos-launch-game.sh"

const PAGE_ROWS := 2
const GRID_COLUMNS := 3
const PAGE_SIZE := PAGE_ROWS * GRID_COLUMNS  # 9 — matches library grid budget

@onready var grid: GridContainer = $Margin/Column/Grid
@onready var page_header: Label = $Margin/Column/PageHeader
@onready var detail_panel: PanelContainer = $Margin/Column/DetailPanel
@onready var detail_label: Label = $Margin/Column/DetailPanel/DetailLabel
@onready var refresh_btn: Button = $Margin/Column/Header/Refresh
@onready var footer: Label = $Margin/Column/Footer

var _server_url: String = "http://192.168.0.33:8444"
var _host: String = "192.168.0.33"
var _binary: String = "/usr/bin/moonlight"
var _resolution: String = "640x480"
var _fps: int = 30
var _codec: String = "h264"

const CACHE_PATH := "user://moonlight_apps.json"

var _cells: Array[PanelContainer] = []
var _cell_index: int = 0

# Items: [{id, name, cover_url, description}]
var _items: Array = []
var _total: int = 0
var _offset: int = 0

var _boxart_cache: Dictionary = {}    # "moonlight/<id>" -> ImageTexture

# Pooled prefetch — same shape as library.gd:436-568.
const PREFETCH_LIMIT := 6
var _boxart_inflight: Array[HTTPRequest] = []
var _boxart_queue: Array[Dictionary] = []

var _apps_request: HTTPRequest = null


func _ready() -> void:
	_load_settings()
	_build_cells()
	refresh_btn.pressed.connect(_on_refresh_pressed)
	_load_apps_from_cache()
	if _items.size() > 0:
		_refresh_page()
	_fetch_apps()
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


# ─── Cells ─────────────────────────────────────────────────────────────────

func _build_cells() -> void:
	for i in PAGE_SIZE:
		var cell := RomCell.build_cell(grid, i)
		_cells.append(cell)
		cell.gui_input.connect(_on_cell_gui_input.bind(i))
	for cell in _cells:
		RomCell.clear_cell(cell)


# ─── Cache + fetch ─────────────────────────────────────────────────────────

func _load_apps_from_cache() -> void:
	if not FileAccess.file_exists(CACHE_PATH):
		return
	var f := FileAccess.open(CACHE_PATH, FileAccess.READ)
	if f == null:
		return
	var txt := f.get_as_text()
	f.close()
	var json := JSON.new()
	if json.parse(txt) != OK or typeof(json.data) != TYPE_DICTIONARY:
		return
	_items = json.data.get("items", [])
	_total = _items.size()
	print(LOG_PREFIX, " loaded ", _items.size(), " apps from cache")


func _fetch_apps() -> void:
	if _apps_request != null:
		return
	_apps_request = HTTPRequest.new()
	_apps_request.use_threads = true
	add_child(_apps_request)
	_apps_request.request_completed.connect(_on_apps_fetched)
	if _items.size() == 0:
		page_header.text = "Loading apps…"
	print(LOG_PREFIX, " GET /api/moonlight/apps")
	var err := _apps_request.request("%s/api/moonlight/apps" % _server_url)
	if err != OK:
		page_header.text = "Network error: %d" % err
		_apps_request.queue_free()
		_apps_request = null


func _on_apps_fetched(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray) -> void:
	_apps_request.queue_free()
	_apps_request = null
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		if _items.size() == 0:
			page_header.text = "Fetch failed (result=%d code=%d)" % [result, code]
		else:
			print(LOG_PREFIX, " refresh failed, using cached")
		return
	var json := JSON.new()
	if json.parse(body.get_string_from_utf8()) != OK or typeof(json.data) != TYPE_DICTIONARY:
		page_header.text = "Bad response from server"
		return
	_items = json.data.get("items", [])
	_total = _items.size()
	_persist_cache()
	_offset = 0
	_refresh_page()
	print(LOG_PREFIX, " refreshed: ", _items.size(), " apps")


func _persist_cache() -> void:
	var f := FileAccess.open(CACHE_PATH, FileAccess.WRITE)
	if f == null:
		return
	f.store_string(JSON.stringify({"items": _items}))
	f.close()


func _on_refresh_pressed() -> void:
	_fetch_apps()


# ─── Page render ───────────────────────────────────────────────────────────

func _refresh_page() -> void:
	for cell in _cells:
		RomCell.clear_cell(cell)
	if _items.is_empty():
		page_header.text = "No apps — add one in Sunshine's web UI"
		return
	var page_end := mini(_offset + PAGE_SIZE, _total)
	for i in range(_offset, page_end):
		var cell_idx := i - _offset
		var row: Dictionary = _items[i]
		# RomCell.populate_cell expects {title, file_size, ...}; we synthesise.
		var cell_row := {
			"title": row.get("name", ""),
			"system": "pc",
			"file_size": 0,
			"description": row.get("description", ""),
			"_app_id": row.get("id"),
			"_cover_url": row.get("cover_url", ""),
		}
		RomCell.populate_cell(_cells[cell_idx], cell_row, false)
	_show_page_header()
	_cell_index = 0
	_update_focus_visual()
	_prefetch_page_boxarts()


func _show_page_header() -> void:
	var page_num := (_offset / PAGE_SIZE) + 1
	var total_pages := maxi(1, ceili(float(_total) / float(PAGE_SIZE)))
	var first := _offset + 1
	var last := mini(_offset + _items_slice_size(), _total)
	page_header.text = "Page %d/%d · Showing %d–%d of %d" % [page_num, total_pages, first, last, _total]


func _items_slice_size() -> int:
	return mini(PAGE_SIZE, maxi(0, _total - _offset))


# ─── Boxart prefetch (verbatim from library.gd, URL builder changed) ───────

func _request_boxart_for(cell_index: int) -> void:
	if cell_index < 0 or cell_index >= _items_slice_size():
		return
	var abs_idx := _offset + cell_index
	if abs_idx >= _items.size():
		return
	var row: Dictionary = _items[abs_idx]
	var app_id: String = String(row.get("id", ""))
	var cache_key := "moonlight/%s" % app_id
	if _boxart_cache.has(cache_key):
		RomCell.set_boxart(_cells[cell_index], _boxart_cache[cache_key])
		return
	RomCell.set_boxart(_cells[cell_index], null)
	if _is_boxart_pending(cache_key):
		return
	var url := "%s/api/moonlight/cover/%s" % [_server_url, app_id.uri_encode()]
	_spawn_boxart_request(cell_index, cache_key, str(row.get("name", "")), url)


func _prefetch_page_boxarts() -> void:
	var slice_size := _items_slice_size()
	for cell_idx in range(slice_size):
		var abs_idx := _offset + cell_idx
		if abs_idx >= _items.size():
			break
		var row: Dictionary = _items[abs_idx]
		var app_id: String = String(row.get("id", ""))
		var cache_key := "moonlight/%s" % app_id
		if _boxart_cache.has(cache_key):
			RomCell.set_boxart(_cells[cell_idx], _boxart_cache[cache_key])
			continue
		if _is_boxart_pending(cache_key):
			continue
		var url := "%s/api/moonlight/cover/%s" % [_server_url, app_id.uri_encode()]
		_spawn_boxart_request(cell_idx, cache_key, str(row.get("name", "")), url)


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
	print(LOG_PREFIX, " GET cover ", url, " cell=", cell_idx,
		" inflight=", _boxart_inflight.size())
	var err := req.request(url)
	if err != OK:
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
	if abs_idx >= _items.size():
		return
	var current_title := String(_items[abs_idx].get("name", ""))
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


# ─── Input / navigation ────────────────────────────────────────────────────

var _r2_latched := false
var _l2_latched := false


func _input(event: InputEvent) -> void:
	# L2/R2 axis-edge latch — copied verbatim from library.gd.
	if event is InputEventJoypadMotion:
		if event.axis == 5:
			if event.axis_value > 0.5 and not _r2_latched:
				_r2_latched = true
				_next_page()
				_mark_input_handled()
				return
			elif event.axis_value < 0.3:
				_r2_latched = false
		if event.axis == 4:
			if event.axis_value > 0.5 and not _l2_latched:
				_l2_latched = true
				_prev_page()
				_mark_input_handled()
				return
			elif event.axis_value < 0.3:
				_l2_latched = false
	if event.is_action_pressed("ui_cancel"):
		_mark_input_handled()
		get_tree().change_scene_to_file("res://main.tscn")
		return
	if event.is_action_pressed("ui_page_down"):
		_next_page()
		_mark_input_handled()
		return
	if event.is_action_pressed("ui_page_up"):
		_prev_page()
		_mark_input_handled()
		return
	# Header Refresh button is focused via mouse; for gamepad, optional: no
	# dedicated button. (Keeps grid navigation simple.)
	if event.is_action_pressed("ui_left"):
		_move_cell(-1, 0)
		_mark_input_handled()
	elif event.is_action_pressed("ui_right"):
		_move_cell(1, 0)
		_mark_input_handled()
	elif event.is_action_pressed("ui_up"):
		_move_cell(0, -1)
		_mark_input_handled()
	elif event.is_action_pressed("ui_down"):
		_move_cell(0, 1)
		_mark_input_handled()
	elif event.is_action_pressed("ui_accept"):
		_activate_cell(_cell_index)
		_mark_input_handled()


func _mark_input_handled() -> void:
	var vp := get_viewport()
	if vp != null:
		vp.set_input_as_handled()


func _on_cell_gui_input(event: InputEvent, cell_index: int) -> void:
	if event is InputEventMouseButton and event.pressed and event.button_index == MOUSE_BUTTON_LEFT:
		if cell_index < 0 or cell_index >= _items_slice_size():
			return
		_cell_index = cell_index
		_update_focus_visual()
		_activate_cell(cell_index)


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
	for i in _cells.size():
		_cells[i].modulate = Color(0.7, 0.7, 0.7, 0.85) if i != _cell_index else Color(1, 1, 1, 1)
	if _cell_index < _items_slice_size():
		_request_boxart_for(_cell_index)
		_update_detail_panel()


func _update_detail_panel() -> void:
	if _cell_index < 0 or _cell_index >= _items_slice_size():
		detail_label.text = ""
		return
	var abs_idx := _offset + _cell_index
	if abs_idx >= _items.size():
		detail_label.text = ""
		return
	var row: Dictionary = _items[abs_idx]
	var name := String(row.get("name", ""))
	var desc := String(row.get("description", ""))
	if desc == "":
		detail_label.text = name
	else:
		var cap := 80
		if desc.length() > cap:
			desc = desc.substr(0, cap - 1) + "…"
		detail_label.text = name + "\n" + desc


func _next_page() -> void:
	if _offset + PAGE_SIZE >= _total:
		return
	_offset += PAGE_SIZE
	_refresh_page()


func _prev_page() -> void:
	if _offset == 0:
		return
	_offset = maxi(0, _offset - PAGE_SIZE)
	_refresh_page()


# ─── Launch ────────────────────────────────────────────────────────────────

func _activate_cell(cell_index: int) -> void:
	if cell_index < 0 or cell_index >= _items_slice_size():
		return
	var abs_idx := _offset + cell_index
	if abs_idx >= _items.size():
		return
	var row: Dictionary = _items[abs_idx]
	var app_name := String(row.get("name", ""))
	if app_name == "":
		return
	_launch(app_name)


func _launch(app_name: String) -> void:
	# Mirror library.gd._launch: write /tmp/slothos-launch-game.sh, quit(43).
	# slothos-launch.sh execs this script — exit-code-43 path already wired.
	# LD_LIBRARY_PATH mirrors the retroarch launch so the H700 stock userland
	# can resolve moonlight's deps (libgamestream.so.4 etc.) from /mnt/vendor/lib.
	#
	# Flags are moonlight-embedded 2.7 syntax (NOT moonlight-qt):
	#   -width / -height / -fps / -codec / -app  (single dash, no equals)
	# settings.cfg [moonlight] resolution="WxH" is split here.
	var parts := _resolution.split("x", false, 1)
	# Explicit String type — GDScript can't infer the ternary over array index.
	var w: String = parts[0] if parts.size() >= 1 else "640"
	var h: String = parts[1] if parts.size() >= 2 else "480"
	var script := (
		"#!/bin/sh\n" +
		"# Written by SlothOS moonlight_games.gd\n" +
		"export LD_LIBRARY_PATH=/usr/lib32:/usr/lib:/mnt/vendor/lib\n" +
		"export DISPLAY=:0\n" +
		"exec %s stream %s -width %s -height %s -fps %d -codec %s -app \"%s\"\n"
	) % [_binary, _host, w, h, _fps, _codec, app_name]
	var f := FileAccess.open(LAUNCH_SCRIPT_PATH, FileAccess.WRITE)
	if f == null:
		push_error(LOG_PREFIX, " could not write ", LAUNCH_SCRIPT_PATH)
		return
	f.store_string(script)
	f.close()
	if OS.has_feature("Linux") or OS.has_feature("linux"):
		OS.execute("chmod", ["0755", LAUNCH_SCRIPT_PATH])
	print(LOG_PREFIX, " wrote launch script, quitting with 43")
	get_tree().quit(43)
