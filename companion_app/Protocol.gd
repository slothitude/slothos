## Wire protocol codec for the SlothOS SPP channel.
##
## Mirrors bt_gamepad/bt_spp.py on the device. Single source of truth for
## the JSON-line format. Every message is one UTF-8 JSON object followed
## by a newline; receivers split on '\n' and feed each line through
## decode().
extends Node
class_name SPPProtocol

const SPP_UUID := "00001101-0000-1000-8000-00805f9b34fb"
const SPP_CHANNEL := 3

# Maximum message size — must match MAX_MSG_BYTES on the device.
const MAX_MSG_BYTES := 64 * 1024

## Encode a dict as a single JSON line (with trailing newline) for sending.
static func encode(obj: Dictionary) -> String:
	return JSON.stringify(obj, "", false) + "\n"

## Decode one JSON line to a Dictionary, or return null on failure.
static func decode(line: String) -> Variant:
	var stripped := line.strip_edges()
	if stripped.is_empty():
		return null
	var parsed = JSON.parse_string(stripped)
	if typeof(parsed) != TYPE_DICTIONARY:
		return null
	return parsed

## Stamp a new request id. Used by HttpRelay / GpsProvider when emitting
## device->phone requests.
static func new_id() -> String:
	return "r" + String.num_uint64(Time.get_ticks_msec()) + "-" + str(randi() % 0xffff)
