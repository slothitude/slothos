extends Control
## Main UI for the SlothOS companion app.
##
## Owns the BluetoothManager (autoload), wires incoming SPP messages to
## the appropriate handler node (HttpRelay / GpsProvider / LappyRelay),
## and shows a live log of relay activity.
##
## The UI is intentionally plain: a status bar, address row, permission
## button (only visible if BT permission is missing), and a scrolling log.

const MAX_LOG_LINES := 200

@onready var status_icon: ColorRect = $VBox/TitleBar/StatusIcon
@onready var status_label: Label = $VBox/TitleBar/StatusLabel
@onready var addr_edit: LineEdit = $VBox/AddrRow/AddrEdit
@onready var pair_btn: Button = $VBox/AddrRow/PairBtn
@onready var connect_btn: Button = $VBox/AddrRow/ConnectBtn
@onready var disconnect_btn: Button = $VBox/AddrRow/DisconnectBtn
@onready var permission_btn: Button = $VBox/PermissionBtn
@onready var log_list: VBoxContainer = $VBox/ScrollLog/LogList

@onready var http_relay = $HttpRelay
@onready var gps_provider = $GpsProvider
@onready var lappy_relay = $LappyRelay

func _ready() -> void:
	var addr := BluetoothManager.load_bdaddr()
	if not addr.is_empty():
		addr_edit.text = addr
	BluetoothManager.connection_changed.connect(_on_conn_changed)
	BluetoothManager.data_received.connect(_on_data)
	http_relay.set_log_cb(_log)
	gps_provider.set_log_cb(_log)
	lappy_relay.set_log_cb(_log)
	_check_permissions()
	_log("[BOOT] companion ready; plugin=%s" %
		str(BluetoothManager.is_plugin_available()))

# ---- UI callbacks ----

func _on_ConnectBtn_pressed() -> void:
	var addr := addr_edit.text.strip_edges()
	if addr.is_empty():
		_log("[UI] enter a device BDADDR first")
		return
	_log("[UI] connect -> " + addr)
	BluetoothManager.connect_to(addr)

func _on_DisconnectBtn_pressed() -> void:
	BluetoothManager.disconnect()

func _on_PairBtn_pressed() -> void:
	## Open the system Bluetooth settings intent (handled by the plugin).
	if BluetoothManager.is_plugin_available():
		var p = Engine.get_singleton("SlothOSBluetooth")
		p.openBluetoothSettings()
	else:
		_log("[UI] mock mode — no system pairing")

func _on_PermissionBtn_pressed() -> void:
	if BluetoothManager.is_plugin_available():
		var p = Engine.get_singleton("SlothOSBluetooth")
		p.requestBluetoothPermission()

# ---- BluetoothManager signals ----

func _on_conn_changed(connected: bool, error: String) -> void:
	if connected:
		status_icon.color = Color(0.1, 0.8, 0.2, 1)
		status_label.text = "SlothOS: connected"
		connect_btn.disabled = true
		disconnect_btn.disabled = false
		if not error.is_empty():
			_log("[BT] connected with note: " + error)
	else:
		status_icon.color = Color(0.8, 0.1, 0.1, 1)
		status_label.text = "SlothOS: disconnected"
		connect_btn.disabled = false
		disconnect_btn.disabled = true
		if not error.is_empty() and error != "user disconnect":
			_log("[BT] disconnected: " + error)

func _on_data(line: String) -> void:
	## Dispatch one JSON line from the device.
	var msg = SPPProtocol.decode(line)
	if msg == null:
		_log("[RX] bad JSON: " + line.left(80))
		return
	var t: String = msg.get("type", "")
	_log("[RX] " + t + " id=" + str(msg.get("id", "")))
	match t:
		"http_get", "http_post":
			http_relay.handle(msg)
		"gps_request":
			gps_provider.handle(msg)
		"lappy_relay":
			lappy_relay.handle(msg)
		"ping":
			BluetoothManager.send_json({"type": "pong"})
		"register":
			BluetoothManager.send_json({"type": "registered",
										"channel": SPPProtocol.SPP_CHANNEL})
		_:
			_log("[RX] unknown type: " + t)

# ---- permissions ----

func _check_permissions() -> void:
	if not BluetoothManager.is_plugin_available():
		return
	# Android 12+: BLUETOOTH_CONNECT is a runtime permission. If the plugin
	# reports it as missing, surface the Grant button.
	var p = Engine.get_singleton("SlothOSBluetooth")
	if p.has_method("hasBluetoothPermission"):
		if not p.hasBluetoothPermission():
			permission_btn.visible = true

# ---- logging ----

func _log(s: String) -> void:
	var lbl := Label.new()
	lbl.text = Time.get_time_string_from_system() + "  " + s
	lbl.add_theme_font_size_override("font_size", 12)
	log_list.add_child(lbl)
	# Trim old entries.
	while log_list.get_child_count() > MAX_LOG_LINES:
		var first = log_list.get_child(0)
		log_list.remove_child(first)
		first.queue_free()
