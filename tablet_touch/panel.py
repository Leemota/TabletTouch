"""右侧 N 面板：撤销 / 重做 + 模式、拦截触摸、HSV 拾色器、前景 / 背景色。

四行布局（自上而下）：
1. 撤销、重做、模式下拉（与 3D 视图标题栏那个控件同源）
2. 拦截触摸：勾上后，落在 3D 视图里的触摸只做手势，不再点选/弹菜单
3. HSV 拾色器：色域块 + H/S/V 三根滑杆
4. 前景色 / 背景色：按哪个，第 3 行就编辑哪个

第 3、4 行直接改**统一绘制设置**里的颜色：前景 = UnifiedPaintSettings.color，
背景 = UnifiedPaintSettings.secondary_color（纹理/顶点/雕刻这些绘制模式里 X 键互换的那一对）。
5.x 里 UnifiedPaintSettings 挂在各自绘制模式的 tool_settings.<mode>.unified_paint_settings 上。
真拿不到时退回场景自己的 tt_color_fg / tt_color_bg，面板不至于空转。
"""

import colorsys
import sys

import bpy

from . import i18n

_SLOTS = ("fg", "bg")
_GUARD = {"fg": False, "bg": False}   # RGB <-> HSV 双向同步的重入保护

# 前景/背景在统一绘制设置里对应的两个颜色槽
_COLOR_ATTR = {"fg": "color", "bg": "secondary_color"}

# 当前模式用哪份绘制设置（每份各有自己的 unified_paint_settings）
_PAINT_BY_MODE = {
    'PAINT_TEXTURE': "image_paint",
    'PAINT_VERTEX': "vertex_paint",
    'PAINT_WEIGHT': "weight_paint",
    'SCULPT': "sculpt",
    'PAINT_GREASE_PENCIL': "gpencil_paint",
    'VERTEX_GREASE_PENCIL': "gpencil_vertex",
}
_PAINT_DEFAULT = "image_paint"

_SYNC_INTERVAL = 0.2   # 颜色被别处改动后，多久把 H/S/V 拉回来


def _version_text():
    """插件版本（取自包里的 bl_info，免得两处写版本号对不上）。"""
    mod = sys.modules.get(__package__ or "tablet_touch")
    ver = (getattr(mod, "bl_info", None) or {}).get("version")
    if not ver:
        return ""
    return ".".join(str(int(v)) for v in ver)


# ------------------------------------------------------------------ 颜色数学
def _hsv_to_rgb(h, s, v):
    return colorsys.hsv_to_rgb(max(0.0, min(360.0, h)) / 360.0,
                               max(0.0, min(1.0, s)),
                               max(0.0, min(1.0, v)))


def _rgb_to_hsv(rgb):
    h, s, v = colorsys.rgb_to_hsv(rgb[0], rgb[1], rgb[2])
    return h * 360.0, s, v


def _slot_props(slot):
    return (f"tt_{slot}_h", f"tt_{slot}_s", f"tt_{slot}_v", f"tt_color_{slot}")


def unified_settings(context):
    """当前模式的统一绘制设置（没有就退回纹理绘制那份）。"""
    ts = getattr(context, "tool_settings", None)
    if ts is None:
        return None
    mode = getattr(context, "mode", "")
    for name in (_PAINT_BY_MODE.get(mode, _PAINT_DEFAULT), _PAINT_DEFAULT):
        try:
            ups = getattr(getattr(ts, name), "unified_paint_settings")
        except Exception:
            ups = None
        if ups is not None:
            return ups
    return None


def _target(context, slot):
    """前景/背景的"真身"：(拥有者, 属性名)。

    优先改统一绘制设置里的 color / secondary_color，拿不到就退回场景自己的颜色。
    """
    ups = unified_settings(context)
    attr = _COLOR_ATTR[slot]
    if ups is not None and hasattr(ups, attr):
        return ups, attr
    return context.scene, f"tt_color_{slot}"


