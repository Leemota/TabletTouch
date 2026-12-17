"""只在落笔处命中的那几个面上绘制（纹理绘制辅助）。

Blender 的纹理绘制按屏幕投影找面：只要某个面在屏幕上落进笔刷圆圈、
而且没有被挡住，就会被涂到，跟它离笔尖有多远无关。于是落笔那一瞬间，
笔刷够到的远处可见网格也会一起被涂上。

做法：
* 完全不在悬停时做任何检测（笔悬停/移动不耗性能、不改选区）。
* 笔落下的那一刻（pen down），用笔尖射线拿到落笔点 P 和面；
* 按当前笔刷大小（像素半径）把笔刷圆圈采样成一批射线，
  对每条射线打在活动网格上的点 Q，只接受离 P 不超过
  笔刷世界半径若干倍（深度相近）的命中面 —— 远处背景/后面那块即使
  在同一个笔刷圆圈里，3D 距离对不上，也不会被收进来；
* 把这些命中面设为选中面并打开「面选择遮罩」，整笔冻结在这一小组面上；
* 抬笔 / 关闭开关 / 离开纹理绘制模式时还原原来的遮罩开关和选区。

开关关闭时本模块不做任何事。
"""

import logging
import math
import time

import bpy
import numpy as np

from mathutils import Vector

from . import win_touch

_log = logging.getLogger(__name__.split(".")[0])


class Settings:
    enabled = False


SETTINGS = Settings()

_SAMPLES = 1200         # 笔刷圆圈里的采样目标点数
_MIN_SPACING = 1.2      # px：采样网格最小间距
_DEPTH_SLACK = 3.0      # 允许命中点离落笔点多远（× 笔刷世界半径）——挡住远处网格
_FALLBACK_RADIUS = 40.0  # px：拿不到笔刷大小时的兜底半径


# ------------------------------------------------------------------ 基础工具
def _main_window():
    """面积最大的窗口（主窗口）。"""
    try:
        wm = bpy.context.window_manager
        wins = list(wm.windows) if wm else []
        if not wins:
            return None
        return max(wins, key=lambda w: w.width * w.height)
    except Exception:
        return None


def _active_mesh_object():
    """主窗口里处于纹理绘制模式的活动网格物体。"""
    obj = None
    win = _main_window()
    try:
        vl = getattr(win, "view_layer", None) if win is not None else None
        if vl is not None:
            obj = vl.objects.active
    except Exception:
        obj = None
    if obj is None:
        try:
            obj = bpy.context.view_layer.objects.active
        except Exception:
            obj = None
    try:
        if obj is not None and obj.type == 'MESH' and obj.mode == 'TEXTURE_PAINT':
            return obj
    except Exception:
        pass
    return None


def _view3d_region_at(win, ux, uy):
    """窗口 UI 坐标 (ux, uy) 落在哪个 3D 视图的 WINDOW 区域里。"""
    try:
        for area in win.screen.areas:
            if area.type != 'VIEW_3D':
                continue
            if not (area.x <= ux <= area.x + area.width
                    and area.y <= uy <= area.y + area.height):
                continue
            for region in area.regions:
                if region.type != 'WINDOW':
                    continue
                if (region.x <= ux <= region.x + region.width
                        and region.y <= uy <= region.y + region.height):
                    return area, region
    except Exception:
        pass
    return None


def _brush_radius_px():
    """当前纹理绘制笔刷的像素半径（拿不到返回兜底值）。"""
    try:
        ts = bpy.context.tool_settings
        ip = ts.image_paint
        ups = getattr(ip, "unified_paint_settings", None)
        if ups is not None and getattr(ups, "use_unified_size", False):
            s = float(ups.size)
            if s > 0.0:
                return s
        br = getattr(ip, "brush", None)
        if br is None:
            br = getattr(bpy.context, "brush", None)
        if br is not None:
            s = float(br.size)
            if s > 0.0:
                return s
    except Exception:
        pass
    return _FALLBACK_RADIUS


