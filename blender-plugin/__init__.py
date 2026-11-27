from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import time
import traceback

import bpy
import imbuf
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, StringProperty
from bpy.types import AddonPreferences, Operator, Panel
from mathutils import Vector

from .storage import DEFAULT_PATTERN, Source, save_pair


@dataclass(frozen=True)
class View:
    area: int
    region: int
    scene: int


@dataclass
class Snapshot:
    view: View
    source: Source
    pixels: memoryview
    resume: bool
    queued: bool = True
    note: str = ""
    name: str = ""
    error: str = ""

    def write_png(self, file):
        height, width, _channels = self.pixels.shape
        image = imbuf.new((width, height), planes=24)
        try:
            with image.with_buffer(write=True) as buffer:
                buffer.cast("B")[:] = self.pixels.cast("B")
            imbuf.write_to_buffer(image, file)
        finally:
            image.free()


_shots = {}
_resume = {}
_seen = {}
_last_file = {}
_keymaps = []
_generation = 0


def settings():
    return bpy.context.preferences.addons[__package__].preferences


def source_for(window):
    scene = window.scene
    return Source(bpy.data.filepath, scene.name, len(bpy.data.scenes) > 1,
                  scene.frame_current, datetime.now().astimezone())


def output_root():
    path = settings().directory.strip()
    if not path:
        return None
    if path.startswith("//") and not bpy.data.filepath:
        return Path.home() / "Pictures" / path[2:]
    return Path(bpy.path.abspath(path)).expanduser()


def view_id(window, area, region):
    return View(area.as_pointer(), region.as_pointer(), window.scene.session_uid)


def viewport(window, target=None, mouse=None, area_hint=None):
    if target and target.scene != window.scene.session_uid:
        return None
    choices = []
    for area in window.screen.areas:
        if area.type != "VIEW_3D" or (target and area.as_pointer() != target.area):
            continue
        for region in area.regions:
            if region.type != "WINDOW" or min(region.width, region.height) < 8:
                continue
            if target and region.as_pointer() != target.region:
                continue
            under_mouse = bool(mouse and region.x <= mouse[0] < region.x + region.width
                               and region.y <= mouse[1] < region.y + region.height)
            score = (under_mouse, area == area_hint, region.width * region.height)
            choices.append((score, area, region))
    if choices:
        return max(choices, key=lambda choice: choice[0])[1:]
    return None


def visible_bounds(area, region):
    left, bottom = region.x, region.y
    right, top = left + region.width, bottom + region.height
    for panel in area.regions:
        if panel.type not in {"HEADER", "TOOL_HEADER", "ASSET_SHELF", "ASSET_SHELF_HEADER", "TOOLS", "UI"}:
            continue
        if min(panel.width, panel.height) <= 1:
            continue
        x_end, y_end = panel.x + panel.width, panel.y + panel.height
        if panel.x >= right or x_end <= left or panel.y >= top or y_end <= bottom:
            continue
        if panel.alignment == "LEFT":
            left = max(left, x_end)
        elif panel.alignment == "RIGHT":
            right = min(right, panel.x)
        elif panel.alignment == "TOP":
            top = min(top, panel.y)
        elif panel.alignment == "BOTTOM":
            bottom = max(bottom, y_end)
    if right <= left or top <= bottom:
        raise ValueError("请展开 3D 视图后再截图")
    return ((left, bottom), (right, top))


def snapshot(window, area, region, resume):
    pixels = window.screenshot(region=visible_bounds(area, region))
    return Snapshot(view_id(window, area, region), source_for(window), pixels, resume)


def running(window, identifier):
    return any(identifier in (op.bl_idname, op.bl_rna.identifier) for op in window.modal_operators)


def prepare_walk(context):
    space = context.space_data
    view = context.region_data
    camera = space.camera or context.scene.camera
    if view.view_perspective == "CAMERA" and camera:
        matrix = camera.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
        rotation = matrix.to_quaternion().normalized()
        distance = max(view.view_distance, 0.1)
        view.view_perspective = "PERSP"
        view.view_rotation = rotation
        view.view_distance = distance
        view.view_location = matrix.translation + rotation @ Vector((0.0, 0.0, -distance))
    elif view.view_perspective != "PERSP":
        view.view_perspective = "PERSP"
    context.preferences.inputs.navigation_mode = "WALK"
    if context.scene.render.engine != "BLENDER_EEVEE":
        context.scene.render.engine = "BLENDER_EEVEE"
    space.shading.type = "RENDERED"
    view.update()
    context.area.tag_redraw()


def start_walk(window, area, region):
    with bpy.context.temp_override(window=window, area=area, region=region):
        prepare_walk(bpy.context)
        if running(window, "VIEW3D_OT_walk"):
            return True
        if not bpy.ops.view3d.walk.poll():
            return False
        result = bpy.ops.view3d.walk("INVOKE_DEFAULT")
        if "RUNNING_MODAL" in result:
            if not running(window, "SCENE_REVIEW_OT_watch"):
                bpy.ops.scene_review.watch("INVOKE_DEFAULT")
            return True
        return False


