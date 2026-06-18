extends Control
## SlothOS Phase 3.5 — ROM Library (browse-only, offline-first).
##
## Browse path reads from user://catalog.json (cached snapshot fetched from
## /api/catalog.json). Polls HEAD on open for cheap invalidation; a manual
## Refresh button forces a full re-fetch. The ⌕ tab hands off to the dedicated
## search scene (search.tscn); search.gd owns the query UI + /api/search call.
##
## Layout is container-driven (VBox + MarginContainer) pinned to the 640×480
## viewport (RG35XX H, gamepad-only). 3 columns, fixed page size.

const LOG_PREFIX := "slothos-lib:"

# Explicit preload — Godot 4.5's class_name global resolution is flaky; doing
# this explicitly is portable across 4.5 and 4.6.
const RomCell = preload("res://rom_cell.gd")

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

# Where the auto-generated device UUID lives if no explicit id is configured.
const DEVICE_ID_FILE := "user://device_id.txt"

# Persisted-launch marker file — presence in _ready() triggers an upload of the
# device's local save back to /api/saves/{device_id}/{rom_id}, then it's deleted
# so it only fires once per launch.
const LAST_LAUNCH_PATH_DEFAULT := "user://last_launch.json"

# Server enforces a 16 MB cap on save uploads; refuse to send anything larger.
const SAVE_UPLOAD_MAX_BYTES := 16 * (1 << 20)

const PAGE_ROWS := 2  # 3 rows exceeded the 640×480 grid budget; 2 fits comfortably
const GRID_COLUMNS := 3
const PAGE_SIZE := PAGE_ROWS * GRID_COLUMNS  # 9

@onready var system_tabs: HBoxContainer = $Margin/Column/SystemTabs
@onready var grid: GridContainer = $Margin/Column/Grid
@onready var page_header: Label = $Margin/Column/PageHeader
@onready var detail_panel: PanelContainer = $Margin/Column/DetailPanel
@onready var detail_label: Label = $Margin/Column/DetailPanel/DetailLabel
@onready var download_bar: ProgressBar = $Margin/Column/DownloadBar
@onready var download_label: Label = $Margin/Column/DownloadLabel
@onready var footer: Label = $Margin/Column/Footer

var _server_url: String = ""
var _roms_dir_template: String = ""
var _core_path: String = ""
var _launch_cmd_template: String = ""

var _cache_path: String = "user://catalog.json"
var _auto_refresh: bool = true

# Save-state sync settings (Phase 3.6).
var _device_id: String = ""
var _local_save_dir_template: String = "/mnt/sdcard/ROMs/{system}"
var _srm_template: String = "{filename_base}.srm"
var _state_template: String = "{filename_base}.state"
var _last_launch_path: String = LAST_LAUNCH_PATH_DEFAULT

# Active HTTPRequest for the post-launch upload (created on demand in _ready()).
# One-shot: freed in its own completion callback.
var _save_upload_request: HTTPRequest = null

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

# Boxart prefetch pool: up to PREFETCH_LIMIT concurrent HTTPRequest nodes in flight.
# Each request stores its own metadata (cell_idx, cache_key, title_at_request) so
# the shared completion callback can resolve the right cell and detect stale cells.
const PREFETCH_LIMIT := 6
var _boxart_inflight: Array[HTTPRequest] = []    # currently in-flight requests
var _boxart_queue: Array[Dictionary] = []        # pending {cell_idx, cache_key, url, title_at_request}

var _catalog_request: HTTPRequest = null
var _catalog_head_request: HTTPRequest = null
var _download_request: HTTPRequest = null
var _download_path: String = ""
var _pending_rom: Dictionary = {}


func _ready() -> void:
	_load_settings()
	_check_pending_save_upload()
	_build_tabs()
	_build_cells()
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


# ─── Cells ─────────────────────────────────────────────────────────────────

