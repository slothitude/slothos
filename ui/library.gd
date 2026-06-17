extends Control
## SlothOS Phase 3.5 — ROM Library (browse-only, offline-first).
##
## Browse path reads from user://catalog.json (cached snapshot fetched from
## /api/catalog.json). Polls HEAD on open for cheap invalidation; a manual
## Refresh button forces a full re-fetch. The ⌕ tab hands off to the dedicated
## search scene (search.tscn); search.gd owns the query UI + /api/search call.
##
## Layout is responsive: 640×480 (RG35XX H, gamepad-only) gets 3 columns; larger
## viewports (Rog Ally / desktop, ≥800 px wide) get 6 columns and bigger cells.

const LOG_PREFIX := "slothos-lib:"

const SYSTEM_TABS := ["all", "arcade", "gba", "nes", "snes", "n64", "psx"]

# Special pseudo-tabs appended after the system tabs.
const TAB_REFRESH := "__refresh__"
const TAB_SEARCH := "__search__"

# Mirror of rom-server/cores.yaml retroarch core name per system.
const CORE_NAMES := {
	"gba": "mgba",
	"nes": "nestopia",
	"snes": "snes9x",
	"psx": "pcsx_rearmed",
	"arcade": "fbneo",
	"n64": "mupen64plus_next",
}

const LAUNCH_SCRIPT_PATH := "/tmp/slothos-launch-game.sh"

const PAGE_ROWS := 3   # rows visible per page; columns scale with viewport

@onready var system_tabs: HBoxContainer = $SystemTabs
@onready var grid: GridContainer = $Grid
@onready var page_header: Label = $PageHeader
@onready var detail_panel: PanelContainer = $DetailPanel
@onready var detail_label: Label = $DetailPanel/DetailLabel
@onready var download_bar: ProgressBar = $DownloadBar
@onready var download_label: Label = $DownloadLabel
@onready var footer: Label = $Footer

var _server_url: String = ""
var _roms_dir_template: String = ""
var _core_path: String = ""
var _launch_cmd_template: String = ""

var _cache_path: String = "user://catalog.json"
var _auto_refresh: bool = true

var _tab_buttons: Array[Button] = []
var _tab_codes: Array[String] = []     # parallels _tab_buttons; either system name or TAB_*
var _tab_index: int = 0
var _focus_in_tabs: bool = false

var _cells: Array[PanelContainer] = []
var _cell_index: int = 0

# Catalog cache (in-memory) — loaded from user://catalog.json.
# Each item: {id,title,system,filename,file_ext,file_size,boxart_status,description}
var _catalog: Array = []
var _catalog_loaded: bool = false

# Currently displayed slice (post-filter).
var _items: Array = []
var _total: int = 0
var _offset: int = 0
var _system_filter: String = ""      # "" = all

var _boxart_cache: Dictionary = {}   # (system,title) -> ImageTexture
var _boxart_request: HTTPRequest = null
var _boxart_pending_cell: int = -1

var _catalog_request: HTTPRequest = null
var _catalog_head_request: HTTPRequest = null
var _download_request: HTTPRequest = null
var _download_path: String = ""
var _pending_rom: Dictionary = {}

# Responsive state
var _is_small_screen: bool = true
var _grid_columns: int = 3
var _page_size: int = 9


func _ready() -> void:
	_load_settings()
	_build_tabs()
	_apply_responsive_layout()
	get_viewport().size_changed.connect(_on_size_changed)
	_load_catalog_from_cache()
	if _catalog_loaded:
		_apply_system_filter()
		_refresh_page()
		if _auto_refresh:
			_poll_catalog_head()
	else:
		_fetch_catalog(true)
	DisplayServer.window_set_mode(DisplayServer.WINDOW_MODE_FULLSCREEN)
	set_process(true)


# ─── Responsive layout ─────────────────────────────────────────────────────

func _on_size_changed() -> void:
	_apply_responsive_layout()
	_refresh_page()


