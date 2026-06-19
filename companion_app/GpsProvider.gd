## GpsProvider — answers device-originated gps_request messages by polling
## the Android LocationManager via the SlothOSGpsPlugin.
extends Node

const PLUGIN_NAME := "SlothOSGps"

var _plugin = null
var _log_cb: Callable = Callable()

func _ready() -> void:
	if Engine.has_singleton(PLUGIN_NAME):
		_plugin = Engine.get_singleton(PLUGIN_NAME)
		_plugin.location_updated.connect(_on_location)
		_plugin.permission_denied.connect(_on_perm_denied)
		print("[GpsProvider] plugin loaded")
	else:
		print("[GpsProvider] plugin not available — GPS disabled")

func set_log_cb(cb: Callable) -> void:
	_log_cb = cb

func handle(msg: Dictionary) -> void:
	if _plugin == null:
		_reply(msg, 0.0, 0.0, 0.0, "no_gps_plugin")
		return
	# Ask the plugin for the latest fix. The plugin emits location_updated
	# when it has one (or permission_denied if it cannot get one).
	_plugin.requestSingleFix(msg.get("id", ""))

func _on_location(req_id: String, lat: float, lng: float, acc: float) -> void:
	var out := {"id": req_id, "type": "gps_response",
				"lat": lat, "lng": lng, "accuracy_m": acc}
	_log(String.format({"id": req_id, "lat": str(lat), "lng": str(lng)},
					   "{id} fix {lat},{lng}"))
	BluetoothManager.send_json(out)

func _on_perm_denied(req_id: String) -> void:
	_reply({"id": req_id}, 0.0, 0.0, 0.0, "permission_denied")

func _reply(msg: Dictionary, lat: float, lng: float, acc: float, err: String) -> void:
	var out := {"id": msg.get("id", ""), "type": "gps_response"}
	if err.is_empty():
		out["lat"] = lat
		out["lng"] = lng
		out["accuracy_m"] = acc
	else:
		out["error"] = err
	BluetoothManager.send_json(out)

func _log(s: String) -> void:
	if _log_cb.is_valid():
		_log_cb.call("[GPS] " + s)
	else:
		print("[GpsProvider] ", s)
