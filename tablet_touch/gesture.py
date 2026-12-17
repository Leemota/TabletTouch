"""手势状态机 + 视口变换数学。

只做一件事：把「当前有几个触点、质心怎么动、双指距离怎么变」翻译成
3D 视图的 view_location / view_distance / view_rotation 增量。
不注册任何键位、不抢任何操作符，所以鼠标和笔的原有行为完全不受影响。

手势约定（用户确认过）：
    1 指拖动 -> 平移视图
    2 指开合（捏合/张开） -> 缩放
    2 指一起滑 -> 环绕旋转（原来的三指手势已取消）

双指同时承担缩放和旋转，靠「指头是在开合还是在平移」判定：
    * 双指距离变化（开合）明显大于质心位移 -> ZOOM
    * 质心位移明显大于双指距离变化 -> ORBIT
判定用的是相对起手位置的**净值**（抖动会自己抵消），所以 3~8 px 就能定，
判定前那点位移在判定当帧一次补上，起手不拖沓；判完若发现方向反了，
允许以当前帧为新基准改判一次。三指及以上不参与手势，交给 Windows 处理。
"""

import logging
import math
import os
import tempfile
import time

import bpy
from mathutils import Matrix, Vector

from . import panel, win_touch

_log = logging.getLogger(__name__.split(".")[0])


# --------------------------------------------------------------- 参数（由插件偏好覆盖）
class Settings:
    enabled = True
    pan_speed = 1.0
    zoom_speed = 1.0
    rotate_speed = 1.0     # rad / px（双指滑动）
    palm_size = 0
    min_move = 0.4         # UI px，小于它视为抖动
    two_lock = 8.0         # UI px：双指净位移攒到这么多就判定缩放 / 旋转
    restore_selection = True  # 拖动结束后还原选中状态（手指按下等于一次原生点击）
    tap_move = 6.0         # UI px：位移小于它算点击
    sidebar_gestures = True   # 侧栏那一条也认多指手势（单指仍是点击面板）
    sidebar_single = False    # 侧栏单指也平移（会连带上拾色器拖动，默认关）


SETTINGS = Settings()


# --------------------------------------------------------------------- 工具
def _ui_window():
    """取面积最大的窗口当主窗口（偏好设置那种小窗被排除）。"""
    wm = bpy.context.window_manager
    wins = list(wm.windows) if wm else []
    if not wins:
        return None
    return max(wins, key=lambda w: w.width * w.height)


def _contacts_to_window_ui(contacts, client_size):
    """客户区物理像素 -> 窗口 UI 坐标（左下原点），返回 [(ui_x, ui_y, size)]。"""
    win = _ui_window()
    if not win:
        return []
    cw, ch = client_size
    if cw <= 0 or ch <= 0:
        return []
    out = []
    for c in contacts.values():
        fx = c["x"] / cw
        fy = 1.0 - (c["y"] / ch)
        out.append((fx * win.width, fy * win.height, c["size"]))
    return out


def _find_view3d(ui_x, ui_y):
    win = _ui_window()
    if not win or not win.screen:
        return None
    for area in win.screen.areas:
        if area.type != 'VIEW_3D':
            continue
        if (area.x <= ui_x <= area.x + area.width
                and area.y <= ui_y <= area.y + area.height):
            region = next((r for r in area.regions if r.type == 'WINDOW'), None)
            if region is not None:
                return area, region
    return None


def _centroid_spread(points):
    n = len(points)
    cx = sum(p[0] for p in points) / n
    cy = sum(p[1] for p in points) / n
    if n < 2:
        return (cx, cy), 0.0
    spread = sum(math.hypot(p[0] - cx, p[1] - cy) for p in points) / n
    return (cx, cy), spread