func _apply_responsive_layout() -> void:
	var sz := get_viewport().get_visible_rect().size
	_is_small_screen = sz.x < 800
	_grid_columns = 3 if _is_small_screen else 6
	_page_size = _grid_columns * PAGE_ROWS
	grid.columns = _grid_columns
	_rebuild_cells_if_needed()

	var tex_size := Vector2(140, 200) if _is_small_screen else Vector2(200, 280)
	var f_title := 12 if _is_small_screen else 16
	var f_size := 11 if _is_small_screen else 14
	var f_desc := 10 if _is_small_screen else 12
	for cell in _cells:
		RomCell.apply_responsive(cell, tex_size, f_title, f_size, f_desc)

	footer.text = "A:Play   B:Back   L/R:Page" if _is_small_screen else "Enter:Play   Esc:Back   PgUp/PgDn:Page"


func _rebuild_cells_if_needed() -> void:
	# Tear down and rebuild if page capacity changed (viewport resize across breakpoint).
	if _cells.size() == _page_size:
		return
	for c in _cells:
		if c != null and is_instance_valid(c):
			c.get_parent().remove_child(c)
			c.queue_free()
	_cells.clear()
	# Hook boxart via per-cell gui_input for mouse clicks.
	for i in _page_size:
		var cell := RomCell.build_cell(grid, i)
		_cells.append(cell)
		cell.gui_input.connect(_on_cell_gui_input.bind(i))
	for cell in _cells:
		RomCell.clear_cell(cell)


# ─── Settings ──────────────────────────────────────────────────────────────

func _load_settings() -> void:
	var cfg := ConfigFile.new()
	var err := cfg.load("res://settings.cfg")
	if err != OK:
		push_warning(LOG_PREFIX, " settings.cfg load err=", err, " — using hard-coded fallback")
		_server_url = "http://192.168.0.33:8444"
		_roms_dir_template = "/mnt/sdcard/ROMs/{system}"
		_core_path = "/usr/lib/libretro"
		_launch_cmd_template = "retroarch -L {core_path}/{core_name}_libretro.so \"{rom}\""
		_cache_path = "user://catalog.json"
		_auto_refresh = true
		return
	_server_url = cfg.get_value("net", "server_url", "http://192.168.0.33:8444")
	_roms_dir_template = cfg.get_value("storage", "roms_dir", "/mnt/sdcard/ROMs/{system}")
	_core_path = cfg.get_value("launch", "core_path", "/usr/lib/libretro")
	_launch_cmd_template = cfg.get_value(
		"launch", "launch_cmd",
		"retroarch -L {core_path}/{core_name}_libretro.so \"{rom}\""
	)
	_cache_path = cfg.get_value("catalog", "cache_path", "user://catalog.json")
	_auto_refresh = cfg.get_value("catalog", "auto_refresh", true)
	print(LOG_PREFIX, " server=", _server_url, " cache=", _cache_path, " auto_refresh=", _auto_refresh)


# ─── Tabs ──────────────────────────────────────────────────────────────────

func _build_tabs() -> void:
	for sys_name in SYSTEM_TABS:
		_add_tab("All" if sys_name == "all" else sys_name.to_upper(), sys_name)
	_add_tab("⟳", TAB_REFRESH)
	_add_tab("⌕", TAB_SEARCH)


func _add_tab(label: String, code: String) -> void:
	var btn := Button.new()
	btn.text = label
	btn.focus_mode = Control.FOCUS_CLICK
	btn.add_theme_font_size_override("font_size", 16)
	_tab_buttons.append(btn)
	_tab_codes.append(code)
	system_tabs.add_child(btn)
	btn.pressed.connect(_on_tab_selected.bind(_tab_buttons.size() - 1))


# ─── Catalog cache: load + poll ────────────────────────────────────────────

func _load_catalog_from_cache() -> void:
	if not FileAccess.file_exists(_cache_path):
		_catalog_loaded = false
		return
	var f := FileAccess.open(_cache_path, FileAccess.READ)
	if f == null:
		print(LOG_PREFIX, " cache open failed")
		_catalog_loaded = false
		return
	var txt := f.get_as_text()
	f.close()
	var json := JSON.new()
	if json.parse(txt) != OK:
		print(LOG_PREFIX, " cache JSON parse err — ignoring cache")
		_catalog_loaded = false
		return
	var parsed = json.data
	if typeof(parsed) != TYPE_ARRAY:
		print(LOG_PREFIX, " cache JSON not an array — ignoring")
		_catalog_loaded = false
		return
	_catalog = parsed
	_catalog_loaded = true
	print(LOG_PREFIX, " loaded ", _catalog.size(), " items from cache")


