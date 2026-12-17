"""Tablet Touch —— 触屏手势导航（仅 3D 视图）

1 指拖动 = 平移    2 指开合 = 缩放    2 指一起滑 = 环绕旋转

实现方式：在 Blender 的窗口过程上挂一层 WM_TOUCH 钩子，直接读触摸触点，
然后每帧改 RegionView3D。不注册键位、不抢鼠标，所以鼠标和手写笔的原有
操作（点选、框选、压感绘制）完全不受影响。

双指同时管缩放和旋转，由触点运动自己判定：指头开合（双指距离变化）大于
质心位移就算缩放，反之算环绕。三指及以上的手势已取消，那几根手指不接，
Windows 的三指/四指系统手势可以照原样保留。
"""

import logging
import os
import tempfile
import time

import bpy

from . import gesture, i18n, paint_lock, panel, win_touch

bl_info = {
    "name": "Tablet Touch",
    "author": "local",
    "version": (0, 9, 0),
    "blender": (4, 2, 0),
    "location": "3D 视图 > 侧栏（N）> Tablet Touch / 3D View > Sidebar (N) > Tablet Touch",
    "description": "触屏手势导航：单指平移 / 双指开合缩放 / 双指滑动环绕；"
                   "Touch gestures: one-finger pan, two-finger pinch zoom and "
                   "two-finger swipe orbit",
    "category": "3D View",
}

_LOG_PATH = os.path.join(tempfile.gettempdir(), "tablet_touch.log")
_TICK = 0.01
_SCAN_EVERY = 2.0
# 诊断期强制写日志（不用勾"写调试日志"也能拿到现场）；确认没问题后改回 False
_FORCE_DEBUG = True

_log = logging.getLogger(__name__.split(".")[0])
_log.setLevel(logging.INFO)


def _log_path():
    return _LOG_PATH


class TabletTouchPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    enabled: bpy.props.BoolProperty(
        name="启用手势",
        default=True,
        description="关闭后立刻卸掉窗口钩子，等同于没装",
        update=lambda self, context: _apply_enabled(self.enabled),
    )
    pan_speed: bpy.props.FloatProperty(
        name="平移速度", default=1.0, min=0.1, max=4.0, soft_min=0.3, soft_max=3.0,
        description="1 指拖动的跟手倍率",
        update=lambda self, context: _apply_settings(),
    )
    zoom_speed: bpy.props.FloatProperty(
        name="缩放速度", default=1.0, min=0.1, max=4.0, soft_min=0.3, soft_max=3.0,
        update=lambda self, context: _apply_settings(),
    )
    rotate_speed: bpy.props.FloatProperty(
        name="旋转速度", default=0.005, min=0.0005, max=0.02,
        description="双指滑动时质心每移动一个像素转多少弧度（0.005 约 0.29°/px）",
        update=lambda self, context: _apply_settings(),
    )
    palm_size: bpy.props.IntProperty(
        name="手掌过滤", default=0, min=0, max=100000,
        description="接触面积（像素²）超过它的触点忽略；0 = 不过滤。手掌一般是几千以上",
        update=lambda self, context: _apply_settings(),
    )
    swallow_touch_mouse: bpy.props.BoolProperty(
        name="吞掉触摸产生的假鼠标",
        default=True,
        description="触摸会被 Windows 提升成左键消息，开启后这些假消息被吞掉，避免手指按下时误选中物体",
        update=lambda self, context: _apply_settings(),
    )
    swallow_hold_rmb: bpy.props.BoolProperty(
        name="吞掉长按右键",
        default=True,
        description="手指按住不动时 Windows 会合成一次右键（在 Blender 里会弹右键菜单、打断拖动）。"
                    "开着时，画布上的这次长按右键被吞掉",
        update=lambda self, context: _apply_settings(),
    )
    debug: bpy.props.BoolProperty(
        name="写调试日志",
        default=False,
        description="把钩子状态和触点统计写到临时目录的 tablet_touch.log",
        update=lambda self, context: _setup_logging(),
    )
    tap_click: bpy.props.BoolProperty(
        name="拖动结束后还原选中",
        default=True,
        description="手指按下会被系统当成一次左键点击（弹出菜单/按钮/gizmo 就靠它）。"
                    "开着时，一次拖动结束后把那次点选撤销，带动画就只改视角、不改选择",
        update=lambda self, context: _apply_settings(),
    )
    intercept_touch: bpy.props.BoolProperty(
        name="拦截触摸",
        default=False,
        description="开启后，落在 3D 视图里的触摸只做手势：不再产生点击、不会选中物体、"
                    "也不会弹出菜单；面板、工具栏等界面上的触摸照常可用",
        update=lambda self, context: _apply_settings(),
    )
    paint_lock: bpy.props.BoolProperty(
        name="只在落笔处绘制",
        default=False,
        description="纹理绘制时，在落笔瞬间按笔刷大小检测笔尖附近的网格面并自动打开「面选择遮罩」，"
                    "整笔只画这几个面，不会画到屏幕上重叠的远处网格；勾选本项时会自动关闭一次视口叠加层"
                    "（避免面遮罩的白色蒙版晃眼），之后可自行重新打开，不会再被强行关闭；抬笔恢复选区，悬停时不做检测",
        update=lambda self, context: _apply_settings(),
    )
    intercept_pointer: bpy.props.BoolProperty(
        name="同时拦截指针消息",
        default=False,
        description="备用开关。手指被提升成鼠标消息这条路已经拦住了；如果实机仍然能"
                    "点选物体，说明这台机器的点击来自 Windows Ink 指针消息，再打开它。"
                    "打开后若手势失灵就关回去",
        update=lambda self, context: _apply_settings(),
    )
    sidebar_gestures: bpy.props.BoolProperty(
        name="侧栏也认手势",
        default=True,
        description="侧栏（N 面板）那一条在视口右边缘，默认不响应手势，看起来就是一条死区。"
                    "开启后，在侧栏上用两根手指同样能缩放、滑动环绕；单指仍然只是点面板",
        update=lambda self, context: _apply_settings(),
    )
    sidebar_single: bpy.props.BoolProperty(
        name="侧栏单指也平移",
        default=False,
        description="再把侧栏上的单指也算成平移手势。代价：手指拖拾色器/滑条时视角会跟着动，"
                    "一般不需要开",
        update=lambda self, context: _apply_settings(),
    )
    pen_pick_button: bpy.props.EnumProperty(
        name="笔取色按键",
        items=(('ANY', "任意笔按键", "笔尖以外的任何键（侧键、第三键）按下就取色"),
               ('RMB', "侧键（右键）", "Windows 上最常见的笔侧键映射"),
               ('MMB', "第三键（中键）", "笔上的第三个按键映射成中键时选这个"),
               ('XB1', "X 键 1", "笔键映射成鼠标 XBUTTON1 时选这个"),
               ('XB2', "X 键 2", "笔键映射成鼠标 XBUTTON2 时选这个"),
               ('OFF', "关闭", "不做取色")),
        default='ANY',
        description="按下笔上这个键 = 取色：把笔尖下那个像素的颜色写进前景/背景色，"
                    "同时吞掉这次按键（不会弹右键菜单）。按不到就打开「写调试日志」，"
                    "日志里会打印笔实际发出的按键名",
        update=lambda self, context: _apply_settings(),
    )

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        col = layout.column()
        col.prop(self, "enabled")
        if win_touch.IS_WINDOWS:
            hooked = win_touch.hooked_count()
            col.label(text=i18n.t("已挂钩窗口：{}").format(hooked),
                      icon='INFO' if hooked else 'ERROR')
        else:
            col.label(text=i18n.t("仅 Windows 支持"), icon='ERROR')
        layout.separator()
        col = layout.column()
        col.prop(self, "pan_speed")
        col.prop(self, "zoom_speed")
        col.prop(self, "rotate_speed")
        col.prop(self, "palm_size")
        layout.separator()
        col = layout.column()
        col.prop(self, "swallow_touch_mouse")
        col.prop(self, "swallow_hold_rmb")
        col.prop(self, "tap_click")
        col.prop(self, "intercept_touch")
        if self.intercept_touch:
            col.prop(self, "intercept_pointer")
        col.prop(self, "paint_lock")
        if self.intercept_touch and win_touch.STATE is not None:
            col.label(text=i18n.t("已拦截触摸派生鼠标：{}").format(
                win_touch.STATE.intercepted), icon='INFO')
        col.prop(self, "sidebar_gestures")
        if self.sidebar_gestures:
            col.prop(self, "sidebar_single")
        col.prop(self, "pen_pick_button")
        col.prop(self, "debug")
        row = layout.row()
        row.operator("tablet_touch.selftest", icon='PLAY')
        row.operator("tablet_touch.rehook", icon='FILE_REFRESH')
        layout.label(text=i18n.t("日志：{}").format(_LOG_PATH), icon='TEXT')