func _build_cells() -> void:
	for i in PAGE_SIZE:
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
		push_warning(LOG_PREFIX, " settings.cfg load err=", err, " - using hard-coded fallback")
		_server_url = "http://192.168.0.33:8444"
		_roms_dir_template = "/mnt/sdcard/ROMs/{system}"
		_core_path = "/mnt/vendor/deep/retro/cores"
		_launch_cmd_template = "/mnt/vendor/deep/retro/retroarch -L {core_path}/{core_name}_libretro.so \"{rom}\""
		_cache_path = "user://catalog.json"
		_auto_refresh = true
		_local_save_dir_template = "/mnt/sdcard/ROMs/{system}"
		_srm_template = "{filename_base}.srm"
		_state_template = "{filename_base}.state"
		_last_launch_path = LAST_LAUNCH_PATH_DEFAULT
	else:
		_server_url = cfg.get_value("net", "server_url", "http://192.168.0.33:8444")
		_roms_dir_template = cfg.get_value("storage", "roms_dir", "/mnt/sdcard/ROMs/{system}")
		_core_path = cfg.get_value("launch", "core_path", "/mnt/vendor/deep/retro/cores")
		_launch_cmd_template = cfg.get_value(
			"launch", "launch_cmd",
			"/mnt/vendor/deep/retro/retroarch -L {core_path}/{core_name}_libretro.so \"{rom}\""
		)
		_cache_path = cfg.get_value("catalog", "cache_path", "user://catalog.json")
		_auto_refresh = cfg.get_value("catalog", "auto_refresh", true)
		_local_save_dir_template = cfg.get_value(
			"saves", "local_save_dir", "/mnt/sdcard/ROMs/{system}"
		)
		_srm_template = cfg.get_value("saves", "srm_template", "{filename_base}.srm")
		_state_template = cfg.get_value("saves", "state_template", "{filename_base}.state")
		_last_launch_path = cfg.get_value(
			"saves", "last_launch_path", LAST_LAUNCH_PATH_DEFAULT
		)
	_resolve_device_id(cfg)
	print(LOG_PREFIX, " server=", _server_url, " cache=", _cache_path,
		" auto_refresh=", _auto_refresh, " device_id=", _device_id)


# Resolve device_id with this precedence:
#   1. [device] id in settings.cfg (non-empty)
#   2. $HOSTNAME env (set by stock Anbernic init scripts)
#   3. user://device_id.txt — generated UUIDv4 on first run, persisted forever.
# Documented in CLAUDE.md gotcha: device has no hwid tool, so this is the layering.
func _resolve_device_id(cfg: ConfigFile) -> void:
	var explicit: String = String(cfg.get_value("device", "id", "")).strip_edges()
	if explicit != "":
		_device_id = explicit
		return
	var env_host: String = OS.get_environment("HOSTNAME").strip_edges()
	if env_host != "":
		_device_id = env_host
		return
	if FileAccess.file_exists(DEVICE_ID_FILE):
		var f := FileAccess.open(DEVICE_ID_FILE, FileAccess.READ)
		if f != null:
			var stored := f.get_as_text().strip_edges()
			f.close()
			if stored != "":
				_device_id = stored
				return
	var generated := _generate_uuid_v4()
	_device_id = generated
	var f := FileAccess.open(DEVICE_ID_FILE, FileAccess.WRITE)
	if f != null:
		f.store_string(generated)
		f.close()
	print(LOG_PREFIX, " generated new device_id=", generated)


# Minimal RFC 4122 v4 (random) UUID. Godot has no UUID built-in.
func _generate_uuid_v4() -> String:
	var rng := RandomNumberGenerator.new()
	rng.randomize()
	var b := PackedByteArray()
	b.resize(16)
	for i in 16:
		b[i] = rng.randi() & 0xFF
	# Set version (4) and variant (10xx).
	b[6] = (b[6] & 0x0F) | 0x40
	b[8] = (b[8] & 0x3F) | 0x80
	return "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x" % [
		b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
		b[8], b[9], b[10], b[11], b[12], b[13], b[14], b[15],
	]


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
	var page_end := mini(_offset + PAGE_SIZE, _total)
	for i in range(_offset, page_end):
		var cell_idx := i - _offset
		var row: Dictionary = _items[i]
		var cell: PanelContainer = _cells[cell_idx]
		RomCell.populate_cell(cell, row, false)
	_show_page_header()
	_cell_index = 0
	_focus_in_tabs = false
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