func _poll_catalog_head() -> void:
	if _catalog_head_request == null:
		_catalog_head_request = HTTPRequest.new()
		_catalog_head_request.use_threads = true
		add_child(_catalog_head_request)
	var etag := _cached_etag()
	var headers := PackedStringArray()
	if etag != "":
		headers.append("If-None-Match: %s" % etag)
	print(LOG_PREFIX, " HEAD /api/catalog.json")
	var err := _catalog_head_request.request(
		"%s/api/catalog.json" % _server_url, headers, HTTPClient.METHOD_HEAD
	)
	if err != OK:
		print(LOG_PREFIX, " HEAD err ", err)


func _cached_etag() -> String:
	var meta_path := _cache_path + ".etag"
	if not FileAccess.file_exists(meta_path):
		return ""
	var f := FileAccess.open(meta_path, FileAccess.READ)
	if f == null:
		return ""
	var etag := f.get_as_text().strip_edges()
	f.close()
	return etag


func _save_cached_etag(etag: String) -> void:
	var f := FileAccess.open(_cache_path + ".etag", FileAccess.WRITE)
	if f != null:
		f.store_string(etag)
		f.close()


func _fetch_catalog(force: bool) -> void:
	if _catalog_request != null:
		print(LOG_PREFIX, " catalog fetch already in progress")
		return
	_catalog_request = HTTPRequest.new()
	_catalog_request.use_threads = true
	_catalog_request.download_file = _cache_path
	add_child(_catalog_request)
	_catalog_request.request_completed.connect(_on_catalog_fetched)
	if not _catalog_loaded:
		page_header.text = "Syncing catalog…"
	print(LOG_PREFIX, " GET /api/catalog.json (force=", force, ")")
	var err := _catalog_request.request("%s/api/catalog.json" % _server_url)
	if err != OK:
		page_header.text = "Network error: %d" % err
		_catalog_request.queue_free()
		_catalog_request = null


func _on_catalog_fetched(result: int, code: int, headers: PackedStringArray, _body: PackedByteArray) -> void:
	var etag := _header_value(headers, "etag")
	if etag != "":
		_save_cached_etag(etag)
	_catalog_request.queue_free()
	_catalog_request = null
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		if not _catalog_loaded:
			page_header.text = "Catalog fetch failed (result=%d code=%d)" % [result, code]
		else:
			print(LOG_PREFIX, " catalog refresh failed, using cached")
		return
	var previous_count := _catalog.size()
	_load_catalog_from_cache()
	if not _catalog_loaded:
		page_header.text = "Catalog parse failed"
		return
	_apply_system_filter()
	_refresh_page()
	print(LOG_PREFIX, " catalog refreshed: ", previous_count, " → ", _catalog.size())


func _header_value(headers: PackedStringArray, key: String) -> String:
	var kl := key.to_lower()
	for h in headers:
		var colon := h.find(":")
		if colon < 0:
			continue
		var hk := h.substr(0, colon).strip_edges().to_lower()
		if hk == kl:
			return h.substr(colon + 1).strip_edges()
	return ""


# ─── In-memory filter + paging ─────────────────────────────────────────────

func _apply_system_filter() -> void:
	if _system_filter == "":
		_catalog.sort_custom(Callable(self, "_compare_catalog_by_title"))
		_items = _catalog.duplicate()
	else:
		var out: Array = []
		for row in _catalog:
			if String(row.get("system", "")) == _system_filter:
				out.append(row)
		out.sort_custom(Callable(self, "_compare_catalog_by_title"))
		_items = out
	_total = _items.size()
	_offset = 0


func _compare_catalog_by_title(a: Dictionary, b: Dictionary) -> bool:
	return String(a.get("title", "")).to_lower() < String(b.get("title", "")).to_lower()