# --------------------------------------------------------------------- 状态
_timer_handle = None
_last_scan = 0.0
_last_stats = (-1, -1)
_prefs = None


def _prefs_obj():
    try:
        return bpy.context.preferences.addons[__package__].preferences
    except Exception:
        return None


def _apply_settings():
    p = _prefs_obj()
    if p is None:
        return
    gesture.SETTINGS.enabled = p.enabled
    gesture.SETTINGS.pan_speed = p.pan_speed
    gesture.SETTINGS.zoom_speed = p.zoom_speed
    gesture.SETTINGS.rotate_speed = p.rotate_speed
    gesture.SETTINGS.palm_size = p.palm_size
    gesture.SETTINGS.restore_selection = p.tap_click
    gesture.SETTINGS.sidebar_gestures = p.sidebar_gestures
    gesture.SETTINGS.sidebar_single = p.sidebar_single
    paint_lock.set_enabled(p.paint_lock)
    if win_touch.STATE is not None:
        win_touch.STATE.palm_size = p.palm_size
        win_touch.STATE.swallow_touch_mouse = p.swallow_touch_mouse
        win_touch.STATE.swallow_hold_rmb = p.swallow_hold_rmb
        win_touch.STATE.intercept_touch = p.intercept_touch
        win_touch.STATE.intercept_pointer = p.intercept_pointer
        win_touch.STATE.pen_pick_button = p.pen_pick_button
        win_touch.STATE.debug = p.debug or _FORCE_DEBUG
        win_touch.STATE.enabled = p.enabled


def _apply_enabled(flag):
    _apply_settings()
    if not win_touch.IS_WINDOWS:
        return
    if flag:
        n = win_touch.hook_all()
        _log.info("启用手势，新挂钩 %d 个窗口（共 %d）", n, win_touch.hooked_count())
    else:
        win_touch.unhook_all()
        gesture.reset()
        _log.info("已停用手势，钩子全部卸掉")