def _make_hsv_update(slot):
    """拖动 H/S/V -> 写回目标颜色（笔刷，或退回场景）。"""
    ph, ps, pv = f"tt_{slot}_h", f"tt_{slot}_s", f"tt_{slot}_v"

    def _update(self, context):
        if _GUARD[slot]:
            return
        rgb = _hsv_to_rgb(getattr(self, ph), getattr(self, ps), getattr(self, pv))
        owner, prop = _target(context, slot)
        try:
            cur = getattr(owner, prop)
        except Exception:
            return
        # Brush.color 是 RGB 三元组，场景里那份是 RGBA 四元组，长度要跟着目标走
        value = ((rgb[0], rgb[1], rgb[2], cur[3] if len(cur) > 3 else 1.0)
                 if len(cur) > 3 else (rgb[0], rgb[1], rgb[2]))
        _GUARD[slot] = True
        try:
            setattr(owner, prop, value)
            # 统一颜色没开的话，这里改的值不参与绘制——第一次动颜色时顺手打开
            if owner is not context.scene and hasattr(owner, "use_unified_color") \
                    and not owner.use_unified_color:
                owner.use_unified_color = True
        finally:
            _GUARD[slot] = False
    return _update


def _make_rgb_update(slot):
    """在色域块里取色 -> 反算 H/S/V。

    灰（S=0）和黑（V=0）的色相是没定义的，这时保留原来的 H（黑还要保留 S），
    否则手指在色域块上下滑一下，色相就乱跳。
    """
    ph, ps, pv, pc = _slot_props(slot)

    def _update(self, context):
        if _GUARD[slot]:
            return
        c = getattr(self, pc)
        h, s, v = _rgb_to_hsv(c)
        if s <= 1e-6:
            h = getattr(self, ph)
        if v <= 1e-6:
            h = getattr(self, ph)
            s = getattr(self, ps)
        _GUARD[slot] = True
        try:
            setattr(self, ph, h)
            setattr(self, ps, s)
            setattr(self, pv, v)
        finally:
            _GUARD[slot] = False
    return _update


def apply_picked_color(rgb, slot=None):
    """把取到的颜色（线性 RGB）写进前景/背景色。

    默认写面板上激活的那个槽；H/S/V 滑杆由定时器在 0.2s 内跟上，手感一致。
    """
    ctx = bpy.context
    scene = getattr(ctx, "scene", None)
    if slot is None:
        slot = "bg" if getattr(scene, "tt_color_active", "FG") == "BG" else "fg"
    owner, prop = _target(ctx, slot)
    try:
        cur = getattr(owner, prop)
    except Exception:
        return slot
    value = ((rgb[0], rgb[1], rgb[2], cur[3] if len(cur) > 3 else 1.0)
             if len(cur) > 3 else (rgb[0], rgb[1], rgb[2]))
    _GUARD[slot] = True
    try:
        setattr(owner, prop, value)
        if owner is not ctx.scene and hasattr(owner, "use_unified_color") \
                and not owner.use_unified_color:
            owner.use_unified_color = True
    finally:
        _GUARD[slot] = False
    return slot