# ─── Page render (in-memory slice) ─────────────────────────────────────────

func _refresh_page() -> void:
	for cell in _cells:
		RomCell.clear_cell(cell)
	if not _catalog_loaded:
		page_header.text = "No catalog — press ⟳ to sync"
		return
	if _items.is_empty():
		page_header.text = "No ROMs" if _system_filter == "" else "No %s ROMs" % _system_filter.to_upper()
		return
	var page_end := mini(_offset + _page_size, _total)
	for i in range(_offset, page_end):
		var cell_idx := i - _offset
		var row: Dictionary = _items[i]
		var cell: PanelContainer = _cells[cell_idx]
		RomCell.populate_cell(cell, row, not _is_small_screen)
	_show_page_header()
	_cell_index = 0
	_focus_in_tabs = false
	_update_focus_visual()


func _show_page_header() -> void:
	var page_num := (_offset / _page_size) + 1
	var total_pages := maxi(1, ceili(float(_total) / float(_page_size)))
	var first := _offset + 1
	var last := mini(_offset + _items_slice_size(), _total)
	page_header.text = "Page %d/%d · Showing %d–%d of %d" % [page_num, total_pages, first, last, _total]


func _items_slice_size() -> int:
	return mini(_page_size, maxi(0, _total - _offset))


# ─── Boxart lazy-load ──────────────────────────────────────────────────────

func _request_boxart_for(cell_index: int) -> void:
	if cell_index < 0 or cell_index >= _items_slice_size():
		return
	var abs_idx := _offset + cell_index
	if abs_idx >= _items.size():
		return
	var row: Dictionary = _items[abs_idx]
	var sys := String(row.get("system", ""))
	var title := String(row.get("title", ""))
	var cache_key := "%s/%s" % [sys, title]
	if _boxart_cache.has(cache_key):
		RomCell.set_boxart(_cells[cell_index], _boxart_cache[cache_key])
		return
	RomCell.set_boxart(_cells[cell_index], null)
	if _boxart_request == null:
		_boxart_request = HTTPRequest.new()
		_boxart_request.use_threads = true
		add_child(_boxart_request)
		_boxart_request.request_completed.connect(_on_boxart_completed)
	_boxart_pending_cell = cell_index
	var url := "%s/boxart/%s/%s" % [_server_url, sys, title.uri_encode()]
	print(LOG_PREFIX, " GET boxart ", url)
	var err := _boxart_request.request(url)
	if err != OK:
		print(LOG_PREFIX, " boxart request err ", err)


func _on_boxart_completed(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray) -> void:
	var cell_idx := _boxart_pending_cell
	_boxart_pending_cell = -1
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		return
	if cell_idx < 0 or cell_idx >= _items_slice_size():
		return
	var abs_idx := _offset + cell_idx
	if abs_idx >= _items.size():
		return
	var row: Dictionary = _items[abs_idx]
	var cache_key := "%s/%s" % [String(row.get("system", "")), String(row.get("title", ""))]
	var img := Image.new()
	var err := img.load_png_from_buffer(body)
	if err != OK:
		print(LOG_PREFIX, " png decode err ", err)
		return
	var tex := ImageTexture.create_from_image(img)
	_boxart_cache[cache_key] = tex
	if cell_idx < _cells.size():
		RomCell.set_boxart(_cells[cell_idx], tex)


# ─── Input / navigation ────────────────────────────────────────────────────