# ------------------------------------------------------------- 视口变换数学
def apply_pan(rv3d, region, dx, dy):
    """dx/dy 为 UI 像素位移（dy 向上为正）：手指往哪拖，画面往哪跟。"""
    dx *= SETTINGS.pan_speed
    dy *= SETTINGS.pan_speed
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return
    try:
        mat = rv3d.view_matrix.inverted()
        right = mat.col[0].to_3d().normalized()
        up = mat.col[1].to_3d().normalized()
        loc = rv3d.view_location.copy()
        pm = rv3d.perspective_matrix.copy()

        def _ndc(p):
            v = pm @ p.to_4d()
            if abs(v.w) < 1e-9:
                return None
            return Vector((v.x / v.w, v.y / v.w))

        n0 = _ndc(loc)
        n1 = _ndc(loc + right)
        n2 = _ndc(loc + up)
        if n0 is None or n1 is None or n2 is None:
            return
        # 每个世界单位对应多少像素
        px_per_unit_x = (n1.x - n0.x) * region.width * 0.5
        px_per_unit_y = (n2.y - n0.y) * region.height * 0.5
        if abs(px_per_unit_x) < 1e-9 or abs(px_per_unit_y) < 1e-9:
            return
        delta = right * (dx / px_per_unit_x) + up * (dy / px_per_unit_y)
        rv3d.view_location = loc - delta
    except Exception:
        pass


def apply_zoom(rv3d, ratio):
    """ratio > 1 = 放大（双指张开）。透视和正交都用 view_distance 控制缩放。"""
    if ratio <= 0.0:
        return
    ratio = 1.0 + (ratio - 1.0) * SETTINGS.zoom_speed
    if abs(ratio - 1.0) < 1e-5:
        return
    try:
        rv3d.view_distance = max(rv3d.view_distance / ratio, 0.001)
    except Exception:
        pass


def apply_orbit(rv3d, dx, dy):
    """dx/dy 为 UI 像素位移：双指一起滑 = 转桌式环绕。

    俯仰会被夹住，不让镜头翻过极点：一直往上/往下拖时，越过正上方（或正下方）
    的瞬间画面会整个倒过来，看起来就是视角"乱跳"。留一点余量（相机 up 的 z
    分量不低于 _ORBIT_UP_MIN），视觉效果和 Blender 自带的转桌环绕一致。
    """
    dx *= SETTINGS.rotate_speed
    dy *= SETTINGS.rotate_speed
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return
    try:
        R = rv3d.view_rotation.to_matrix()
        right = (R @ Vector((1.0, 0.0, 0.0))).normalized()
        rz = Matrix.Rotation(-dx, 3, 'Z')
        rot = rz @ Matrix.Rotation(dy, 3, right) @ R
        up_old = R @ Vector((0.0, 1.0, 0.0))
        up_new = rot @ Vector((0.0, 1.0, 0.0))
        # 只有"本来朝上、这一下要翻过去"才夹；已经倒置的视角不干预
        if up_old.z > _ORBIT_UP_MIN and up_new.z < _ORBIT_UP_MIN:
            lo, hi = 0.0, 1.0
            for _ in range(12):
                mid = (lo + hi) * 0.5
                r_mid = rz @ Matrix.Rotation(dy * mid, 3, right) @ R
                if (r_mid @ Vector((0.0, 1.0, 0.0))).z >= _ORBIT_UP_MIN:
                    lo = mid
                else:
                    hi = mid
            rot = rz @ Matrix.Rotation(dy * lo, 3, right) @ R
        rv3d.view_rotation = rot.to_quaternion()
    except Exception:
        pass


_ORBIT_UP_MIN = 0.02     # 俯仰极限：相机 up 的 z 分量下限（≈ 离正上方 1.1°）
_ORBIT_MAX_STEP = 120.0  # UI px：单帧质心跳变超过它视为触点异常，重新对基准而不是硬转