def _ray_local(obj, inv_mw, origin, direction):
    """世界空间射线 → 对象空间 ray_cast，返回 (命中点世界坐标, 面索引)。"""
    try:
        o = inv_mw @ origin
        d = (inv_mw.to_3x3() @ direction).normalized()
        hit, loc, _normal, face = obj.ray_cast(o, d)
        if hit:
            return (obj.matrix_world @ loc), int(face)
    except Exception:
        pass
    return None, -1


def _world_per_pixel(rv3d, region, point):
    """在 point 所在深度，1 个 UI 像素对应多少世界单位。失败返回 None。"""
    try:
        pm = rv3d.perspective_matrix

        def ndc(p):
            v = pm @ p.to_4d()
            if abs(v.w) < 1e-9:
                return None
            return v.x / v.w, v.y / v.w

        n0 = ndc(point)
        if n0 is None:
            return None
        rinv = rv3d.view_matrix.inverted().to_3x3()
        right = (rinv @ Vector((1.0, 0.0, 0.0))).normalized()
        up = (rinv @ Vector((0.0, 1.0, 0.0))).normalized()
        n1 = ndc(point + right)
        n2 = ndc(point + up)
        if n1 is None or n2 is None:
            return None
        px_x = abs(n1[0] - n0[0]) * region.width * 0.5
        px_y = abs(n2[1] - n0[1]) * region.height * 0.5
        vals = [v for v in (px_x, px_y) if v > 1e-9]
        if not vals:
            return None
        return 1.0 / min(vals)      # 取较粗的一边，宁大可覆盖
    except Exception:
        return None


# ------------------------------------------------------------------ 托管状态
class _Managed:
    """被本功能改过遮罩的物体：记住原样，还原时用。"""

    __slots__ = ("obj", "mesh", "prev_mask", "prev_sel")

    def __init__(self, obj):
        self.obj = obj
        self.mesh = obj.data
        try:
            self.prev_mask = bool(self.mesh.use_paint_mask)
        except Exception:
            self.prev_mask = False
        try:
            n = len(self.mesh.polygons)
            self.prev_sel = np.empty(n, dtype=np.bool_)
            self.mesh.polygons.foreach_get("select", self.prev_sel)
        except Exception:
            self.prev_sel = None


_MANAGED = None
_STROKE_ACTIVE = False
# 勾选功能时被关掉叠加层的 3D 视图空间：[(space, 原来的 show_overlays)]
_HIDDEN_OVERLAYS = []


def _hide_overlays(win):
    """把勾选那一刻这个窗口里所有 3D 视图的叠加层关掉（只关一次）。

    Blender 在「面选择遮罩」开启时，会把所有没选中的面刷一层 20% 白色蒙版，
    关掉 show_overlays 就看不见了（画笔光标不依赖叠加层，不受影响）。
    这里只在勾选功能时关一次，之后用户自己再打开叠加层不会被强行关掉。
    """
    try:
        for area in win.screen.areas:
            if area.type != 'VIEW_3D':
                continue
            sp = area.spaces.active
            ov = getattr(sp, "overlay", None)
            if ov is None:
                continue
            if any(prev_sp is sp for prev_sp, _ in _HIDDEN_OVERLAYS):
                continue
            if not ov.show_overlays:
                continue
            _HIDDEN_OVERLAYS.append((sp, True))
            ov.show_overlays = False
            try:
                area.tag_redraw()
            except Exception:
                pass
    except Exception:
        pass


def _hide_overlays_all():
    """把当前 Blender 所有窗口的 3D 视图叠加层都关掉一次。"""
    try:
        wm = bpy.context.window_manager
        if wm is None:
            return
        for win in wm.windows:
            _hide_overlays(win)
    except Exception:
        pass


def hide_overlays_now():
    """勾选功能时调用一次：马上把叠加层关掉；之后不再持续锁定。"""
    _hide_overlays_all()