func _input(event: InputEvent) -> void:
	if event.is_action_pressed("ui_cancel"):
		get_viewport().set_input_as_handled()
		get_tree().change_scene_to_file("res://main.tscn")
		return
	if event.is_action_pressed("ui_page_down"):
		_next_page()
		get_viewport().set_input_as_handled()
		return
	if event.is_action_pressed("ui_page_up"):
		_prev_page()
		get_viewport().set_input_as_handled()
		return
	if _focus_in_tabs:
		if event.is_action_pressed("ui_left"):
			_move_tab(-1)
			get_viewport().set_input_as_handled()
		elif event.is_action_pressed("ui_right"):
			_move_tab(1)
			get_viewport().set_input_as_handled()
		elif event.is_action_pressed("ui_down"):
			_focus_in_tabs = false
			_cell_index = 0
			_update_focus_visual()
			get_viewport().set_input_as_handled()
		elif event.is_action_pressed("ui_accept"):
			_on_tab_selected(_tab_index)
			get_viewport().set_input_as_handled()
	else:
		if event.is_action_pressed("ui_left"):
			_move_cell(-1, 0)
			get_viewport().set_input_as_handled()
		elif event.is_action_pressed("ui_right"):
			_move_cell(1, 0)
			get_viewport().set_input_as_handled()
		elif event.is_action_pressed("ui_up"):
			_move_cell(0, -1)
			get_viewport().set_input_as_handled()
		elif event.is_action_pressed("ui_down"):
			if _cell_index < _grid_columns:
				_focus_in_tabs = true
				_update_focus_visual()
			else:
				_move_cell(0, 1)
			get_viewport().set_input_as_handled()
		elif event.is_action_pressed("ui_accept"):
			_activate_cell(_cell_index)
			get_viewport().set_input_as_handled()


func _process(_delta: float) -> void:
	if _download_request == null:
		return
	var body := _download_request.get_body_size()
	var got := _download_request.get_downloaded_bytes()
	if body > 0:
		download_bar.max_value = float(body)
		download_bar.value = float(got)
		download_label.text = "Downloading… %s / %s" % [RomCell.format_size(int(got)), RomCell.format_size(int(body))]


func _on_cell_gui_input(event: InputEvent, cell_index: int) -> void:
	if event is InputEventMouseButton and event.pressed and event.button_index == MOUSE_BUTTON_LEFT:
		if cell_index < 0 or cell_index >= _items_slice_size():
			return
		_cell_index = cell_index
		_focus_in_tabs = false
		_update_focus_visual()
		_activate_cell(cell_index)


func _move_cell(dx: int, dy: int) -> void:
	var visible_count := _items_slice_size()
	if visible_count == 0:
		return
	var col: int = _cell_index % _grid_columns
	var row: int = _cell_index / _grid_columns
	var new_col: int = clampi(col + dx, 0, _grid_columns - 1)
	var new_row: int = clampi(row + dy, 0, maxi(0, (visible_count - 1) / _grid_columns))
	var new_idx: int = new_row * _grid_columns + new_col
	if new_idx >= visible_count:
		new_idx = visible_count - 1
	_cell_index = new_idx
	_update_focus_visual()


func _move_tab(direction: int) -> void:
	_tab_index = clamp(_tab_index + direction, 0, _tab_buttons.size() - 1)
	_update_focus_visual()


func _update_focus_visual() -> void:
	for i in _cells.size():
		_cells[i].modulate = Color(0.7, 0.7, 0.7, 0.85) if (i != _cell_index or _focus_in_tabs) else Color(1, 1, 1, 1)
	for i in _tab_buttons.size():
		_tab_buttons[i].modulate = Color(1, 0.85, 0.35, 1) if (i == _tab_index and _focus_in_tabs) else Color(1, 1, 1, 1)
	if not _focus_in_tabs and _cell_index < _items_slice_size():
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
	var title := String(row.get("title", ""))
	var sys := String(row.get("system", ""))
	var size_str := RomCell.format_size(int(row.get("file_size", 0)))
	var desc := String(row.get("description", ""))
	var header := "%s (%s) · %s" % [title, sys, size_str]
	if desc == "":
		detail_label.text = header
	else:
		# Cap description length so the panel doesn't overflow on small screens.
		var cap := 80 if _is_small_screen else 240
		if desc.length() > cap:
			desc = desc.substr(0, cap - 1) + "…"
		detail_label.text = header + "\n" + desc


func _next_page() -> void:
	if _offset + _page_size >= _total:
		return
	_offset += _page_size
	_refresh_page()


func _prev_page() -> void:
	if _offset == 0:
		return
	_offset = maxi(0, _offset - _page_size)
	_refresh_page()