# ---------------------------------------------------------------- 会话状态机
class _Session:
    __slots__ = ("mode", "peak", "ignored", "last_c", "last_spread",
                 "area_rect", "t0", "frames", "start_c", "travel", "sel_before",
                 "base_c", "base_spread", "fixed", "last_ids", "stale")

    def __init__(self):
        self.reset()

    def reset(self):
        self.mode = None          # 'PAN' / 'TWO'(待判定) / 'ZOOM' / 'ORBIT' / 'MULTI'
        self.peak = 0
        self.ignored = False      # 起点不在 3D 视图：整段忽略
        self.last_c = None
        self.last_spread = 0.0
        self.area_rect = None
        self.t0 = 0.0
        self.frames = 0
        self.start_c = (0.0, 0.0)
        self.travel = 0.0
        self.sel_before = None    # 手势开始前的选中集合，用来还原
        self.base_c = (0.0, 0.0)  # 判定基准：双指起手时的质心
        self.base_spread = 0.0    # 判定基准：双指起手时的距离（也是缩放比值的分母）
        self.fixed = False        # 判定已经修正过一次（不再来回改）
        self.last_ids = None      # 上一帧参与运算的触点 id 集合
        self.stale = False        # 双指期间掉过手指：等凑齐后重新对基准


SESSION = _Session()
STATS = {"sessions": 0, "pan": 0, "zoom": 0, "orbit": 0, "ignored": 0, "restored": 0}


def _mode_for_count(n):
    """触点数量 -> 模式：1 指平移，2 指待判定，3 指及以上不接。"""
    if n <= 1:
        return 'PAN'
    if n == 2:
        return 'TWO'
    return 'MULTI'


def _two_distance(c, spread):
    """相对起手基准的**净值**：质心走了多远、双指距离变了多少（UI px）。

    用净值而不是"每帧位移取绝对值再累加"：手指停着也在抖，累加会把抖动
    全算成动作（实测滑动和开合能攒成 14.2 对 14.0，根本分不开）；净值里
    抖动自己抵消掉，所以几像素就够判定，起手不用再干等。
    """
    mv = math.hypot(c[0] - SESSION.base_c[0], c[1] - SESSION.base_c[1])
    sv = abs(spread - SESSION.base_spread)
    return mv, sv


def _decide_two_finger(mv, sv):
    """双指方向判定：返回 'ZOOM' / 'ORBIT'，还看不出就返回 None。

    开合明显大于位移 -> 缩放；位移明显大于开合 -> 环绕。
    一边压过另一边两倍就早定（几像素即可），否则到 two_lock 再按大小定。
    """
    lock = SETTINGS.two_lock
    fast = lock * 0.4
    if sv >= fast and sv > mv * 2.0:
        return 'ZOOM'
    if mv >= fast and mv > sv * 2.0:
        return 'ORBIT'
    if max(mv, sv) >= lock:
        return 'ZOOM' if sv > mv else 'ORBIT'
    return None


def _switch_two(mode, c, spread, why):
    """中途改判：以当前这一帧为新基准，继续往新方向走（整段只许改一次）。"""
    SESSION.mode = mode
    SESSION.base_c = (c[0], c[1])
    SESSION.base_spread = spread
    SESSION.last_c = c
    SESSION.last_spread = spread
    SESSION.fixed = True
    _log.info("双指改判=%s（%s）", mode, why)


def _reaquire(points, ids=None):
    """换基准：质心/距离重新取，判定基准也换到当前帧。"""
    c, spread = _centroid_spread(points)
    SESSION.last_c = c
    SESSION.last_spread = spread
    SESSION.base_c = (c[0], c[1])
    SESSION.base_spread = spread
    SESSION.fixed = False
    SESSION.last_ids = ids
    SESSION.stale = False


def _area_from_rect(rect):
    win = _ui_window()
    if not win or not rect or not win.screen:
        return None
    for area in win.screen.areas:
        if (area.x, area.y, area.width, area.height) == rect and area.type == 'VIEW_3D':
            region = next((r for r in area.regions if r.type == 'WINDOW'), None)
            if region is not None:
                return area, region
    return None