# ─── Boxart lazy-load (pooled prefetch) ─────────────────────────────────────
#
# The pool supports up to PREFETCH_LIMIT (6) concurrent HTTPRequests. Overflow
# fetches are queued in _boxart_queue and drained as slots free up. Each request
# node carries its own metadata so the shared completion callback can resolve
# the originating cell and detect page changes / cleared cells.
#
# Stale detection: the row title captured at request time is stored on the
# request node as meta "title_at_request". On completion, we verify the row
# currently at _offset+cell_idx still has the same title. If it doesn't (page
# flipped, filter changed), we still cache the texture but don't paint the cell.

func _request_boxart_for(cell_index: int) -> void:
	# Focused-cell immediate path. Called from _update_focus_visual.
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
	# If a fetch is already in flight or queued for this key, don't duplicate.
	if _is_boxart_pending(cache_key):
		return
	var url := "%s/boxart/%s/%s" % [_server_url, sys, title.uri_encode()]
	_spawn_boxart_request(cell_index, cache_key, title, url)


# Iterate the visible page and prefetch boxart for every cell that's missing it.
# Called from _refresh_page() after _update_focus_visual() so the focused cell's
# immediate fetch (above) is already queued; the remaining cells get queued here.
func _prefetch_page_boxarts() -> void:
	var slice_size := _items_slice_size()
	for cell_idx in range(slice_size):
		var abs_idx := _offset + cell_idx
		if abs_idx >= _items.size():
			break
		var row: Dictionary = _items[abs_idx]
		var sys := String(row.get("system", ""))
		var title := String(row.get("title", ""))
		var cache_key := "%s/%s" % [sys, title]
		if _boxart_cache.has(cache_key):
			# Already cached — paint immediately.
			RomCell.set_boxart(_cells[cell_idx], _boxart_cache[cache_key])
			continue
		# Skip if already inflight or queued.
		if _is_boxart_pending(cache_key):
			continue
		var url := "%s/boxart/%s/%s" % [_server_url, sys, title.uri_encode()]
		_spawn_boxart_request(cell_idx, cache_key, title, url)


# Returns true if cache_key is already in flight or queued.
func _is_boxart_pending(cache_key: String) -> bool:
	for req in _boxart_inflight:
		if String(req.get_meta("cache_key", "")) == cache_key:
			return true
	for entry in _boxart_queue:
		if String(entry.get("cache_key", "")) == cache_key:
			return true
	return false


# Spawn an HTTPRequest for one boxart fetch, or queue it if the pool is full.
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


# Actually create the HTTPRequest node and fire it.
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
	print(LOG_PREFIX, " GET boxart ", url, " cell=", cell_idx,
		" inflight=", _boxart_inflight.size())
	var err := req.request(url)
	if err != OK:
		print(LOG_PREFIX, " boxart request err ", err)
		_finish_boxart_request(req)


# Shared completion callback. req is bound at connect time so we know which
# request fired without relying on member state.
func _on_boxart_completed(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray, req: HTTPRequest) -> void:
	var cell_idx: int = req.get_meta("cell_idx", -1)
	var cache_key: String = req.get_meta("cache_key", "")
	var title_at_request: String = req.get_meta("title_at_request", "")
	_finish_boxart_request(req)
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		return
	var img := Image.new()
	if img.load_png_from_buffer(body) != OK:
		print(LOG_PREFIX, " png decode err for ", cache_key)
		return
	var tex := ImageTexture.create_from_image(img)
	_boxart_cache[cache_key] = tex
	# Stale check: only paint if the cell still shows the same row.
	if cell_idx < 0 or cell_idx >= _items_slice_size():
		return  # page flipped; texture is cached for next time.
	var abs_idx := _offset + cell_idx
	if abs_idx >= _items.size():
		return
	var current_title := String(_items[abs_idx].get("title", ""))
	if current_title != title_at_request:
		return  # row at this slot changed; don't paint wrong art.
	# Cell-still-visible check (RomCell.clear_cell sets visible=false).
	if cell_idx < _cells.size() and _cells[cell_idx].visible:
		RomCell.set_boxart(_cells[cell_idx], tex)


