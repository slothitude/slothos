## LappyRelay — handles lappy_relay requests from the device, forwarding
## them to Lappy's services over mobile data. Separate from HttpRelay
## because inference calls (Ollama at :11434) have different timeout /
## retry semantics than a quick HTTP fetch.
extends Node

const DEFAULT_HOST := "192.168.0.33"
const OLLAMA_PORT := 11434
const ROM_PORT := 8444
const DEFAULT_TIMEOUT_S := 60.0   # Ollama generation can be slow
const MAX_BODY_BYTES := 64 * 1024

var _http := HTTPRequest.new()
var _log_cb: Callable = Callable()

func _ready() -> void:
	_http.timeout = DEFAULT_TIMEOUT_S
	add_child(_http)

func set_log_cb(cb: Callable) -> void:
	_log_cb = cb

func handle(msg: Dictionary) -> void:
	var path: String = msg.get("path", "")
	var payload: Dictionary = msg.get("payload", {})
	var host: String = msg.get("host", DEFAULT_HOST)
	var port: int = int(msg.get("port", OLLAMA_PORT))
	var method: int = HTTPClient.METHOD_GET
	var body := PackedByteArray()
	if not payload.is_empty():
		method = HTTPClient.METHOD_POST
		body = JSON.stringify(payload).to_utf8_buffer()
	var url := "http://%s:%d%s" % [host, port, path]
	_log(String.format({"id": str(msg.get("id", "")), "url": url},
					   "{id} -> {url}"))
	_http.request(url,
		["Content-Type: application/json"] if method == HTTPClient.METHOD_POST else [],
		method, body)
	var result := await _http.request_completed
	var res_result: int = result[0]
	var code: int = result[1]
	var data: PackedByteArray = result[3]
	var out := {"id": msg.get("id", ""), "type": "lappy_response"}
	if res_result != HTTPRequest.RESULT_SUCCESS:
		out["status"] = 0
		out["error"] = "http_result=%d" % res_result
	else:
		out["status"] = code
		var body_str := data.get_string_from_utf8()
		if body_str.length() > MAX_BODY_BYTES:
			body_str = body_str.substr(0, MAX_BODY_BYTES)
		out["body"] = body_str
	_log(String.format({"id": str(msg.get("id", "")), "code": str(code)},
					   "{id} <- {code}"))
	BluetoothManager.send_json(out)

func _log(s: String) -> void:
	if _log_cb.is_valid():
		_log_cb.call("[LAPPY] " + s)
	else:
		print("[LappyRelay] ", s)