_RECT_CACHE = {"sig": None, "t": 0.0}
_RECT_EVERY = 0.1      # 秒：布局没变时最多 10Hz 重算，别拿 EnumWindows 占满 CPU


def _layout_sig(win):
    try:
        areas = tuple((a.type, int(a.x), int(a.y), int(a.width), int(a.height))
                      for a in win.screen.areas)
        return (int(win.width), int(win.height), areas)
    except Exception:
        return None


def _update_own_rects():
    """把「主窗口里 3D 画布」的位置实时换算给钩子。

    规则：
    * 只认主窗口（面积最大的那个）。Blender 的弹出菜单、对话框、渲染预览都是
      独立窗口，天然拿不到正矩形 —— 触摸照常点击，不会因为盖在视口上被吞掉。
    * 正矩形 = 3D 区域里的 WINDOW 区域；排除矩形 = 同一个区域里的侧栏(T/N 面板)、
      工具栏、标题栏 —— 按在 N 面板上不会变成转视角。
    * 布局没变就复用上次结果（10Hz 上限），切工作区、分屏、最大化会立刻跟上。
    """
    state = win_touch.STATE
    if state is None:
        return
    win = _ui_window()
    now = time.perf_counter()
    sig = _layout_sig(win)
    if sig is not None and sig == _RECT_CACHE["sig"] and now - _RECT_CACHE["t"] < _RECT_EVERY:
        return
    hwnd = win_touch.main_hwnd()
    rects = {}
    if win is not None and win.screen and hwnd:
        cw, ch = win_touch.client_size_of(hwnd)
        if cw > 1 and ch > 1:
            state.client_size = (cw, ch)
            sx = cw / max(int(win.width), 1)
            sy = ch / max(int(win.height), 1)
            pos, neg, side = [], [], []
            for area in win.screen.areas:
                if area.type != 'VIEW_3D':
                    continue
                for r in area.regions:
                    x0 = r.x * sx
                    x1 = (r.x + r.width) * sx
                    y0 = ch - (r.y + r.height) * sy
                    y1 = ch - r.y * sy
                    if r.type == 'WINDOW':
                        pos.append((x0, y0, x1, y1))
                    else:
                        neg.append((x0, y0, x1, y1))
                        if r.type == 'UI':
                            side.append((x0, y0, x1, y1))
            if pos:
                # 弹出菜单/对话框若真是独立窗口，把它们盖住的区域排除掉
                neg.extend(win_touch.overlay_rects(hwnd))
                rects[hwnd] = (pos, neg, side)
    if rects != state.own_rects:
        pos, neg, side = rects.get(hwnd, ((), (), ()))
        _log.info("画布矩形更新 hwnd=0x%X 正=%s 排除=%s 侧栏=%s", hwnd or 0,
                  [tuple(round(v) for v in r) for r in pos],
                  [tuple(round(v) for v in r) for r in neg],
                  [tuple(round(v) for v in r) for r in side])
    state.own_rects = rects
    _RECT_CACHE["sig"] = sig
    _RECT_CACHE["t"] = now


def _srgb_to_linear(c):
    c = min(1.0, max(0.0, c))
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _area_name_at(px, py, cw, ch):
    """客户区像素点落在哪个编辑器里（诊断用：看出坐标是不是跑偏了）。"""
    win = _ui_window()
    if win is None or not win.screen:
        return "?"
    try:
        sx = cw / max(int(win.width), 1)
        sy = ch / max(int(win.height), 1)
        ux = px / sx
        uy = int(win.height) - py / sy
    except Exception:
        return "?"
    for area in win.screen.areas:
        if area.x <= ux <= area.x + area.width and area.y <= uy <= area.y + area.height:
            return f"{area.type}@({area.x},{area.y},{area.width}x{area.height})"
    return "none"


def _screen_pixel_rgb(sx, sy):
    """屏幕上一个像素的颜色（sRGB 0..1），失败返回 None。走 win_touch 的 1×1 BitBlt。"""
    return win_touch.screen_pixel(sx, sy)


