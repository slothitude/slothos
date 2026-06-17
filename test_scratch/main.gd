extends Control

func _ready() -> void:
	prints("SlothOS probe ready", Time.get_ticks_msec())
	DisplayServer.window_set_size(Vector2i(640, 480))

func _input(event: InputEvent) -> void:
	if event is InputEventKey or event is InputEventJoypadButton or event is InputEventJoypadMotion:
		if event.pressed or (event is InputEventJoypadMotion and abs(event.axis_value) > 0.3):
			prints("INPUT:", event.as_text(), "get_joy_name:", Input.get_joy_name(0))
			$Title.text = "GOT: " + event.as_text()

func _process(_delta: float) -> void:
	$Title.modulate.r = 0.5 + 0.5 * sin(Time.get_ticks_msec() * 0.002)
