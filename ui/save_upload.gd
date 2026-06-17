extends RefCounted
## Save upload helper — split into its own script because the PackedByteArray
## body support in HTTPRequest.request() is Godot 4.6+. This file therefore
## only parses cleanly on 4.6+; library.gd loads it lazily inside a runtime
## version check so 4.5 deployments (the RG35XX H today) skip the upload path
## entirely without taking a parse-error on the rest of library.gd.
##
## When the device's Godot binary is upgraded to 4.6+, save upload activates
## automatically — no code changes needed here.

const LOG_PREFIX := "slothos-save-upload:"


static func upload(
	server_url: String,
	device_id: String,
	rom_id: int,
	upload_path: String,
	max_bytes: int,
	parent: Node
) -> HTTPRequest:
	var f := FileAccess.open(upload_path, FileAccess.READ)
	if f == null:
		push_warning(LOG_PREFIX, " could not reopen save for upload: ", upload_path)
		return null
	var body := f.get_buffer(max_bytes + 1)
	f.close()
	if body.size() > max_bytes:
		push_warning(LOG_PREFIX, " save grew past cap during upload (", body.size(), ") — skipping")
		return null

	var req := HTTPRequest.new()
	req.use_threads = true
	parent.add_child(req)

	# Multipart/form-data body — Godot 4.6+ lets us hand PackedByteArray
	# directly to HTTPRequest.request(). 4.5 only accepts String, which can't
	# carry arbitrary bytes — hence this whole script being 4.6-only.
	var boundary := "----slothos-boundary-%d" % Time.get_ticks_msec()
	var body_buf := PackedByteArray()
	body_buf.append_array(("--%s\r\n" % boundary).to_utf8_buffer())
	body_buf.append_array(
		"Content-Disposition: form-data; name=\"file\"; filename=\"save\"\r\n".to_utf8_buffer()
	)
	body_buf.append_array("Content-Type: application/octet-stream\r\n\r\n".to_utf8_buffer())
	body_buf.append_array(body)
	body_buf.append_array(("\r\n--%s--\r\n" % boundary).to_utf8_buffer())

	var headers := PackedStringArray([
		"Content-Type: multipart/form-data; boundary=%s" % boundary,
		"Content-Length: %d" % body_buf.size(),
	])
	var url := "%s/api/saves/%s/%d" % [server_url, device_id.uri_encode(), rom_id]
	print(LOG_PREFIX, " PUT save upload ", url, " (", body.size(), " bytes from ", upload_path, ")")
	var err := req.request(url, headers, HTTPClient.METHOD_PUT, body_buf)
	if err != OK:
		push_warning(LOG_PREFIX, " save upload request err ", err)
		req.queue_free()
		return null
	return req