def _grab_screen_rgb(px, py):
    """把客户区像素 (px, py)（y 向下）处的屏幕颜色读成线性 RGB。

    做法：Blender 自己的整窗截屏（GPU 内容也能拿到，PrintWindow 那条路是黑的），
    再按客户区尺寸映射到截图的像素上。返回 (r, g, b) 或 None。
    """
    state = win_touch.STATE
    win = _ui_window()
    hwnd = win_touch.main_hwnd()
    if state is None or win is None:
        return None
    # 客户区尺寸现测：缓存的 state.client_size 可能是改窗口大小之前的
    cw, ch = (0, 0)
    if hwnd:
        cw, ch = win_touch.client_size_of(hwnd)
    if cw <= 1 or ch <= 1:
        cw, ch = state.client_size or (0, 0)
    if cw <= 1 or ch <= 1:
        return None
    path = os.path.join(tempfile.gettempdir(), "tablet_touch_pick.png")
    try:
        with bpy.context.temp_override(window=win):
            bpy.ops.screen.screenshot(filepath=path)
    except Exception:
        _log.exception("取色：截屏失败")
        return None
    img = None
    try:
        img = bpy.data.images.load(path, check_existing=False)
        w, h = img.size
        if not w or not h:
            return None
        ix = int(round(float(px) * w / float(cw)))
        iy = int(round(float(py) * h / float(ch)))     # 从窗口顶端往下数
        ix = max(0, min(w - 1, ix))
        iy = max(0, min(h - 1, iy))
        i = ((h - 1 - iy) * w + ix) * 4                # pixels 第 0 行在底部
        # 直接切 4 个通道比 foreach_get 整张图快十倍（这张图有一千多万个 float）
        rgba = [float(v) for v in img.pixels[i:i + 4]]
        _log.info("取色明细 client=%dx%d img=%dx%d pt=(%d,%d) idx=(%d,%d) "
                  "srgb8=(%d,%d,%d) area=%s", cw, ch, w, h, px, py, ix, iy,
                  round(rgba[0] * 255), round(rgba[1] * 255), round(rgba[2] * 255),
                  _area_name_at(px, py, cw, ch))
        if state.debug:
            # 留着这张图，出问题时可以直接看截到的是什么
            try:
                keep = os.path.join(tempfile.gettempdir(), "tablet_touch_last_pick.png")
                with open(path, "rb") as src, open(keep, "wb") as dst:
                    dst.write(src.read())
            except Exception:
                pass
        return tuple(_srgb_to_linear(v) for v in rgba[:3])
    except Exception:
        _log.exception("取色：读像素失败")
        return None
    finally:
        if img is not None:
            try:
                bpy.data.images.remove(img)
            except Exception:
                pass
        try:
            os.remove(path)
        except Exception:
            pass


def _consume_pen_pick():
    """笔杆键按住 + 笔尖点屏后，取那个点的颜色写进前景/背景色。

    优先走屏幕 DC 单像素（~1 ms），笔尖还没抬起颜色就已经换好了；
    读不到才退回整窗截屏（~110 ms）。
    """
    state = win_touch.STATE
    if state is None:
        return
    pick = state.pen_pick
    if not pick:
        return
    state.pen_pick = None
    px, py, sx, sy, t = pick
    if time.perf_counter() - t > 1.5:
        return
    srgb = _screen_pixel_rgb(sx, sy)
    how = "屏幕DC"
    if srgb is None:
        srgb = _grab_screen_rgb(px, py)
        how = "截屏"
    if srgb is None:
        _log.info("笔取色失败 xy=(%.0f, %.0f)", px, py)
        return
    rgb = tuple(_srgb_to_linear(v) for v in srgb)
    slot = panel.apply_picked_color(rgb)
    _log.info("笔取色 xy=(%.0f, %.0f) 屏幕=(%s,%s) 方式=%s -> %s "
              "srgb8=(%d,%d,%d) 用时=%.0fms",
              px, py, sx, sy, how, slot,
              round(srgb[0] * 255), round(srgb[1] * 255), round(srgb[2] * 255),
              (time.perf_counter() - t) * 1000.0)