# Remove req from inflight list, free it, then drain the queue if slots are open.
func _finish_boxart_request(req: HTTPRequest) -> void:
	_boxart_inflight.erase(req)
	req.queue_free()
	_drain_boxart_queue()


func _drain_boxart_queue() -> void:
	while _boxart_queue.size() > 0 and _boxart_inflight.size() < PREFETCH_LIMIT:
		var entry: Dictionary = _boxart_queue.pop_front()
		_do_boxart_request(entry)


# ─── Input / navigation ────────────────────────────────────────────────────

var _r2_latched := false  # axis-latch: only fire page-down once per R2 press
var _l2_latched := false


func _input(event: InputEvent) -> void:
	# Manual axis fallback for L2/R2 triggers with edge-detect latch:
	# analog axis events fire continuously while the trigger is held, so
	# without a latch, _next_page would fire ~30x per single press.
	if event is InputEventJoypadMotion:
		if event.axis == 5:
			if event.axis_value > 0.5 and not _r2_latched:
				_r2_latched = true
				print(LOG_PREFIX, " R2 axis-edge page_down fired")
				_next_page()
				_mark_input_handled()
				return
			elif event.axis_value < 0.3:
				_r2_latched = false
		if event.axis == 4:
			if event.axis_value > 0.5 and not _l2_latched:
				_l2_latched = true
				print(LOG_PREFIX, " L2 axis-edge page_up fired")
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
	if _focus_in_tabs:
		if event.is_action_pressed("ui_left"):
			_move_tab(-1)
			_mark_input_handled()
		elif event.is_action_pressed("ui_right"):
			_move_tab(1)
			_mark_input_handled()
		elif event.is_action_pressed("ui_down"):
			_focus_in_tabs = false
			_cell_index = 0
			_update_focus_visual()
			_mark_input_handled()
		elif event.is_action_pressed("ui_accept"):
			_on_tab_selected(_tab_index)
			_mark_input_handled()
	else:
		if event.is_action_pressed("ui_left"):
			_move_cell(-1, 0)
			_mark_input_handled()
		elif event.is_action_pressed("ui_right"):
			_move_cell(1, 0)
			_mark_input_handled()
		elif event.is_action_pressed("ui_up"):
			# Top row → tabs are above the grid, so up from row 0 hands focus up.
			if _cell_index < GRID_COLUMNS:
				_focus_in_tabs = true
				_update_focus_visual()
			else:
				_move_cell(0, -1)
			_mark_input_handled()
		elif event.is_action_pressed("ui_down"):
			# Bottom row → no row below; _move_cell's clamp makes this a no-op.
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
	var col: int = _cell_index % GRID_COLUMNS
	var row: int = _cell_index / GRID_COLUMNS
	var new_col: int = clampi(col + dx, 0, GRID_COLUMNS - 1)
	var new_row: int = clampi(row + dy, 0, maxi(0, (visible_count - 1) / GRID_COLUMNS))
	var new_idx: int = new_row * GRID_COLUMNS + new_col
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
		# Cap description length so the panel doesn't overflow.
		var cap := 80
		if desc.length() > cap:
			desc = desc.substr(0, cap - 1) + "…"
		detail_label.text = header + "\n" + desc


func _next_page() -> void:
	if _offset + PAGE_SIZE >= _total:
		print(LOG_PREFIX, " _next_page SKIP — at end (offset=", _offset, " total=", _total, ")")
		return
	_offset += PAGE_SIZE
	print(LOG_PREFIX, " _next_page → offset=", _offset, " page=", (_offset / PAGE_SIZE) + 1)
	_refresh_page()