class SCENE_REVIEW_Preferences(AddonPreferences):
    bl_idname = __package__

    auto_walk: BoolProperty(name="打开文件或切换场景时自动开始巡检", default=True)
    directory: StringProperty(name="截图根目录", subtype="DIR_PATH",
                              description="留空时保存在工程旁的“巡检截图”文件夹")
    pattern: StringProperty(name="命名规则", default=DEFAULT_PATTERN,
                            description="{scene} 场景，{file} 工程，{note} 备注，{time} 时间")

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "auto_walk")
        layout.prop(self, "directory")
        layout.prop(self, "pattern")
        layout.label(text="{scene} 场景　{file} 工程　{note} 备注　{time} 时间")


class SCENE_REVIEW_OT_walk(Operator):
    bl_idname = "scene_review.walk"
    bl_label = "开始巡检行走"
    bl_description = "使用 Eevee 和渲染预览，从当前视角开始行走"

    def execute(self, context):
        found = viewport(context.window, area_hint=context.area)
        if found and start_walk(context.window, *found):
            return {"FINISHED"}
        self.report({"WARNING"}, "请在可自由旋转的 3D 视图内开始巡检")
        return {"CANCELLED"}


class SCENE_REVIEW_OT_watch(Operator):
    bl_idname = "scene_review.watch"
    bl_label = "巡检行走快捷键"
    bl_options = {"INTERNAL", "MODAL_PRIORITY"}

    def invoke(self, context, event):
        self.generation = _generation
        self.target = view_id(context.window, context.area, context.region)
        self.timer = context.window_manager.event_timer_add(0.25, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def cancel(self, context):
        if self.timer:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None

    def modal(self, context, event):
        window = context.window
        if self.generation != _generation or not running(window, "VIEW3D_OT_walk"):
            self.cancel(context)
            return {"FINISHED", "PASS_THROUGH"}
        if (event.type in {"RET", "NUMPAD_ENTER"} and event.value == "PRESS" and event.ctrl
                and not (event.alt or event.shift or event.oskey or event.is_repeat)):
            key = window.as_pointer()
            if key not in _shots:
                found = viewport(window, mouse=(event.mouse_x, event.mouse_y))
                found = found or viewport(window, target=self.target)
                if found:
                    try:
                        _shots[key] = snapshot(window, *found, resume=True)
                    except Exception as error:
                        self.report({"ERROR"}, f"未能截取视图：{error}")
                        return {"RUNNING_MODAL"}
        return {"PASS_THROUGH"}


def finish_note(window, shot):
    key = window.as_pointer()
    _shots.pop(key, None)
    if shot.resume:
        _resume[key] = (shot.view, time.monotonic() + 0.18)


class SCENE_REVIEW_OT_capture(Operator):
    bl_idname = "scene_review.capture"
    bl_label = "截图并添加备注"
    bl_description = "定格当前 3D 视图并填写问题备注（Ctrl+Enter）"

    note: StringProperty(name="问题备注", options={"SKIP_SAVE"})
    custom_name: StringProperty(name="指定文件名", options={"SKIP_SAVE"},
                                description="留空使用命名规则，也可以直接填写本张截图的文件名")

    def invoke(self, context, event):
        window = context.window
        key = window.as_pointer()
        shot = _shots.get(key)
        if shot is None:
            found = viewport(window, mouse=(event.mouse_x, event.mouse_y), area_hint=context.area)
            if not found:
                self.report({"WARNING"}, "当前窗口没有 3D 视图")
                return {"CANCELLED"}
            try:
                shot = snapshot(window, *found, resume=False)
            except Exception as error:
                self.report({"ERROR"}, f"未能截取视图：{error}")
                return {"CANCELLED"}
            _shots[key] = shot
        elif not shot.queued:
            return {"CANCELLED"}
        shot.queued = False
        self.note, self.custom_name = shot.note, shot.name
        return context.window_manager.invoke_props_dialog(
            self, width=510, title="记录场景问题", confirm_text="保存截图", translate=False)

    def draw(self, context):
        shot = _shots.get(context.window.as_pointer())
        if not shot:
            return
        layout = self.layout
        if shot.error:
            row = layout.row()
            row.alert = True
            row.label(text=shot.error, icon="ERROR")
            layout.prop(settings(), "directory")
        note_row = layout.row()
        note_row.activate_init = True
        note_row.prop(self, "note")
        layout.prop(self, "custom_name")
        filename = shot.source.filename(settings().pattern, self.note, self.custom_name)
        layout.label(text=filename + ".png", icon="IMAGE_DATA")
        layout.label(text=str(shot.source.folder(output_root())), icon="FILE_FOLDER")

    def execute(self, context):
        window = context.window
        key = window.as_pointer()
        shot = _shots.get(key)
        if shot is None:
            return {"CANCELLED"}
        try:
            folder = shot.source.folder(output_root())
            stem = shot.source.filename(settings().pattern, self.note, self.custom_name)
            path = save_pair(shot.source, folder, stem, self.note, shot.write_png)
        except Exception as error:
            shot.note, shot.name = self.note, self.custom_name
            shot.error = f"保存失败，请检查目录后重试：{error}"
            shot.queued = True
            self.report({"WARNING"}, shot.error)
            return {"CANCELLED"}
        _last_file[key] = path
        finish_note(window, shot)
        self.report({"INFO"}, f"巡检截图已保存：{path.name}")
        return {"FINISHED"}

    def cancel(self, context):
        shot = _shots.get(context.window.as_pointer())
        if shot and not shot.queued:
            finish_note(context.window, shot)


class SCENE_REVIEW_OT_folder(Operator):
    bl_idname = "scene_review.folder"
    bl_label = "打开本场景截图目录"

    def execute(self, context):
        try:
            folder = source_for(context.window).folder(output_root())
            folder.mkdir(parents=True, exist_ok=True)
            return bpy.ops.wm.path_open(filepath=str(folder))
        except (OSError, RuntimeError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}


class VIEW3D_PT_scene_review(Panel):
    bl_label = "场景巡检"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "场景巡检"

    def draw(self, context):
        layout = self.layout
        layout.operator("scene_review.walk", icon="PLAY")
        layout.operator("scene_review.capture", text="截图备注  Ctrl+Enter", icon="CAMERA_DATA")
        layout.operator("scene_review.folder", icon="FILE_FOLDER")
        last = _last_file.get(context.window.as_pointer())
        if last:
            layout.label(text=last.name, icon="CHECKMARK")
        layout.separator()
        layout.prop(settings(), "auto_walk")
        layout.prop(settings(), "directory")
        layout.prop(settings(), "pattern")


def update_window(window):
    key = window.as_pointer()
    shot = _shots.get(key)
    if shot:
        found = viewport(window, target=shot.view)
        if not found:
            _shots.pop(key, None)
        elif shot.queued and not running(window, "VIEW3D_OT_walk"):
            area, region = found
            with bpy.context.temp_override(window=window, area=area, region=region):
                bpy.ops.scene_review.capture("INVOKE_DEFAULT")
        return
    if running(window, "VIEW3D_OT_walk"):
        if not running(window, "SCENE_REVIEW_OT_watch"):
            found = viewport(window)
            if found:
                area, region = found
                with bpy.context.temp_override(window=window, area=area, region=region):
                    bpy.ops.scene_review.watch("INVOKE_DEFAULT")
        return
    if window.modal_operators:
        return
    if key in _resume:
        target, when = _resume[key]
        if time.monotonic() >= when:
            _resume.pop(key)
            found = viewport(window, target=target)
            if found:
                start_walk(window, *found)
        return
    identity = window.scene.session_uid
    if key not in _seen or _seen[key] != identity:
        found = viewport(window)
        if found:
            _seen[key] = identity
            if settings().auto_walk:
                start_walk(window, *found)


def tick():
    manager = bpy.context.window_manager
    if not manager or manager.is_interface_locked:
        return 0.4
    try:
        windows = [window for window in manager.windows if not window.parent and window.screen]
        live = {window.as_pointer() for window in windows}
        for state in (_shots, _resume, _seen, _last_file):
            for old_key in state.keys() - live:
                state.pop(old_key)
        for window in windows:
            update_window(window)
    except Exception:
        traceback.print_exc()
        return 1.0
    return 0.25


@persistent
def reset_runtime(_unused):
    global _generation
    _generation += 1
    for state in (_shots, _resume, _seen, _last_file):
        state.clear()


CLASSES = (SCENE_REVIEW_Preferences, SCENE_REVIEW_OT_walk, SCENE_REVIEW_OT_watch,
           SCENE_REVIEW_OT_capture, SCENE_REVIEW_OT_folder, VIEW3D_PT_scene_review)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    if bpy.app.background:
        return
    config = bpy.context.window_manager.keyconfigs.addon
    if config:
        keymap = config.keymaps.new(name="3D View", space_type="VIEW_3D")
        for key in ("RET", "NUMPAD_ENTER"):
            item = keymap.keymap_items.new("scene_review.capture", key, "PRESS", ctrl=True)
            _keymaps.append((keymap, item))
    bpy.app.handlers.load_post.append(reset_runtime)
    bpy.app.timers.register(tick, first_interval=0.8, persistent=True)


def unregister():
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
    if reset_runtime in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(reset_runtime)
    for keymap, item in _keymaps:
        keymap.keymap_items.remove(item)
    _keymaps.clear()
    reset_runtime(None)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