def tick():
    """由插件 timer 每帧调用。"""
    if not SETTINGS.enabled or win_touch.STATE is None:
        return
    _consume_pen_pick()
    win_touch.expire_contacts()
    _update_own_rects()
    state = win_touch.STATE
    # 只有落在 3D 视图里的触点算手势；按在面板/工具栏上的手指不参与计数
    snap = state.snapshot()
    contacts = {k: v for k, v in snap.items() if v.get("own")}
    n = len(contacts)
    if SETTINGS.sidebar_gestures and n < 2:
        side = {k: v for k, v in snap.items() if v.get("side") and not v.get("own")}
        if side:
            if SETTINGS.sidebar_single:
                for key in side:
                    if len(contacts) >= 2:
                        break
                    contacts[key] = side[key]
            elif n + len(side) >= 2:
                # 手势最多认两根：侧栏只补一根，多出来的手指留给控件
                key = next(iter(side))
                contacts[key] = side[key]
            n = len(contacts)

    if n == 0:
        if SESSION.mode is not None:
            STATS["sessions"] += 1
            _log.info("手势结束 模式=%s 帧=%d 时长=%.2fs 位移=%.1f 进度 pan=%d zoom=%d orbit=%d",
                      SESSION.mode, SESSION.frames,
                      time.perf_counter() - SESSION.t0, SESSION.travel,
                      STATS["pan"], STATS["zoom"], STATS["orbit"])
            _after_session()
        # 手一离开就把状态清干净：ignored 是"这一段触摸别管"的标记，
        # 只在同一次按键里有效，不清会把后面所有手势都锁死（以前就是这样）。
        SESSION.reset()
        return

    points = _contacts_to_window_ui(contacts, state.client_size)
    if not points:
        return
    # 参与这一帧运算的触点 id：中途换手指/掉指再落回时，id 集合会变，
    # 必须重新对基准，不能把新质心直接减去旧的 last_c（那一下就是视角猛跳）
    ids = tuple(sorted(contacts.keys()))

    if SESSION.mode is None:
        if SESSION.ignored:
            return
        if n >= 3:
            # 三指手势已取消：三指及以上完全不接，原样交给 Windows / Blender
            SESSION.ignored = True
            STATS["ignored"] += 1
            _log.info("忽略手势：只认单指/双指，收到 %d 指", n)
            return
        target = _find_view3d(points[0][0], points[0][1])
        if target is None:
            SESSION.ignored = True
            STATS["ignored"] += 1
            _log.info("忽略手势：起点不在 3D 视图 (%.0f, %.0f) 触点=%d",
                      points[0][0], points[0][1], n)
            return
        area, region = target
        SESSION.area_rect = (area.x, area.y, area.width, area.height)
        SESSION.peak = n
        SESSION.mode = _mode_for_count(n)
        SESSION.sel_before = _snapshot_selection()
        _log.info("手势开始 触点=%d 模式=%s 位置=(%.0f, %.0f) 面积=%s",
                  n, SESSION.mode, points[0][0], points[0][1],
                  [round(p[2]) for p in points])
        _reaquire(points, ids)
        SESSION.t0 = time.perf_counter()
        SESSION.frames = 0
        SESSION.start_c = (points[0][0], points[0][1])
        SESSION.travel = 0.0
        return

    if n > SESSION.peak:
        # 手指变多：模式跟着触点数量走，基准整个换掉，不在中途硬接原来的模式
        SESSION.peak = n
        SESSION.mode = _mode_for_count(n)
        _log.info("触点数升到 %d，模式=%s", n, SESSION.mode)
        _reaquire(points, ids)
        return

    if SESSION.mode == 'MULTI':
        # 三指及以上期间一律不动视图；正好回到两指才重新判定一次
        SESSION.last_c, SESSION.last_spread = _centroid_spread(points)
        if n == 2:
            SESSION.mode = 'TWO'
            _log.info("触点降到 2，重新判定双指动作")
            _reaquire(points, ids)
        return

    # 峰值模式下，指头数量不够就原地暂停，不动视图。
    # 注意不能拿剩下的那一根手指的位置去更新 last_c：等第二根手指再落下时，
    # 双指质心与单指位置天然差着半个指距，一减就是几十像素的假位移，
    # 直接表现为"双指旋转时视野突然乱跳"。
    need = {'PAN': 1, 'TWO': 2, 'ZOOM': 2, 'ORBIT': 2}[SESSION.mode]
    c, spread = _centroid_spread(points)

    if n < need:
        SESSION.stale = True
        return

    tgt = _area_from_rect(SESSION.area_rect)
    if tgt is None:
        SESSION.reset()
        return
    area, region = tgt
    rv3d = area.spaces.active.region_3d
    if rv3d is None:
        return

    if SESSION.last_c is None or SESSION.stale or (
            SESSION.last_ids is not None and ids != SESSION.last_ids):
        # 掉指后重新凑齐 / 中途换了一根手指：这一帧只重新对基准，不产生位移
        SESSION.last_c = c
        SESSION.last_spread = spread
        if SESSION.mode in ('TWO', 'ZOOM', 'ORBIT'):
            SESSION.base_c = (c[0], c[1])
            SESSION.base_spread = spread
        SESSION.last_ids = ids
        SESSION.stale = False
        return

    dx = c[0] - SESSION.last_c[0]
    dy = c[1] - SESSION.last_c[1]
    SESSION.frames += 1
    dirty = False

    if SESSION.mode == 'TWO':
        # 双指待判定：只用相对起手基准的净值判方向，抖动会自己抵消，
        # 所以几像素就能定，不用再把手指按住干等
        SESSION.last_c = c
        SESSION.last_spread = spread
        SESSION.last_ids = ids
        mv, sv = _two_distance(c, spread)
        decided = _decide_two_finger(mv, sv)
        if decided is None:
            return
        SESSION.mode = decided
        _log.info("双指判定=%s 滑动=%.1f 开合=%.1f 帧=%d",
                  SESSION.mode, mv, sv, SESSION.frames)
        if SESSION.mode == 'ORBIT':
            odx = c[0] - SESSION.base_c[0]
            ody = c[1] - SESSION.base_c[1]
            if abs(odx) >= 1e-6 or abs(ody) >= 1e-6:
                apply_orbit(rv3d, odx, ody)      # 判定前那段净值一次补上
                STATS["orbit"] += 1
                dirty = True
        elif SESSION.base_spread > 1.0 and spread > 1.0:
            apply_zoom(rv3d, spread / SESSION.base_spread)
            STATS["zoom"] += 1
            dirty = True
        if dirty:
            win_touch.STATE.dragging = True
            try:
                area.tag_redraw()
            except Exception:
                pass
        return

    # 判定后整段锁定，但允许"判错了"时改一次：真正的开合/真正的滑动各有特征，
    # 用净值一比就能认出来，改判后以当前帧为新基准继续，不会来回跳
    if not SESSION.fixed and SESSION.mode in ('ZOOM', 'ORBIT'):
        mv, sv = _two_distance(c, spread)
        if (SESSION.mode == 'ORBIT' and sv > SETTINGS.two_lock and sv > mv):
            _switch_two('ZOOM', c, spread, f"开合={sv:.1f} 滑动={mv:.1f}")
            return
        if (SESSION.mode == 'ZOOM' and mv > SETTINGS.two_lock and mv > sv):
            _switch_two('ORBIT', c, spread, f"滑动={mv:.1f} 开合={sv:.1f}")
            return

    if SESSION.mode == 'PAN':
        if abs(dx) >= SETTINGS.min_move or abs(dy) >= SETTINGS.min_move:
            SESSION.travel += math.hypot(dx, dy)
            apply_pan(rv3d, region, dx, dy)
            STATS["pan"] += 1
            dirty = True
            if SESSION.travel > SETTINGS.tap_move:
                win_touch.STATE.dragging = True
    elif SESSION.mode == 'ZOOM':
        if SESSION.last_spread > 1.0 and spread > 1.0:
            ratio = spread / SESSION.last_spread
            if ratio > 3.0 or ratio < 1.0 / 3.0:
                # 单帧距离翻几倍：触点异常（掉点/跳点），重新对基准
                _log.info("缩放跳变已忽略 ratio=%.2f", ratio)
                SESSION.last_c, SESSION.last_spread = c, spread
                SESSION.base_c, SESSION.base_spread = (c[0], c[1]), spread
                SESSION.last_ids = ids
                return
            if abs(ratio - 1.0) > 1e-5:
                apply_zoom(rv3d, ratio)
                STATS["zoom"] += 1
                dirty = True
                win_touch.STATE.dragging = True
    else:
        if abs(dx) >= SETTINGS.min_move or abs(dy) >= SETTINGS.min_move:
            if math.hypot(dx, dy) > _ORBIT_MAX_STEP:
                # 单帧质心跳这么远不可能是手指真的滑出来的：多半是掉点/跳点，
                # 这一帧不转，直接把基准挪到当前位置，避免视角猛地甩一下
                _log.info("旋转跳变已忽略 dx=%.1f dy=%.1f", dx, dy)
                SESSION.last_c, SESSION.last_spread = c, spread
                SESSION.base_c, SESSION.base_spread = (c[0], c[1]), spread
                SESSION.last_ids = ids
                return
            apply_orbit(rv3d, dx, dy)
            STATS["orbit"] += 1
            dirty = True
            win_touch.STATE.dragging = True

    if dirty:
        # 视角是我们从 timer 里改的，必须主动要求重画，否则跟手感会很差
        try:
            area.tag_redraw()
        except Exception:
            pass

    SESSION.last_c = c
    SESSION.last_spread = spread
    SESSION.last_ids = ids


