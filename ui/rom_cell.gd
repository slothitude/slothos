## Shared ROM cell builder/painter used by library.gd and search.gd.
##
## Extracted from library.gd Phase 3.3 so the browse and search scenes render
## cells identically. The HTTPRequest boxart lifecycle stays in each scene
## (HTTPRequest is a Node and must live in the tree); this class only builds
## the cell panel and exposes helpers to mutate its children.
##
## Cell layout (indices in vbox.get_child()):
##   0 — TextureRect (box art)
##   1 — Label (title)
##   2 — Label (size)
class_name RomCell
extends RefCounted

const META_ROW := "rom_row"          # per-cell metadata: source Dictionary
const META_INDEX := "rom_cell_index"  # per-cell metadata: position in caller's slice


static func format_size(bytes: int) -> String:
	if bytes < 1024:
		return "%d B" % bytes
	if bytes < 1024 * 1024:
		return "%.1f KB" % (bytes / 1024.0)
	if bytes < 1024 * 1024 * 1024:
		return "%.1f MB" % (bytes / 1024.0 / 1024.0)
	return "%.2f GB" % (bytes / 1024.0 / 1024.0 / 1024.0)


static func build_cell(parent: GridContainer, cell_index: int) -> PanelContainer:
	var cell := PanelContainer.new()
	cell.custom_minimum_size = Vector2(180, 0)

	var focus_sb := StyleBoxFlat.new()
	focus_sb.bg_color = Color(0.10, 0.25, 0.40, 0.85)
	focus_sb.border_color = Color(1, 0.85, 0.35, 1)
	focus_sb.border_width_left = 3
	focus_sb.border_width_top = 3
	focus_sb.border_width_right = 3
	focus_sb.border_width_bottom = 3
	focus_sb.corner_radius_top_left = 6
	focus_sb.corner_radius_top_right = 6
	focus_sb.corner_radius_bottom_left = 6
	focus_sb.corner_radius_bottom_right = 6
	cell.add_theme_stylebox_override("panel", focus_sb)

	var vbox := VBoxContainer.new()
	vbox.alignment = BoxContainer.ALIGNMENT_CENTER
	vbox.add_theme_constant_override("separation", 2)
	cell.add_child(vbox)

	# Plain TextureRect sized to fit the cell budget. ARC was overcomplicating
	# things and forcing cells past the grid's vertical budget. Box art on the
	# server is 256×256 square — KEEP_ASPECT_CENTERED letter/pillarboxes it
	# inside the rect without distortion or cropping. Rect is 130×80 so the
	# cell fits 2-per-page in the ~288px grid budget.
	var tex := TextureRect.new()
	tex.custom_minimum_size = Vector2(130, 80)
	tex.expand_mode = TextureRect.EXPAND_IGNORE_SIZE
	# STRETCH_SCALE: just fill the rect. KEEP_ASPECT_CENTERED was producing
	# 'colored rectangle, no image' on device — either the letterboxed area
	# was invisible or the centered image rect was mis-computed on 4.5.
	# Scale is the simplest mode that definitely renders the texture.
	tex.stretch_mode = TextureRect.STRETCH_SCALE
	tex.size_flags_horizontal = Control.SIZE_SHRINK_CENTER
	tex.size_flags_vertical = Control.SIZE_SHRINK_CENTER
	vbox.add_child(tex)

	var title := Label.new()
	title.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	title.vertical_alignment = VERTICAL_ALIGNMENT_TOP
	title.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	title.custom_minimum_size = Vector2(0, 18)
	title.add_theme_font_size_override("font_size", 11)
	title.add_theme_color_override("font_color", Color(0.92, 0.95, 1, 1))
	vbox.add_child(title)

	var size_lbl := Label.new()
	size_lbl.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	size_lbl.custom_minimum_size = Vector2(0, 10)
	size_lbl.add_theme_font_size_override("font_size", 9)
	size_lbl.add_theme_color_override("font_color", Color(0.7, 0.85, 1, 0.6))
	vbox.add_child(size_lbl)

	cell.set_meta(META_INDEX, cell_index)
	parent.add_child(cell)
	return cell


static func populate_cell(
	cell: PanelContainer, row: Dictionary, _show_description: bool
) -> void:
	cell.set_meta(META_ROW, row)
	var vbox: VBoxContainer = cell.get_child(0)
	var title: Label = vbox.get_child(1)
	var size_lbl: Label = vbox.get_child(2)
	title.text = String(row.get("title", ""))
	size_lbl.text = format_size(int(row.get("file_size", 0)))
	cell.visible = true


static func clear_cell(cell: PanelContainer) -> void:
	cell.remove_meta(META_ROW)
	var vbox: VBoxContainer = cell.get_child(0)
	var tex: TextureRect = vbox.get_child(0)
	var title: Label = vbox.get_child(1)
	var size_lbl: Label = vbox.get_child(2)
	tex.texture = null
	title.text = ""
	size_lbl.text = ""
	cell.visible = false


static func get_texture_rect(cell: PanelContainer) -> TextureRect:
	var vbox: VBoxContainer = cell.get_child(0)
	return vbox.get_child(0) as TextureRect


static func set_boxart(cell: PanelContainer, tex: Texture2D) -> void:
	var tr := get_texture_rect(cell)
	# DIAGNOSTIC: confirm set_boxart is reached + capture post-set rect size.
	print("slothos-romcell: set_boxart cell_meta_idx=", cell.get_meta(META_INDEX, -1),
		" tex=", tex, " pre_rect_size=", tr.size, " pre_rect_visible=", tr.visible,
		" pre_rect_modulate=", tr.modulate, " expand_mode=", tr.expand_mode,
		" stretch_mode=", tr.stretch_mode)
	tr.texture = tex
	# Force a re-measure so the rect picks up the texture on Godot 4.5.
	tr.update_minimum_size()