func _prev_page() -> void:
	if _offset == 0:
		print(LOG_PREFIX, " _prev_page SKIP — at start")
		return
	_offset = maxi(0, _offset - PAGE_SIZE)
	print(LOG_PREFIX, " _prev_page → offset=", _offset, " page=", (_offset / PAGE_SIZE) + 1)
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
			_sync_cloud_save_then_launch(row, local_path)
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
	_sync_cloud_save_then_launch(_pending_rom, local_path)


# Phase 3.6 save-state sync — pre-launch side.
#
# Before launching the emulator, fetch any cloud save from
# /api/saves/{device_id}/{rom_id} and write it to the device's retroarch save
# path. The server returns 200 with bytes, or 204 with empty body when no cloud
# save exists yet (first play). Both 204 and network errors are tolerated
# silently — the emulator just runs without a synced save.
#
# After the (best-effort) cloud sync, we persist {rom_id, rom_title, save_path,
# device_id} to user://last_launch.json, THEN quit(43). On the next Godot boot,
# _check_pending_save_upload() reads it back and uploads the local save file
# (whichever of .srm/.state exists) — also best-effort.
func _sync_cloud_save_then_launch(row: Dictionary, local_path: String) -> void:
	# Compute the two candidate save paths retroarch will use for this ROM.
	var save_paths := _compute_local_save_paths(row, local_path)
	# Persist launch context BEFORE we fire the cloud fetch — if the network
	# hangs or Godot is killed mid-fetch, we still want the post-exit upload to
	# find this file on next boot. (Cloud download goes to save_paths[0].)
	_write_last_launch(row, save_paths)
	_fetch_cloud_save(row, save_paths)


# Compute the device-local save file paths for this ROM.
# Returns [srm_path, state_path]. Both use _local_save_dir_template.
func _compute_local_save_paths(row: Dictionary, local_path: String) -> PackedStringArray:
	var sys := String(row.get("system", ""))
	var filename := String(row.get("filename", local_path.get_file()))
	var filename_base := filename.get_basename()
	var save_dir := _local_save_dir_template.replace("{system}", sys)
	var srm_name := _srm_template.replace("{filename_base}", filename_base)
	var state_name := _state_template.replace("{filename_base}", filename_base)
	var srm_path := save_dir.rstrip("/") + "/" + srm_name
	var state_path := save_dir.rstrip("/") + "/" + state_name
	return PackedStringArray([srm_path, state_path])


func _fetch_cloud_save(row: Dictionary, save_paths: PackedStringArray) -> void:
	var rom_id := int(row.get("id", 0))
	if rom_id <= 0 or _device_id == "":
		print(LOG_PREFIX, " cloud save skipped: rom_id=", rom_id, " device_id=\"", _device_id, "\"")
		_do_launch(row)
		return
	var req := HTTPRequest.new()
	req.use_threads = true
	add_child(req)
	# Stash on metadata so the callback can find save_paths.
	req.set_meta("save_paths", save_paths)
	req.set_meta("row", row)
	req.request_completed.connect(_on_cloud_save_fetched)
	var url := "%s/api/saves/%s/%d" % [_server_url, _device_id.uri_encode(), rom_id]
	print(LOG_PREFIX, " GET cloud save ", url)
	var err := req.request(url)
	if err != OK:
		print(LOG_PREFIX, " cloud save request err ", err)
		req.queue_free()
		_do_launch(row)


