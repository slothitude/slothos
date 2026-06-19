## HttpRelay — receives device-originated http_get / http_post requests,
## executes them over the phone's network (mobile data or Wi-Fi), and
## returns the response. Acts as the device's transparent HTTP proxy.
##
## The companion app does NOT execute arbitrary shell — only HTTP and
## GPS. Every request is logged to the UI.
extends Node

const MAX_POOL_SIZE := 4           # concurrent requests
const DEFAULT_TIMEOUT_S := 15.0
const MAX_BODY_BYTES := 64 * 1024  # match device MAX_MSG_BYTES

var _pool: Array[HTTPRequest] = []
var _queue: Array[Dictionary] = []
var _log_cb: Callable = Callable()  # set by Main

func _ready() -> void:
	for i in MAX_POOL_SIZE:
		var req := HTTPRequest.new()
		req.timeout = DEFAULT_TIMEOUT_S
		add_child(req)
		_pool.append(req)

func set_log_cb(cb: Callable) -> void:
	_log_cb = cb

func handle(msg: Dictionary) -> void:
	## Dispatch on msg.type — 'http_get' or 'http_post'.
	var t: String = msg.get("type", "")
	if t == "http_get":
		_enqueue(msg, HTTPClient.METHOD_GET)
	elif t == "http_post":
		_enqueue(msg, HTTPClient.METHOD_POST)
	else:
		_log("ignore " + t)

func _enqueue(msg: Dictionary, method: int) -> void:
	_queue.append({"msg": msg, "method": method})
	_log("queue " + msg.get("id", "?") + " " + msg.get("url", ""))
	_pump()

func _pump() -> void:
	while not _queue.is_empty():
		var free_req: HTTPRequest = null
		for r in _pool:
			if not r.get_meta("busy", false):
				free_req = r
				break
		if free_req == null:
			return
		var item: Dictionary = _queue.pop_front()
		_run(free_req, item.msg, item.method)

func _run(req: HTTPRequest, msg: Dictionary, method: int) -> void:
	var url: String = msg.get("url", "")
	if url.is_empty():
		_reply(msg, 0, "", "missing url")
		return
	var headers: PackedStringArray = []
	var body := PackedByteArray()
	if method == HTTPClient.METHOD_POST:
		var raw: String = msg.get("body", "")
		var ct: String = msg.get("content_type", "application/json")
		headers.append("Content-Type: " + ct)
		body = raw.to_utf8_buffer()
	req.set_meta("busy", true)
	var on_done := func(result: int, code: int, _h: PackedStringArray, data: PackedByteArray) -> void:
		req.set_meta("busy", false)
		if result != HTTPRequest.RESULT_SUCCESS:
			_reply(msg, 0, "", "http_result=%d" % result)
		else:
			var body_str := data.get_string_from_utf8()
			if body_str.length() > MAX_BODY_BYTES:
				body_str = body_str.substr(0, MAX_BODY_BYTES)
			_reply(msg, code, body_str, "")
		_pump()
	req.request_completed.connect(on_done, Object.CONNECT_ONE_SHOT)
	var err := req.request(url, headers, method, body)
	if err != OK:
		req.set_meta("busy", false)
		_reply(msg, 0, "", "request err=%d" % err)
		_pump()

func _reply(msg: Dictionary, status: int, body: String, err: String) -> void:
	var out := {"id": msg.get("id", ""), "type": "http_response"}
	if err.is_empty():
		out["status"] = status
		out["body"] = body
	else:
		out["status"] = 0
		out["body"] = ""
		out["error"] = err
	_log(String.format({"id": str(msg.get("id", "")), "status": str(status),
						"err": err},
					   "{id} -> {status} ({err})"))
	BluetoothManager.send_json(out)

func _log(s: String) -> void:
	if _log_cb.is_valid():
		_log_cb.call("[HTTP] " + s)
	else:
		print("[HttpRelay] ", s)
