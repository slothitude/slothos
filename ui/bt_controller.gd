extends Control
## SlothOS — BT Controller management screen.
##
## Start/Stop the bt_gamepad daemon, toggle auto-start, show adapter + pairing
## status. Gamepad-driven: ui_up/ui_down navigate, ui_accept activate, ui_cancel
## returns to main.tscn.
##
## Status fields are refreshed every POLL_INTERVAL seconds via systemctl +
## hciconfig. Off-device (desktop dev) the commands still run; expect empty/null
## output but no crashes.

const LOG_PREFIX := "slothos-bt:"

const POLL_INTERVAL := 1.0  # seconds between status refreshes
const SERVICE_NAME := "bt_gamepad"

@onready var bg: ColorRect = $BG
@onready var header: Label = $Layout/Header
@onready var subhead: Label = $Layout/Subhead
@onready var status_label: Label = $Layout/Status
@onready var menu: VBoxContainer = $Layout/Menu
@onready var btn_toggle: Button = $Layout/Menu/Toggle
@onready var btn_autostart: Button = $Layout/Menu/AutoStart
@onready var btn_back: Button = $Layout/Menu/Back
@onready var footer: Label = $Layout/Footer

var _buttons: Array[Button] = []
var _idx: int = 0
var _poll_accum: float = 0.0

# Cached status strings, refreshed by _refresh_status().
var _svc_active: bool = false
var _svc_enabled: bool = false
var _hci_up: bool = false
var _host_connected: bool = false
var _paired_hosts: String = ""


func _ready() -> void:
	print(LOG_PREFIX, " ready")
	_buttons = [btn_toggle, btn_autostart, btn_back]
	for i in _buttons.size():
		_buttons[i].pressed.connect(_on_button_pressed.bind(i))
	_focus(0)
	_refresh_status()
	_apply_status_to_ui()
	DisplayServer.window_set_mode(DisplayServer.WINDOW_MODE_FULLSCREEN)
	set_process(true)


func _input(event: InputEvent) -> void:
	if event.is_action_pressed("ui_down"):
		_mark_input_handled()
		_focus(_idx + 1, true)
	elif event.is_action_pressed("ui_up"):
		_mark_input_handled()
		_focus(_idx - 1, true)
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


func _focus(new_idx: int, wrap: bool) -> void:
	var n := _buttons.size()
	if wrap:
		new_idx = posmod(new_idx, n)
	else:
		new_idx = clamp(new_idx, 0, n - 1)
	_idx = new_idx
	for i in _buttons.size():
		_buttons[i].release_focus()
	_buttons[_idx].grab_focus()


func _activate() -> void:
	match _idx:
		0:  # Toggle
			_toggle_daemon()
		1:  # AutoStart
			_toggle_autostart()
		2:  # Back
			get_tree().change_scene_to_file("res://main.tscn")


func _toggle_daemon() -> void:
	var verb := "start" if not _svc_active else "stop"
	print(LOG_PREFIX, " systemctl ", verb, " ", SERVICE_NAME)
	var out := []
	var rc := OS.execute("systemctl", [verb, SERVICE_NAME], out, true)
	print(LOG_PREFIX, " rc=", rc, " out=", out)
	# Refresh immediately so UI feels responsive.
	_refresh_status()
	_apply_status_to_ui()


func _toggle_autostart() -> void:
	var verb := "enable" if not _svc_enabled else "disable"
	print(LOG_PREFIX, " systemctl ", verb, " ", SERVICE_NAME)
	var out := []
	var rc := OS.execute("systemctl", [verb, SERVICE_NAME], out, true)
	print(LOG_PREFIX, " rc=", rc, " out=", out)
	_refresh_status()
	_apply_status_to_ui()


func _process(delta: float) -> void:
	_poll_accum += delta
	if _poll_accum >= POLL_INTERVAL:
		_poll_accum = 0.0
		_refresh_status()
		_apply_status_to_ui()


func _refresh_status() -> void:
	# systemctl is-active bt_gamepad  → "active\n" or "inactive\n"
	_svc_active = _systemctl_is("is-active", true)
	_svc_enabled = _systemctl_is("is-enabled", true)
	_hci_up = _hci0_up()
	_paired_hosts = _paired_host_list()
	_host_connected = _any_bt_peer_connected()


func _systemctl_is(verb: String, positive_value: bool) -> bool:
	var out := []
	var rc := OS.execute("systemctl", [verb, SERVICE_NAME], out, true)
	# rc==0 and output starts with the positive string ("active" / "enabled").
	var txt := (out[0] if out.size() > 0 else "").strip_edges().to_lower()
	if positive_value:
		return rc == 0 and (txt == "active" or txt == "enabled")
	return rc != 0


func _hci0_up() -> bool:
	var out := []
	var rc := OS.execute("hciconfig", ["hci0"], out, true)
	if rc != 0 or out.size() == 0:
		return false
	return "UP" in out[0] and "RUNNING" in out[0]


func _paired_host_list() -> String:
	# bt-device --list works when bluez-tools is installed; fall back to dir listing.
	var out := []
	var rc := OS.execute("bt-device", ["--list"], out, true)
	if rc == 0 and out.size() > 0:
		# Output looks like:
		#   Added devices:
		#   AA:BB:CC:DD:EE:FF (Host Name)
		var lines := out[0].split("\n")
		var names := PackedStringArray()
		for i in range(1, lines.size()):  # skip header line
			var ln := lines[i].strip_edges()
			if ln != "":
				names.append(ln)
		return "\n".join(names)
	# Fallback: list MAC dirs in /var/lib/bluetooth/<local>/.
	var paired_dir := "/var/lib/bluetooth"
	var entries := DirAccess.get_files_at(paired_dir) if DirAccess.dir_exists_absolute(paired_dir) else PackedStringArray()
	# First level is the local adapter MAC; inside are paired device MACs.
	var out_names := PackedStringArray()
	for adapter in entries:
		var adapter_path := paired_dir + "/" + adapter
		if DirAccess.dir_exists_absolute(adapter_path):
			var devs := DirAccess.get_directories_at(adapter_path)
			for dev in devs:
				out_names.append(dev)
	return "\n".join(out_names)


func _any_bt_peer_connected() -> bool:
	# btmgmt info / hcitool con — hcitool is simplest if present.
	var out := []
	var rc := OS.execute("hcitool", ["con"], out, true)
	if rc != 0 or out.size() == 0:
		return false
	# Output: blank when no connections, or lines like
	#   <ACL 00:1A:7D:DA:71:13 handle 11 state 1 lm MASTER>
	return out[0].strip_edges() != ""


func _apply_status_to_ui() -> void:
	var lines := PackedStringArray()
	lines.append("Adapter: %s" % ("UP" if _hci_up else "DOWN"))
	lines.append("Service: %s" % ("active" if _svc_active else "inactive"))
	lines.append("Auto-start: %s" % ("ON" if _svc_enabled else "OFF"))
	lines.append("Host: %s" % ("CONNECTED" if _host_connected else "disconnected"))
	if _paired_hosts != "":
		lines.append("Paired:")
		lines.append(_paired_hosts)
	status_label.text = "\n".join(lines)
	btn_toggle.text = "Stop daemon" if _svc_active else "Start daemon"
	btn_autostart.text = "Auto-start: OFF" if _svc_enabled else "Auto-start: ON"
