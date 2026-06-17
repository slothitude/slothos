## Shared ROM cell builder/painter used by library.gd and search.gd.
##
## Extracted from library.gd Phase 3.3 so the browse and search scenes render
## cells identically. The HTTPRequest boxart lifecycle stays in each scene
## (HTTPRequest is a Node and must live in the tree); this class only builds
## the cell panel and exposes helpers to mutate its children.
##
## Cell layout (indices in vbox.get_child()):
##   0 — TextureRect (boxart)
##   1 — Label       (title)
##   2 — Label       (size)
##   3 — Label       (description, optional — only visible when populated)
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
	vbox.add_theme_constant_override("separation", 4)
	cell.add_child(vbox)

	var tex := TextureRect.new()
	tex.custom_minimum_size = Vector2(140, 200)
	tex.expand_mode = TextureRect.EXPAND_FIT_WIDTH_PROPORTIONAL
	tex.stretch_mode = TextureRect.STRETCH_KEEP_ASPECT_CENTERED
	vbox.add_child(tex)

	var title := Label.new()
	title.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	title.vertical_alignment = VERTICAL_ALIGNMENT_TOP
	title.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	title.custom_minimum_size = Vector2(0, 32)
	title.add_theme_font_size_override("font_size", 12)
	title.add_theme_color_override("font_color", Color(0.92, 0.95, 1, 1))
	vbox.add_child(title)

	var size_lbl := Label.new()
	size_lbl.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	size_lbl.add_theme_font_size_override("font_size", 11)
	size_lbl.add_theme_color_override("font_color", Color(0.7, 0.85, 1, 0.6))
	vbox.add_child(size_lbl)

	var desc_lbl := Label.new()
	desc_lbl.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	desc_lbl.vertical_alignment = VERTICAL_ALIGNMENT_TOP
	desc_lbl.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	desc_lbl.custom_minimum_size = Vector2(0, 28)
	desc_lbl.add_theme_font_size_override("font_size", 10)
	desc_lbl.add_theme_color_override("font_color", Color(0.75, 0.8, 0.9, 0.7))
	desc_lbl.visible = false
	vbox.add_child(desc_lbl)

	cell.set_meta(META_INDEX, cell_index)
	parent.add_child(cell)
	return cell


static func populate_cell(
	cell: PanelContainer, row: Dictionary, show_description: bool
) -> void:
	cell.set_meta(META_ROW, row)
	var vbox: VBoxContainer = cell.get_child(0)
	var _tex: TextureRect = vbox.get_child(0)
	var title: Label = vbox.get_child(1)
	var size_lbl: Label = vbox.get_child(2)
	var desc_lbl: Label = vbox.get_child(3)

	title.text = String(row.get("title", ""))
	size_lbl.text = format_size(int(row.get("file_size", 0)))

	var desc := String(row.get("description", ""))
	if show_description and desc != "":
		desc_lbl.text = desc
		desc_lbl.visible = true
	else:
		desc_lbl.text = ""
		desc_lbl.visible = false
	cell.visible = true


static func clear_cell(cell: PanelContainer) -> void:
	cell.remove_meta(META_ROW)
	var vbox: VBoxContainer = cell.get_child(0)
	var tex: TextureRect = vbox.get_child(0)
	var title: Label = vbox.get_child(1)
	var size_lbl: Label = vbox.get_child(2)
	var desc_lbl: Label = vbox.get_child(3)
	tex.texture = null
	title.text = ""
	size_lbl.text = ""
	desc_lbl.text = ""
	desc_lbl.visible = false
	cell.visible = false


static func get_texture_rect(cell: PanelContainer) -> TextureRect:
	return cell.get_child(0).get_child(0) as TextureRect


static func set_boxart(cell: PanelContainer, tex: Texture2D) -> void:
	get_texture_rect(cell).texture = tex


static func apply_responsive(cell: PanelContainer, tex_size: Vector2, font_title: int, font_size: int, font_desc: int) -> void:
	var vbox: VBoxContainer = cell.get_child(0)
	var tex: TextureRect = vbox.get_child(0)
	tex.custom_minimum_size = tex_size
	vbox.get_child(1).add_theme_font_size_override("font_size", font_title)
	vbox.get_child(2).add_theme_font_size_override("font_size", font_size)
	vbox.get_child(3).add_theme_font_size_override("font_size", font_desc)