def set_enabled(flag):
    """偏好在「关」和「开」之间切换时调用。"""
    was = SETTINGS.enabled
    SETTINGS.enabled = bool(flag)
    if SETTINGS.enabled and not was:
        hide_overlays_now()
    elif was and not SETTINGS.enabled:
        release()


def _restore_overlays():
    global _HIDDEN_OVERLAYS
    if not _HIDDEN_OVERLAYS:
        return
    items = _HIDDEN_OVERLAYS
    _HIDDEN_OVERLAYS = []
    for sp, prev in items:
        try:
            # 只还原我们自己关掉、现在仍是关闭的那些；用户手动重新打开的保持不动
            if not sp.overlay.show_overlays:
                sp.overlay.show_overlays = prev
        except Exception:
            pass
    _tag_redraw_all()


def _tag_redraw_all():
    try:
        wm = bpy.context.window_manager
        for win in wm.windows:
            for area in win.screen.areas:
                area.tag_redraw()
    except Exception:
        pass


def _tag_redraw():
    try:
        wm = bpy.context.window_manager
        for win in wm.windows:
            for area in win.screen.areas:
                area.tag_redraw()
    except Exception:
        pass


def _release():
    """还原遮罩与选区。"""
    global _MANAGED
    m = _MANAGED
    _MANAGED = None
    if m is None:
        return
    try:
        mesh = m.mesh
        if mesh is None:
            return
        mesh.use_paint_mask = m.prev_mask
        if m.prev_sel is not None and len(mesh.polygons) == len(m.prev_sel):
            mesh.polygons.foreach_set("select", m.prev_sel)
        _tag_redraw()
    except Exception:
        pass


def _apply_faces(obj, faces):
    """只选中 faces 这些面并打开遮罩。"""
    global _MANAGED
    if _MANAGED is None or _MANAGED.obj != obj or _MANAGED.mesh != obj.data:
        _release()
        _MANAGED = _Managed(obj)
    m = _MANAGED
    mesh = m.mesh
    n = len(mesh.polygons)
    sel = np.zeros(n, dtype=np.bool_)
    idx = np.fromiter((f for f in faces if 0 <= f < n), dtype=np.int64)
    if idx.size:
        sel[idx] = True
    mesh.polygons.foreach_set("select", sel)
    if not mesh.use_paint_mask:
        mesh.use_paint_mask = True
    _tag_redraw()
    return int(idx.size)


def _pen_client_pos(state, hwnd):
    """笔尖/光标在客户区的位置（物理像素）。笔消息新鲜就用笔的，否则读光标。"""
    now = time.perf_counter()
    if (state.pen_x is not None and state.pen_y is not None
            and state.pen_hwnd == hwnd and now - state.pen_t < 1.0):
        return state.pen_x, state.pen_y
    cx, cy = win_touch._cursor_client(hwnd)
    if cx is None:
        return None
    return float(cx), float(cy)


