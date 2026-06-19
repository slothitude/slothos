## BluetoothManager — autoload singleton wrapping the Android Java plugin.
##
## Exposes a GDScript-friendly API over SlothOSBluetoothPlugin.java:
##   - connect_to(bdaddr) — opens RFCOMM channel 3 to the device.
##   - send_json(dict)    — writes one JSON line to the socket.
##   - disconnect()       — tears down the socket.
##
## Emits:
##   connection_changed(connected: bool, error: String)
##   data_received(line: String)   # one JSON line per emission
extends Node
class_name SlothOSBluetoothManager

signal connection_changed(connected: bool, error: String)
signal data_received(line: String)

const PLUGIN_NAME := "SlothOSBluetooth"
const PREF_BDADDR := "slothos/device_bdaddr"

var _plugin = null
var _connected := false
var _last_error := ""

func _ready() -> void:
	if Engine.has_singleton(PLUGIN_NAME):
		_plugin = Engine.get_singleton(PLUGIN_NAME)
		_plugin.connection_changed.connect(_on_connection_changed)
		_plugin.data_received.connect(_on_data_received)
		print("[BluetoothManager] plugin loaded")
	else:
		# Running on desktop (editor preview) — there is no plugin. Mock mode.
		print("[BluetoothManager] plugin not available — running in mock mode")

func is_plugin_available() -> bool:
	return _plugin != null

func is_connected() -> bool:
	return _connected

func saved_bdaddr() -> String:
	return ProjectSettings.get_setting(PREF_BDADDR, "") if false else ""

func load_bdaddr() -> String:
	var cfg := ConfigFile.new()
	var err := cfg.load("user://slothos.cfg")
	if err == OK and cfg.has_section_key("device", "bdaddr"):
		return cfg.get_value("device", "bdaddr")
	return ""

func save_bdaddr(bdaddr: String) -> void:
	var cfg := ConfigFile.new()
	cfg.set_value("device", "bdaddr", bdaddr)
	cfg.save("user://slothos.cfg")

func bonded_devices() -> Array:
	## Returns Array of {name, address} for already-paired devices.
	if _plugin == null:
		return []
	var raw = _plugin.getBondedDevices()
	var out: Array = []
	for d in raw:
		out.append({"name": d.get("name", ""), "address": d.get("address", "")})
	return out

func connect_to(bdaddr: String) -> void:
	## Async — emits connection_changed when the socket is open or fails.
	if bdaddr.is_empty():
		connection_changed.emit(false, "no bdaddr")
		return
	if _plugin == null:
		# Mock mode: pretend we connected, useful for editor testing.
		print("[BluetoothManager] mock connect to ", bdaddr)
		_connected = true
		connection_changed.emit(true, "")
		return
	save_bdaddr(bdaddr)
	print("[BluetoothManager] connecting to ", bdaddr)
	_plugin.connectTo(bdaddr)

func send_json(dict: Dictionary) -> bool:
	## Returns true on success.
	if _plugin == null or not _connected:
		return false
	_plugin.sendString(SPPProtocol.encode(dict))
	return true

func disconnect() -> void:
	if _plugin != null:
		_plugin.disconnect()
	_connected = false
	connection_changed.emit(false, "user disconnect")

# ---- plugin callbacks ----

func _on_connection_changed(connected: bool, error: String) -> void:
	_connected = connected
	_last_error = error
	print("[BluetoothManager] connection_changed connected=", connected, " error='", error, "'")
	connection_changed.emit(connected, error)

func _on_data_received(line: String) -> void:
	data_received.emit(line)