def sync_from_target():
    """把颜色"真身"的状态拉回 H/S/V 滑杆。

    笔刷颜色可能在别处被改：Blender 自带的拾色器、X 键互换前后景、换了支笔刷、
    切换绘制模式。这里定时对一下，不一样就以真身为准刷新 H/S/V。
    """
    try:
        ctx = bpy.context
        scene = getattr(ctx, "scene", None)
        if scene is None:
            return _SYNC_INTERVAL
        for slot in _SLOTS:
            if _GUARD[slot]:
                continue
            owner, prop = _target(ctx, slot)
            cur = getattr(owner, prop, None)
            if cur is None or len(cur) < 3:
                continue
            ph, ps, pv = f"tt_{slot}_h", f"tt_{slot}_s", f"tt_{slot}_v"
            want = _hsv_to_rgb(getattr(scene, ph), getattr(scene, ps),
                               getattr(scene, pv))
            if (abs(cur[0] - want[0]) < 1e-4 and abs(cur[1] - want[1]) < 1e-4
                    and abs(cur[2] - want[2]) < 1e-4):
                continue
            h, s, v = _rgb_to_hsv(cur)
            if s <= 1e-6:
                h = getattr(scene, ph)
            if v <= 1e-6:
                h = getattr(scene, ph)
                s = getattr(scene, ps)
            _GUARD[slot] = True
            try:
                setattr(scene, ph, h)
                setattr(scene, ps, s)
                setattr(scene, pv, v)
            finally:
                _GUARD[slot] = False
    except Exception:
        pass
    return _SYNC_INTERVAL


# -------------------------------------------------------------------- 属性
def _register_scene_props():
    scene = bpy.types.Scene
    scene.tt_color_active = bpy.props.EnumProperty(
        name="激活的颜色",
        items=(('FG', "前景色", "第 3 行的拾色器编辑前景色"),
               ('BG', "背景色", "第 3 行的拾色器编辑背景色")),
        default='FG',
    )
    defaults = {"fg": ((0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0)),
                "bg": ((1.0, 1.0, 1.0, 1.0), (0.0, 0.0, 1.0))}
    for slot in _SLOTS:
        rgb, hsv = defaults[slot]
        setattr(scene, f"tt_color_{slot}", bpy.props.FloatVectorProperty(
            name="前景色" if slot == "fg" else "背景色",
            subtype='COLOR_GAMMA', size=4, min=0.0, max=1.0, default=rgb,
            update=_make_rgb_update(slot),
        ))
        setattr(scene, f"tt_{slot}_h", bpy.props.FloatProperty(
            name="H", description="色相", min=0.0, max=360.0, default=hsv[0],
            update=_make_hsv_update(slot),
        ))
        setattr(scene, f"tt_{slot}_s", bpy.props.FloatProperty(
            name="S", description="饱和度", min=0.0, max=1.0, default=hsv[1],
            update=_make_hsv_update(slot),
        ))
        setattr(scene, f"tt_{slot}_v", bpy.props.FloatProperty(
            name="V", description="明度", min=0.0, max=1.0, default=hsv[2],
            update=_make_hsv_update(slot),
        ))


def _unregister_scene_props():
    scene = bpy.types.Scene
    for slot in _SLOTS:
        for name in _slot_props(slot):
            if hasattr(scene, name):
                delattr(scene, name)
    if hasattr(scene, "tt_color_active"):
        delattr(scene, "tt_color_active")


# ------------------------------------------------------------------ 操作符
class TABLETTOUCH_OT_undo(bpy.types.Operator):
    bl_idname = "tablet_touch.undo"
    bl_label = "撤销"
    bl_description = "撤销上一步（等同于 Ctrl+Z）"

    def execute(self, context):
        # 撤销栈为空时 bpy.ops.ed.undo() 会抛 "poll() failed"，
        # 那不是错误，只是没东西可撤——静默跳过即可。
        try:
            bpy.ops.ed.undo()
        except RuntimeError:
            pass
        return {'FINISHED'}


class TABLETTOUCH_OT_redo(bpy.types.Operator):
    bl_idname = "tablet_touch.redo"
    bl_label = "重做"
    bl_description = "重做刚撤销的一步（等同于 Ctrl+Shift+Z）"

    def execute(self, context):
        try:
            bpy.ops.ed.redo()
        except RuntimeError:
            pass
        return {'FINISHED'}


class TABLETTOUCH_OT_color_target(bpy.types.Operator):
    bl_idname = "tablet_touch.color_target"
    bl_label = "选择要编辑的颜色"
    bl_description = "点哪个，上面的拾色器就编辑哪个颜色"
    bl_options = {'INTERNAL'}

    target: bpy.props.EnumProperty(items=(('FG', "前景色", ""), ('BG', "背景色", "")))

    def execute(self, context):
        context.scene.tt_color_active = self.target
        return {'FINISHED'}