def _begin_stroke(obj, client_pos):
    """落笔瞬间：用笔刷圆圈检测落笔附近那一小组面，设为选区遮罩。

    client_pos 是按下那一刻的客户区物理像素 (x, y)——必须在放行落笔消息之前调用。
    """
    state = win_touch.STATE
    if state is None or client_pos is None:
        return False
    win = _main_window()
    if win is None:
        return False
    hwnd = win_touch.main_hwnd()
    if not hwnd:
        return False
    pos = client_pos
    cw, ch = win_touch.client_size_of(hwnd)
    if cw <= 1 or ch <= 1:
        return False
    ux = (pos[0] / cw) * win.width
    uy = (1.0 - pos[1] / ch) * win.height
    hit = _view3d_region_at(win, ux, uy)
    if hit is None:
        return False
    area, region = hit
    rv3d = area.spaces.active.region_3d
    if rv3d is None:
        return False

    from bpy_extras.view3d_utils import (region_2d_to_origin_3d,
                                         region_2d_to_vector_3d)

    cx = ux - region.x
    cy = uy - region.y
    origin = region_2d_to_origin_3d(region, rv3d, (cx, cy))
    direction = region_2d_to_vector_3d(region, rv3d, (cx, cy))
    if origin is None or direction is None:
        return False
    try:
        inv_mw = obj.matrix_world.inverted()
    except Exception:
        return False
    center_w, center_face = _ray_local(obj, inv_mw, origin, direction)
    if center_face < 0 or center_w is None:
        return False

    radius_px = _brush_radius_px()
    wpp = _world_per_pixel(rv3d, region, center_w)
    if wpp is None or wpp <= 0.0:
        return False
    radius_w = radius_px * wpp
    depth_tol = radius_w * _DEPTH_SLACK

    # 以落笔点为圆心，把笔刷圆圈铺成网格逐点发射线；
    # 只收离落笔点 3D 距离在 depth_tol 内的命中面
    spacing = max(_MIN_SPACING,
                  math.sqrt(math.pi * radius_px * radius_px / _SAMPLES))
    k = int(radius_px / spacing) + 1
    r2 = radius_px * radius_px
    faces = {center_face}
    for iy in range(-k, k + 1):
        oy = iy * spacing
        for ix in range(-k, k + 1):
            ox = ix * spacing
            if ox * ox + oy * oy > r2:
                continue
            o = region_2d_to_origin_3d(region, rv3d, (cx + ox, cy + oy))
            d = region_2d_to_vector_3d(region, rv3d, (cx + ox, cy + oy))
            if o is None or d is None:
                continue
            q, face = _ray_local(obj, inv_mw, o, d)
            if face < 0 or q is None:
                continue
            if (q - center_w).length <= depth_tol:
                faces.add(face)

    count = _apply_faces(obj, faces)
    _tag_redraw()
    _log.info("落笔锁定 obj=%s 笔刷=%.1fpx 世界半径=%.4f 命中面=%d 中心面=%d",
              obj.name, radius_px, radius_w, count, center_face)
    return True


def tick():
    """由插件 timer 每帧调用。落笔消息先暂扣，设好遮罩后才放行给 Blender。"""
    global _STROKE_ACTIVE
    try:
        state = win_touch.STATE
        obj = _active_mesh_object()
        enabled = bool(SETTINGS.enabled and obj is not None)
        if state is not None:
            state.paint_lock_defer = enabled
            # 有暂扣的落笔：先在落笔位置把遮罩设好，再把按下/抬起消息交给 Blender。
            # 顺序不能反：笔画开始后再改网格选区会让投影绘制的缓存失效（崩溃），
            # 而且笔画第一下就已经画到远处面上了。
            if getattr(state, "deferred_down", None) is not None:
                down, up, pos = win_touch.take_deferred()
                if enabled and pos is not None:
                    _begin_stroke(obj, pos)
                _STROKE_ACTIVE = True
                win_touch.replay_deferred(down, up)
                return
        if not enabled:
            if _MANAGED is not None:
                _release()
            _STROKE_ACTIVE = False
            return
        contact = bool(getattr(state, "pen_contact", False)) or \
            win_touch.left_button_down()
        if contact:
            if not _STROKE_ACTIVE:
                _STROKE_ACTIVE = True
                win = _main_window()
                hwnd = win_touch.main_hwnd() if win is not None else None
                if hwnd:
                    _begin_stroke(obj, _pen_client_pos(state, hwnd))
            return
        # 抬笔：还原原遮罩/选区，等下一笔再重新检测
        if _STROKE_ACTIVE:
            _STROKE_ACTIVE = False
            _release()
    except Exception:
        try:
            _log.exception("paint_lock tick 异常")
        except Exception:
            pass


def release():
    global _STROKE_ACTIVE
    _STROKE_ACTIVE = False
    _release()
    _restore_overlays()