func _on_cloud_save_fetched(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray) -> void:
	var req: HTTPRequest = get_child(get_child_count() - 1)  # safe-ish; we just added it
	# Find the request by walking children — needed because we don't keep a ref.
	# (Simpler than a member var: this is fire-once, low-frequency.)
	for c in get_children():
		if c is HTTPRequest and c.has_meta("save_paths"):
			req = c
			break
	if req == null:
		push_warning(LOG_PREFIX, " cloud save callback couldn't find its request")
		return
	var save_paths: PackedStringArray = req.get_meta("save_paths", PackedStringArray())
	var row: Dictionary = req.get_meta("row", {})
	req.queue_free()
	if result != HTTPRequest.RESULT_SUCCESS:
		# Network error — tolerate, just launch without cloud save.
		print(LOG_PREFIX, " cloud save fetch failed (result=", result, ") — launching anyway")
		_do_launch(row)
		return
	if code == 204:
		print(LOG_PREFIX, " no cloud save yet (204) — launching")
		_do_launch(row)
		return
	if code != 200:
		print(LOG_PREFIX, " cloud save fetch unexpected code=", code, " — launching anyway")
		_do_launch(row)
		return
	if body.is_empty():
		print(LOG_PREFIX, " cloud save 200 with empty body — launching")
		_do_launch(row)
		return
	# Write the cloud save to save_paths[0] (.srm). Retroarch will read SRAM
	# from here on launch. We do NOT touch save_paths[1] (.state) — savestate
	# slots are left to retroarch's own bookkeeping.
	if save_paths.size() < 1:
		_do_launch(row)
		return
	var srm_path: String = save_paths[0]
	DirAccess.make_dir_recursive_absolute(srm_path.get_base_dir())
	var f := FileAccess.open(srm_path, FileAccess.WRITE)
	if f == null:
		push_warning(LOG_PREFIX, " could not open local save for write: ", srm_path)
		_do_launch(row)
		return
	f.store_buffer(body)
	f.close()
	print(LOG_PREFIX, " cloud save restored → ", srm_path, " (", body.size(), " bytes)")
	_do_launch(row)


func _write_last_launch(row: Dictionary, save_paths: PackedStringArray) -> void:
	var payload := {
		"rom_id": int(row.get("id", 0)),
		"rom_title": String(row.get("title", "")),
		"system": String(row.get("system", "")),
		"device_id": _device_id,
		"save_paths": save_paths,
	}
	var f := FileAccess.open(_last_launch_path, FileAccess.WRITE)
	if f == null:
		push_warning(LOG_PREFIX, " could not write last_launch to ", _last_launch_path)
		return
	f.store_string(JSON.stringify(payload))
	f.close()


func _do_launch(row: Dictionary) -> void:
	# Re-resolve local_path from the row — row alone is enough for the launch.
	var sys := String(row.get("system", ""))
	var filename := String(row.get("filename", ""))
	var roms_dir := _roms_dir_template.replace("{system}", sys)
	var local_path := roms_dir.rstrip("/") + "/" + filename
	_launch(row, local_path)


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
	# LD_LIBRARY_PATH is required by the stock Anbernic retroarch binary at
	# /mnt/vendor/deep/retro/retroarch (per /mnt/vendor/ctrl/loadapp.sh). Set
	# here rather than in settings.cfg launch_cmd because the `=` chars in
	# the value trip Godot's ConfigFile parser.
	var script := "#!/bin/sh\n# Written by SlothOS library.gd\nexport LD_LIBRARY_PATH=/usr/lib32:/usr/lib:/mnt/vendor/lib\nexec %s\n" % cmd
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