def _snapshot_selection():
    """记下手势开始前的选中状态，拖动结束后用来还原。"""
    try:
        objs = list(bpy.context.selected_objects)
        active = bpy.context.view_layer.objects.active
        return ([o.name for o in objs], active.name if active else None)
    except Exception:
        return None


def _restore_selection(snap):
    """把选中状态还原回手势开始前的样子。

    为什么需要它：手指按下会被 Windows 提升成一次真实左键（这是我们想要
    的——弹出菜单、按钮、gizmo 全靠它才点得到），所以一次拖动结束时 Blender
    也会当成"点了一下"。这里把那次点选的结果撤回，拖动就只改视角、不改选择。
    """
    if not snap:
        return
    names, active = snap
    try:
        view_layer = bpy.context.view_layer
        scene_objs = bpy.data.objects
        for name in names:
            ob = scene_objs.get(name)
            if ob is not None and not ob.select_get():
                ob.select_set(True)
        for ob in bpy.context.selected_objects:
            if ob.name not in names:
                ob.select_set(False)
        act = scene_objs.get(active) if active else None
        if act is not None and act.select_get():
            view_layer.objects.active = act
        STATS["restored"] += 1
    except Exception as exc:
        _log.warning("还原选中失败：%r", exc)


def _after_session():
    """一段手势结束后的收尾：拖动过就还原选择，轻点则什么都不做（原生点击已生效）。"""
    if SESSION.peak == 1 and SESSION.travel <= SETTINGS.tap_move:
        return                      # 轻点：Windows 送的点击就是最终结果
    if SETTINGS.restore_selection:
        _restore_selection(SESSION.sel_before)


def reset():
    SESSION.reset()
    if win_touch.STATE is not None:
        win_touch.STATE.contacts.clear()