func _on_tab_selected(idx: int) -> void:
	_tab_index = idx
	var code: String = _tab_codes[idx]
	if code == TAB_REFRESH:
		_focus_in_tabs = false
		_fetch_catalog(true)
		return
	if code == TAB_SEARCH:
		# Hand off to dedicated search scene — browse state survives via the
		# on-disk catalog cache, so coming back is instant (cache-first load).
		get_tree().change_scene_to_file("res://search.tscn")
		return
	_system_filter = "" if code == "all" else code
	_offset = 0
	_apply_system_filter()
	_refresh_page()


# ─── Download + launch ─────────────────────────────────────────────────────

func _activate_cell(cell_index: int) -> void:
	if cell_index < 0 or cell_index >= _items_slice_size():
		return
	if _download_request != null:
		print(LOG_PREFIX, " download already in progress")
		return
	var abs_idx := _offset + cell_index
	if abs_idx >= _items.size():
		return
	var row: Dictionary = _items[abs_idx]
	var sys := String(row.get("system", ""))
	var filename := String(row.get("filename", ""))
	var file_size := int(row.get("file_size", 0))
	if sys == "" or filename == "":
		return
	if not CORE_NAMES.has(sys):
		_show_status("No core mapping for system: %s" % sys)
		return
	var roms_dir := _roms_dir_template.replace("{system}", sys)
	var local_path := roms_dir.rstrip("/") + "/" + filename

	# Skip download if already present with matching size.
	if FileAccess.file_exists(local_path):
		var existing_size := FileAccess.get_size(local_path)
		if existing_size == file_size:
			print(LOG_PREFIX, " already cached ", local_path)
			_launch(row, local_path)
			return

	DirAccess.make_dir_recursive_absolute(local_path.get_base_dir())
	_pending_rom = row
	_download_path = local_path
	if _download_request == null:
		_download_request = HTTPRequest.new()
		_download_request.use_threads = true
		add_child(_download_request)
		_download_request.request_completed.connect(_on_download_completed)
	_download_request.download_file = local_path
	download_bar.visible = true
	download_label.visible = true
	download_label.text = "Downloading %s…" % filename
	download_bar.value = 0
	var url := "%s/roms/%s/%s" % [_server_url, sys, filename.uri_encode()]
	print(LOG_PREFIX, " GET rom ", url, " -> ", local_path)
	var err := _download_request.request(url)
	if err != OK:
		_show_status("Download start failed: %d" % err)
		_download_request = null
		return


func _on_download_completed(result: int, code: int, _headers: PackedStringArray, _body: PackedByteArray) -> void:
	download_bar.visible = false
	download_label.visible = false
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		_show_status("Download failed (result=%d code=%d)" % [result, code])
		_download_request = null
		return
	var local_path := _download_path
	_download_request = null
	_launch(_pending_rom, local_path)


func _launch(row: Dictionary, local_path: String) -> void:
	var sys := String(row.get("system", ""))
	var core_name := String(CORE_NAMES.get(sys, ""))
	if core_name == "":
		_show_status("Unknown core for system %s" % sys)
		return
	var cmd := _launch_cmd_template \
		.replace("{core_path}", _core_path) \
		.replace("{core_name}", core_name) \
		.replace("{rom}", local_path)
	# Write one-shot launcher (mode 0755). slothos-launch.sh execs it on rc=43.
	var script := "#!/bin/sh\n# Written by SlothOS library.gd\nexec %s\n" % cmd
	var f := FileAccess.open(LAUNCH_SCRIPT_PATH, FileAccess.WRITE)
	if f == null:
		push_error(LOG_PREFIX, " could not write ", LAUNCH_SCRIPT_PATH)
		_show_status("Cannot write launch script")
		return
	f.store_string(script)
	f.close()
	# chmod +x (Godot's FileAccess has no mode API; do it via OS.execute on device).
	if OS.has_feature("Linux") or OS.has_feature("linux"):
		OS.execute("chmod", ["0755", LAUNCH_SCRIPT_PATH])
	print(LOG_PREFIX, " wrote launch script, quitting with 43")
	get_tree().quit(43)


func _show_status(msg: String) -> void:
	print(LOG_PREFIX, " ", msg)
	download_label.visible = true
	download_label.text = msg