# ─── Save-state sync — post-exit upload (next Godot boot) ──────────────────
#
# Called once at the top of _ready(). If user://last_launch.json exists, this
# Godot process is the post-emulator-exit boot, and we should upload the local
# save file (whichever of .srm/.state exists and is non-empty) back to the
# server, then delete the marker so it doesn't fire twice.
#
# Failure modes are tolerated silently — the UI must not block on the network.
func _check_pending_save_upload() -> void:
	if not FileAccess.file_exists(_last_launch_path):
		return
	var f := FileAccess.open(_last_launch_path, FileAccess.READ)
	if f == null:
		push_warning(LOG_PREFIX, " last_launch exists but unreadable")
		return
	var txt := f.get_as_text()
	f.close()
	var json := JSON.new()
	if json.parse(txt) != OK:
		push_warning(LOG_PREFIX, " last_launch JSON parse error — discarding")
		_delete_last_launch()
		return
	var data = json.data
	if typeof(data) != TYPE_DICTIONARY:
		push_warning(LOG_PREFIX, " last_launch not a dict — discarding")
		_delete_last_launch()
		return
	var rom_id := int(data.get("rom_id", 0))
	var device_id := String(data.get("device_id", ""))
	var save_paths_var = data.get("save_paths", [])
	if rom_id <= 0 or device_id == "":
		print(LOG_PREFIX, " last_launch missing rom_id/device_id — discarding")
		_delete_last_launch()
		return
	var save_paths: PackedStringArray = PackedStringArray()
	if typeof(save_paths_var) == TYPE_ARRAY:
		for p in save_paths_var:
			save_paths.append(String(p))
	# Pick the first existing non-empty save file. .srm (battery/SRAM) preferred.
	var upload_path := ""
	for p in save_paths:
		var ps: String = String(p)
		if ps == "":
			continue
		if FileAccess.file_exists(ps):
			var sz := FileAccess.get_size(ps)
			if sz > 0 and sz <= SAVE_UPLOAD_MAX_BYTES:
				upload_path = ps
				break
			elif sz > SAVE_UPLOAD_MAX_BYTES:
				push_warning(LOG_PREFIX, " save file too large (", sz, " > ",
					SAVE_UPLOAD_MAX_BYTES, "): ", ps)
	if upload_path == "":
		print(LOG_PREFIX, " no local save to upload after launch — discarding marker")
		_delete_last_launch()
		return
	_start_save_upload(device_id, rom_id, upload_path)


func _start_save_upload(device_id: String, rom_id: int, upload_path: String) -> void:
	# Save upload requires Godot 4.6+ — HTTPRequest.request() gained
	# PackedByteArray body support in 4.6. Device currently on 4.5, so
	# this path no-ops there until the device godot binary is upgraded.
	# Cloud save DOWNLOAD still works on 4.5 (response body is bytes).
	#
	# The 4.6+-only upload code lives in res://save_upload.gd, which we
	# load lazily here — that file's PackedByteArray body usage would
	# break parse-time on 4.5 if it were a static preload.
	var ver := Engine.get_version_info()
	if ver.major < 4 or (ver.major == 4 and ver.minor < 6):
		print(LOG_PREFIX, " save upload requires Godot 4.6+ (have ", ver.string,
			") — skipping; marker deleted. Cloud save download still works.")
		_delete_last_launch()
		return
	if _save_upload_request != null:
		_save_upload_request.queue_free()
		_save_upload_request = null
	var SaveUpload := load("res://save_upload.gd")
	_save_upload_request = SaveUpload.upload(
		_server_url, device_id, rom_id, upload_path, SAVE_UPLOAD_MAX_BYTES, self
	)
	if _save_upload_request == null:
		_delete_last_launch()
		return
	_save_upload_request.request_completed.connect(_on_save_uploaded)


func _on_save_uploaded(result: int, code: int, _headers: PackedStringArray, _body: PackedByteArray) -> void:
	if _save_upload_request != null:
		_save_upload_request.queue_free()
		_save_upload_request = null
	# Always delete the marker — a failed upload is not retried automatically.
	# Rationale: device may be offline (no network at this boot), and we don't
	# want a stale marker to retry forever on every subsequent boot against a
	# save that may have already been overwritten locally.
	if result != HTTPRequest.RESULT_SUCCESS or (code != 200 and code != 413):
		print(LOG_PREFIX, " save upload tolerated failure (result=", result,
			" code=", code, ") — marker deleted")
	else:
		print(LOG_PREFIX, " save upload ok (code=", code, ")")
	_delete_last_launch()


func _delete_last_launch() -> void:
	if FileAccess.file_exists(_last_launch_path):
		DirAccess.remove_absolute(_last_launch_path)


func _show_status(msg: String) -> void:
	print(LOG_PREFIX, " ", msg)
	download_label.visible = true
	download_label.text = msg