# --------------------------------------------------------------------- 面板
def _prefs(context):
    try:
        return context.preferences.addons[__package__.split(".")[0]].preferences
    except Exception:
        return None


def _mode_label(context):
    """当前模式的名字，跟标题栏那个下拉的显示一致（随界面语言）。"""
    obj = context.active_object
    mode = obj.mode if obj is not None else 'OBJECT'
    try:
        items = bpy.ops.object.mode_set.get_rna_type().properties["mode"].enum_items
        for item in items:
            if item.identifier == mode:
                return item.name
    except Exception:
        pass
    return mode


class VIEW3D_PT_tablet_touch(bpy.types.Panel):
    bl_idname = "VIEW3D_PT_tablet_touch"
    bl_label = "触屏工具"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Tablet Touch"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        prefs = _prefs(context)
        active = scene.tt_color_active

        # 1) 撤销 / 重做 / 模式：用 split 把前两个按钮各撑到 20% 宽（比原来宽一倍）
        head = layout.split(factor=0.20, align=True)
        head.scale_y = 1.32
        head.operator("tablet_touch.undo", text="", icon='LOOP_BACK')
        tail = head.split(factor=0.25, align=True)
        tail.operator("tablet_touch.redo", text="", icon='LOOP_FORWARDS')
        tail.operator_menu_enum("object.mode_set", "mode", text=_mode_label(context))

        # 2) 拦截触摸 / 只在落笔处绘制
        if prefs is not None:
            layout.prop(prefs, "intercept_touch", text="拦截触摸")
            layout.prop(prefs, "paint_lock", text="只在落笔处绘制")

        layout.separator(factor=0.6)

        # 3) HSV 拾色器（直接画在笔刷/场景颜色上）
        owner, prop = _target(context, active.lower())
        col = layout.column(align=True)
        col.template_color_picker(owner, prop, value_slider=True)
        col.separator(factor=0.4)
        box = col.column(align=True)
        box.prop(scene, f"tt_{active.lower()}_h", text="H", slider=True)
        box.prop(scene, f"tt_{active.lower()}_s", text="S", slider=True)
        box.prop(scene, f"tt_{active.lower()}_v", text="V", slider=True)

        layout.separator(factor=0.6)

        # 4) 前景色 / 背景色（激活的那个呈按下状态）
        # 色块控件不吃 scale_y（固定高度），所以这里统一用默认行高，
        # 按钮和色块才会一样高。
        row = layout.row(align=True)
        for slot, key, label in (("fg", 'FG', "前景"), ("bg", 'BG', "背景")):
            cell = row.split(factor=0.72, align=True)
            op = cell.operator("tablet_touch.color_target", text=i18n.t(label),
                               depress=active == key)
            op.target = key
            cell.prop(*_target(context, slot), text="")

        # 5) 版本号
        layout.separator(factor=0.4)
        ver = layout.row()
        ver.alignment = 'RIGHT'
        ver.label(text=f"Tablet Touch {_version_text()}")


_classes = (TABLETTOUCH_OT_undo, TABLETTOUCH_OT_redo,
            TABLETTOUCH_OT_color_target, VIEW3D_PT_tablet_touch)


def register():
    _register_scene_props()
    for cls in _classes:
        bpy.utils.register_class(cls)
    try:
        if not bpy.app.timers.is_registered(sync_from_target):
            bpy.app.timers.register(sync_from_target,
                                    first_interval=_SYNC_INTERVAL,
                                    persistent=True)
    except Exception:
        pass


def unregister():
    try:
        if bpy.app.timers.is_registered(sync_from_target):
            bpy.app.timers.unregister(sync_from_target)
    except Exception:
        pass
    for cls in reversed(_classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    _unregister_scene_props()