def _setup_logging():
    p = _prefs_obj()
    want = bool(p and p.debug) or _FORCE_DEBUG
    for h in list(_log.handlers):
        if getattr(h, "_tablet_touch", False):
            _log.removeHandler(h)
            h.close()
    if not want:
        _log.setLevel(logging.CRITICAL)
        return
    handler = logging.FileHandler(_LOG_PATH, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler._tablet_touch = True
    _log.addHandler(handler)
    _log.setLevel(logging.INFO)
    _log.info("=== tablet_touch 启动 pid=%s blender=%s ===", os.getpid(),
              bpy.app.version_string)


def _timer():
    global _last_scan, _last_stats
    try:
        if win_touch.IS_WINDOWS and win_touch.STATE is not None and win_touch.STATE.enabled:
            gesture.tick()
            paint_lock.tick()
            now = time.perf_counter()
            if now - _last_scan > _SCAN_EVERY:
                _last_scan = now
                win_touch.prune()
                win_touch.hook_all()
                snap = (win_touch.STATE.raw_hits, win_touch.STATE.swallowed,
                        win_touch.STATE.pinned, win_touch.STATE.hold_rmb)
                if snap != _last_stats:
                    _last_stats = snap
                    _log.info("触摸统计 raw=%d swallowed=%d pinned=%d hold_rmb=%d", *snap)
    except Exception as exc:  # timer 里出错也不能影响 Blender
        _log.warning("tick 异常：%r", exc)
    return _TICK


# ------------------------------------------------------------------ 操作符
class TABLETTOUCH_OT_rehook(bpy.types.Operator):
    bl_idname = "tablet_touch.rehook"
    bl_label = "重新挂钩"
    bl_description = "重新扫描 Blender 窗口并安装触摸钩子（新开过窗口时用）"

    def execute(self, context):
        if not win_touch.IS_WINDOWS:
            self.report({'ERROR'}, i18n.t("仅 Windows 支持"))
            return {'CANCELLED'}
        win_touch.unhook_all()
        n = win_touch.hook_all()
        self.report({'INFO'}, i18n.t("挂钩窗口 {} 个").format(n))
        return {'FINISHED'}


class TABLETTOUCH_OT_selftest(bpy.types.Operator):
    bl_idname = "tablet_touch.selftest"
    bl_label = "手势自检"
    bl_description = "用合成位移依次演示平移/缩放/环绕，验证数学部分是否正常，结束后还原视角"

    def execute(self, context):
        area = context.area
        if area is None or area.type != 'VIEW_3D':
            self.report({'ERROR'}, i18n.t("请在 3D 视图里运行"))
            return {'CANCELLED'}
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is None:
            self.report({'ERROR'}, i18n.t("找不到 3D 视图区域"))
            return {'CANCELLED'}
        rv3d = area.spaces.active.region_3d
        if rv3d is None:
            self.report({'ERROR'}, i18n.t("区域没有 3D 视图数据"))
            return {'CANCELLED'}

        saved = (rv3d.view_location.copy(), rv3d.view_distance, rv3d.view_rotation.copy())
        steps = [("平移", 'PAN')] * 24 + [("缩放", 'ZOOM')] * 20 + [("环绕", 'ORBIT')] * 24
        idx = [0]

        def _step():
            i = idx[0]
            if i >= len(steps):
                loc, dist, rot = saved
                try:
                    rv3d.view_location = loc
                    rv3d.view_distance = dist
                    rv3d.view_rotation = rot
                except Exception:
                    pass
                return None
            kind = steps[i][1]
            try:
                if kind == 'PAN':
                    gesture.apply_pan(rv3d, region, 6.0, -2.0)
                elif kind == 'ZOOM':
                    gesture.apply_zoom(rv3d, 1.03)
                else:
                    gesture.apply_orbit(rv3d, 4.0, 1.0)
            except Exception as exc:
                _log.warning("selftest 异常 %r", exc)
                return None
            idx[0] += 1
            area.tag_redraw()
            return 0.02

        bpy.app.timers.register(_step, first_interval=0.05)
        self.report({'INFO'}, i18n.t("自检中：平移 → 缩放 → 环绕，结束后自动还原"))
        return {'FINISHED'}


# ------------------------------------------------------------------ 注册
_classes = (TabletTouchPreferences, TABLETTOUCH_OT_rehook, TABLETTOUCH_OT_selftest)


def register():
    global _timer_handle
    i18n.register(__package__)
    for cls in _classes:
        bpy.utils.register_class(cls)
    panel.register()

    _setup_logging()
    if win_touch.IS_WINDOWS and win_touch.STATE is not None:
        _apply_settings()
        if gesture.SETTINGS.enabled:
            n = win_touch.hook_all()
            _log.info("register: 挂钩 %d 个窗口", n)
        _timer_handle = bpy.app.timers.register(_timer, first_interval=0.2,
                                                persistent=True)
    else:
        _log.info("register: 非 Windows，钩子未安装")


def unregister():
    global _timer_handle
    if _timer_handle is not None:
        try:
            bpy.app.timers.unregister(_timer_handle)
        except Exception:
            pass
        _timer_handle = None
    if win_touch.IS_WINDOWS:
        win_touch.unhook_all()
    gesture.reset()
    paint_lock.release()
    try:
        panel.unregister()
    except Exception:
        pass
    for cls in reversed(_classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    i18n.unregister(__package__)
