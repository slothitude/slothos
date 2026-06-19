extends Control
## SlothOS v0.1 front-end launcher.
##
## Minimal Godot UI that replaces the Anbernic stock launcher (loadapp.sh).
## Renders over X11/fbdev with llvmpipe software GL.
##
## Actions (input map in project.godot):
##   ui_up/ui_down/ui_left/ui_right — D-pad (hat)
##   ui_accept — face button — activate focused button
##   ui_cancel — face button — quit SlothOS (falls back to stock UI)

const LOG_PREFIX := "slothos:"

@onready var menu: VBoxContainer = $Menu
@onready var buttons: Array[Button] = [
	$Menu/Browse as Button,
	$Menu/BTController as Button,
	$Menu/PCGames as Button,
	$Menu/Resume as Button,
	$Menu/Reboot as Button,
	$Menu/PowerOff as Button,
	$Menu/Assistant as Button,
]
var _idx: int = 0
var _log_all_inputs: bool = true   # flip false after we've learned the layout


func _ready() -> void:
	print(LOG_PREFIX, " ready device=", OS.get_model_name(), " ui_scale=", DisplayServer.window_get_size())
	var pads := Input.get_connected_joypads()
	for p in pads:
		print(LOG_PREFIX, " joy ", p, " = ", Input.get_joy_name(p), " guid=", Input.get_joy_guid(p))
	# Godot 4.5 has no public API to dump the SDL mapping; just count pads.
	if pads.size() > 0:
		print(LOG_PREFIX, " ", pads.size(), " joypad(s) connected")
	# Mouse support: click a button to focus + activate it.
	for i in buttons.size():
		buttons[i].pressed.connect(_on_button_pressed.bind(i))
	_focus(0, false)
	DisplayServer.window_set_mode(DisplayServer.WINDOW_MODE_FULLSCREEN)


func _on_button_pressed(idx: int) -> void:
	_idx = idx
	_activate()


func _focus(new_idx: int, wrap: bool) -> void:
	var n := buttons.size()
	if wrap:
		new_idx = posmod(new_idx, n)
	else:
		new_idx = clamp(new_idx, 0, n - 1)
	_idx = new_idx
	for i in buttons.size():
		buttons[i].release_focus()
	buttons[_idx].grab_focus()


func _input(event: InputEvent) -> void:
	# Debug: print every input so we can map the gamepad.
	if _log_all_inputs and (event is InputEventJoypadButton or event is InputEventJoypadMotion or event is InputEventKey):
		var pressed_str := ""
		if "pressed" in event: pressed_str = " pressed=%s" % event.pressed
		var idx_str := ""
		if event is InputEventJoypadButton: idx_str = " btn=%d" % event.button_index
		if event is InputEventJoypadMotion: idx_str = " axis=%d val=%.2f" % [event.axis, event.axis_value]
		if event is InputEventKey: idx_str = " key=%d (%s)" % [event.keycode, event.as_text()]
		print(LOG_PREFIX, " IN ", event.get_class(), idx_str, pressed_str, " as_text=", event.as_text())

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
		print(LOG_PREFIX, " cancel -> quitting to stock UI")
		get_tree().quit(0)


# Null-safe wrapper — get_viewport() can return null if input arrives during
# a scene transition (change_scene_to_file or quit), in which case the node
# has already been detached from the tree.
func _mark_input_handled() -> void:
	var vp := get_viewport()
	if vp != null:
		vp.set_input_as_handled()


func _activate() -> void:
	print(LOG_PREFIX, " activate idx=", _idx, " text=", buttons[_idx].text)
	match _idx:
		0:
			get_tree().change_scene_to_file("res://library.tscn")
		1:
			get_tree().change_scene_to_file("res://bt_controller.tscn")
		2:
			# PC Games — always route through the wizard; it auto-forwards
			# to moonlight_games.tscn when healthy, walks setup when not.
			get_tree().change_scene_to_file("res://moonlight_wizard.tscn")
		3:
			_resume_stock()
		4:
			_systemctl("reboot")
		5:
			_systemctl("poweroff")
		6:
			get_tree().change_scene_to_file("res://assistant.tscn")


func _resume_stock() -> void:
	print(LOG_PREFIX, " resume stock UI")
	get_tree().quit(42)


func _systemctl(verb: String) -> void:
	print(LOG_PREFIX, " systemctl ", verb)
	var out := []
	var rc := OS.execute("systemctl", [verb], out, true)
	print(LOG_PREFIX, " systemctl ", verb, " rc=", rc, " out=", out)
	get_tree().quit(0)
