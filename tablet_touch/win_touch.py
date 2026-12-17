"""Windows WM_TOUCH 触点采集层。

思路：Blender（GHOST）自己调用了 RegisterTouchWindow，但从不解析 WM_TOUCH，
所以触摸点在我们这里是「看得见、没人处理」的。本模块把 GHOST 的窗口过程换成
我们自己的，只截 WM_TOUCH（以及由触摸"提升"出来的假鼠标消息），其余消息原样
透传回去，因此不影响鼠标、笔和键盘。

关键约束：
* 回调运行在 Blender 主线程的消息循环里（C 栈内），里面**绝对不能**调 bpy，
  只往一个普通的 dict/list 里写数据，由 timer 侧读取。
* 回调里任何异常都必须吞掉，否则会顺着消息循环把 Blender 带走。
"""

import ctypes
import ctypes.wintypes as wintypes
import os
import sys
import time
import logging

IS_WINDOWS = os.name == "nt"
log = logging.getLogger(__name__)

# ---------------------------------------------------------------- constants --
WM_TOUCH = 0x0240
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MOUSEHWHEEL = 0x020E
# 指针消息（Windows 8+，触屏/笔可能走这条路，而不是被提升成鼠标）
WM_POINTERUPDATE = 0x0245
WM_POINTERDOWN = 0x0246
WM_POINTERUP = 0x0247
WM_POINTERENTER = 0x0249
WM_POINTERLEAVE = 0x024A
PT_TOUCH = 0x00000002       # GetPointerType：手指
PT_PEN = 0x00000003         # GetPointerType：笔
# 笔的杆键（侧键）：POINTER_PEN_INFO.penFlags 里的 PEN_FLAG_BARREL
PEN_FLAG_BARREL = 0x00000001
PEN_FLAG_INVERTED = 0x00000002   # 实测这台机器的杆键报在这一位上
PEN_FLAG_ERASER = 0x00000004
# 指针状态标志里"非主键"的那几位（有的笔把它们当第二/三/四键报）
POINTER_FLAG_SECONDBUTTON = 0x00020000
POINTER_FLAG_THIRDBUTTON = 0x00040000
POINTER_FLAG_FOURTHBUTTON = 0x00080000
POINTER_FLAG_INCONTACT = 0x00000004     # 笔尖/手指正贴着屏幕
WM_ACTIVATE = 0x0006
WM_KILLFOCUS = 0x0008
WM_CANCELMODE = 0x001F
WM_DESTROY = 0x0002

GWLP_WNDPROC = -4
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020   # 点击穿透
WS_EX_NOACTIVATE = 0x08000000    # 不抢焦点（浮层/状态窗）

TOUCHEVENTF_MOVE = 0x0001
TOUCHEVENTF_DOWN = 0x0002
TOUCHEVENTF_UP = 0x0004
TOUCHEVENTF_INRANGE = 0x0008
TOUCHEVENTF_PRIMARY = 0x0010
TOUCHEVENTF_PEN = 0x0040
TOUCHEVENTF_PALM = 0x0080

TWF_FINETOUCH = 0x00000001
TWF_WANTPALM = 0x00000002

# SetWindowFeedbackSetting 的反馈类型（winuser.h FEEDBACK_TYPE，Win8+）。
# 手指按住不动时系统画的那个方块，就是 FEEDBACK_TOUCH_PRESSANDHOLD 这一项。
FEEDBACK_TOUCH_TAP = 7
FEEDBACK_TOUCH_DOUBLETAP = 8
FEEDBACK_TOUCH_PRESSANDHOLD = 9
FEEDBACK_TOUCH_RIGHTTAP = 10
FEEDBACK_GESTURE_PRESSANDTAP = 11
# 我们自己解析触点、自己做手势，系统这套"长按/右键/点击"的旁白就是干扰：
# 挂上钩子时按窗口关掉这几项，卸钩子时再还原。
# 触点可视反馈（FEEDBACK_TOUCH_CONTACTVISUALIZATION）不动——那是用户在系统
# 设置里主动开的"触摸指示器"，该留着。
_TOUCH_FEEDBACK_OFF = (FEEDBACK_TOUCH_TAP, FEEDBACK_TOUCH_DOUBLETAP,
                       FEEDBACK_TOUCH_PRESSANDHOLD, FEEDBACK_TOUCH_RIGHTTAP,
                       FEEDBACK_GESTURE_PRESSANDTAP)

# 触摸/笔被"提升"成鼠标消息时，GetMessageExtraInfo() 带这个签名
_SYNTHETIC_MOUSE_SIGNATURE = 0xFF515700
_SYNTHETIC_MOUSE_MASK = 0xFFFFFF00
# 低字节的**最高位**才有意义：0x80 置位 = 手指，清零 = 笔；其余位是触点 id。
# 实测这台机器：手指是 0xFF515787 / 0x89 / 0x82（0x80|id），笔是 0xFF515700。
# 以前按 0x01/0x02 两位判断（Windows 文档里没这么写），手指全被认成笔，
# 拦截分支里"笔一律放行"就把每一次触摸点击都放过去了。
_PROMOTED_TOUCH_BIT = 0x80

# 触摸结束后的一小段时间内，仍把提升出来的鼠标消息吞掉（避免残留一次点击）
_TOUCH_LINGER = 0.25

# 触点超过这么久没更新就认为它已经掉了（触摸报点 60~120Hz）。
# 没有这条，一次漏掉的 TOUCH UP 会让"假鼠标"被永久吞掉，整个 Blender 像卡死。
_CONTACT_TTL = 0.30

# 只吞"手指在画布上拖动"期间的 WM_MOUSEMOVE；按下/抬起一律透传，
# 这样轻点就是一次**原生**点击（压在看板上的弹出菜单也能点）。
_SWALLOW_MSGS = {WM_MOUSEMOVE}

# 「拦截触摸」打开时，画布上由手指提升出来的这些消息全部吞掉：
# 触摸只做手势，不点选、不弹菜单、不拖拽。
_INTERCEPT_MSGS = {
    WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, 0x0203,
    WM_RBUTTONDOWN, WM_RBUTTONUP, 0x0206,
    WM_MBUTTONDOWN, WM_MBUTTONUP, 0x0209,
}

_MOUSE_MSGS = {
    WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP,
    WM_RBUTTONDOWN, WM_RBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
    WM_XBUTTONDOWN, WM_XBUTTONUP,
    WM_MOUSEWHEEL, WM_MOUSEHWHEEL,
}

# 笔的"非笔尖"按键：笔杆键/侧键，Windows 会把它们提升成这些鼠标消息
XBUTTON1 = 0x0001
XBUTTON2 = 0x0002
_PEN_BUTTON_MSGS = {WM_RBUTTONDOWN, WM_MBUTTONDOWN, WM_XBUTTONDOWN}

# 「拦截触摸」要看的指针消息：手指走 WM_POINTER 时，鼠标层根本收不到东西。
# 只管按下/移动/抬起：ENTER/LEAVE 不拦，少碰系统的指针状态。
_POINTER_MSGS = {WM_POINTERUPDATE, WM_POINTERDOWN, WM_POINTERUP}

_MSG_NAMES = {
    WM_TOUCH: "TOUCH",
    WM_MOUSEMOVE: "MOUSEMOVE",
    WM_LBUTTONDOWN: "LBUTTONDOWN", WM_LBUTTONUP: "LBUTTONUP", 0x0203: "LBUTTONDBLCLK",
    WM_RBUTTONDOWN: "RBUTTONDOWN", WM_RBUTTONUP: "RBUTTONUP", 0x0206: "RBUTTONDBLCLK",
    WM_MBUTTONDOWN: "MBUTTONDOWN", WM_MBUTTONUP: "MBUTTONUP", 0x0209: "MBUTTONDBLCLK",
    WM_XBUTTONDOWN: "XBUTTONDOWN", WM_XBUTTONUP: "XBUTTONUP",
    WM_MOUSEWHEEL: "MOUSEWHEEL", WM_MOUSEHWHEEL: "MOUSEHWHEEL",
    WM_POINTERUPDATE: "PTR_UPDATE", WM_POINTERDOWN: "PTR_DOWN",
    WM_POINTERUP: "PTR_UP", WM_POINTERENTER: "PTR_ENTER", WM_POINTERLEAVE: "PTR_LEAVE",
    WM_ACTIVATE: "ACTIVATE", WM_KILLFOCUS: "KILLFOCUS",
    WM_CANCELMODE: "CANCELMODE", WM_DESTROY: "DESTROY",
}

# --------------------------------------------------------------- ctypes API --
if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    LRESULT = ctypes.c_ssize_t

    class TOUCHINPUT(ctypes.Structure):
        _fields_ = [
            ("x", ctypes.c_long),
            ("y", ctypes.c_long),
            ("hSource", ctypes.c_void_p),
            ("dwID", ctypes.c_uint32),
            ("dwFlags", ctypes.c_uint32),
            ("dwMask", ctypes.c_uint32),
            ("dwTime", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_size_t),
            ("cxContact", ctypes.c_uint32),
            ("cyContact", ctypes.c_uint32),
        ]

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_void_p, ctypes.c_uint,
                                 WPARAM, LPARAM)
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, LPARAM)

    user32.SetWindowLongPtrW.restype = ctypes.c_void_p
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    user32.CallWindowProcW.restype = LRESULT
    user32.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.c_uint, WPARAM, LPARAM]
    user32.GetTouchInputInfo.restype = ctypes.c_int
    user32.GetTouchInputInfo.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                         ctypes.POINTER(TOUCHINPUT), ctypes.c_int]
    user32.CloseTouchInputHandle.restype = ctypes.c_int
    user32.CloseTouchInputHandle.argtypes = [ctypes.c_void_p]
    user32.RegisterTouchWindow.restype = ctypes.c_int
    user32.RegisterTouchWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    try:  # Win8+：按窗口关掉系统自带的触摸手势反馈（长按方块/右键提示）
        user32.SetWindowFeedbackSetting.restype = ctypes.c_int
        user32.SetWindowFeedbackSetting.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                                    wintypes.DWORD, ctypes.c_ulong,
                                                    ctypes.c_void_p]
        HAS_WINDOW_FEEDBACK = True
    except AttributeError:
        HAS_WINDOW_FEEDBACK = False
    user32.GetClientRect.restype = ctypes.c_int
    user32.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
    user32.ScreenToClient.restype = ctypes.c_int
    user32.ScreenToClient.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
    user32.GetMessageExtraInfo.restype = ctypes.c_ssize_t
    user32.GetMessageExtraInfo.argtypes = []

    class POINTER_INFO(ctypes.Structure):
        _fields_ = [
            ("pointerType", ctypes.c_uint32),
            ("pointerId", ctypes.c_uint32),
            ("frameId", ctypes.c_uint32),
            ("pointerFlags", ctypes.c_uint32),
            ("sourceDevice", ctypes.c_void_p),
            ("hwndTarget", ctypes.c_void_p),
            ("ptPixelLocation", wintypes.POINT),
            ("ptHimetricLocation", wintypes.POINT),
            ("ptPixelLocationRaw", wintypes.POINT),
            ("ptHimetricLocationRaw", wintypes.POINT),
            ("dwTime", ctypes.c_uint32),
            ("historyCount", ctypes.c_uint32),
            ("InputState", ctypes.c_uint32),
            ("dwKeyStates", ctypes.c_uint32),
            ("PerformanceCount", ctypes.c_uint64),
            ("ButtonChangeType", ctypes.c_int),
        ]

    class POINTER_PEN_INFO(ctypes.Structure):
        _fields_ = [
            ("pointerInfo", POINTER_INFO),
            ("penFlags", ctypes.c_uint32),
            ("penMask", ctypes.c_uint32),
            ("pressure", ctypes.c_uint32),
            ("rotation", ctypes.c_uint32),
            ("tiltX", ctypes.c_int),
            ("tiltY", ctypes.c_int),
        ]

    try:  # 笔的杆键只有这条消息能看见（鼠标层根本没有右键）
        user32.GetPointerPenInfo.restype = ctypes.c_int
        user32.GetPointerPenInfo.argtypes = [ctypes.c_uint32,
                                             ctypes.POINTER(POINTER_PEN_INFO)]
        HAS_PEN_INFO = True
    except AttributeError:
        HAS_PEN_INFO = False

    try:  # Win7 没有 GetPointerType，缺了就整个指针分支自动关掉
        user32.GetPointerType.restype = ctypes.c_int
        user32.GetPointerType.argtypes = [ctypes.c_uint32,
                                          ctypes.POINTER(ctypes.c_int)]
        HAS_GET_POINTER_TYPE = True
    except AttributeError:
        HAS_GET_POINTER_TYPE = False
    user32.IsWindow.restype = ctypes.c_int
    user32.IsWindow.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_int
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                                ctypes.POINTER(ctypes.c_ulong)]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.EnumWindows.restype = ctypes.c_int
    user32.EnumWindows.argtypes = [WNDENUMPROC, LPARAM]
    user32.EnumChildWindows.restype = ctypes.c_int
    user32.EnumChildWindows.argtypes = [ctypes.c_void_p, WNDENUMPROC, LPARAM]
    user32.GetWindowRect.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
    user32.DefWindowProcW.restype = LRESULT
    user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint, WPARAM, LPARAM]
    user32.PostMessageW.restype = ctypes.c_int
    user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, WPARAM, LPARAM]
    user32.ClientToScreen.restype = ctypes.c_int
    user32.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
    user32.SetCursorPos.restype = ctypes.c_int
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    try:
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    except AttributeError:
        pass
else:
    HAS_GET_POINTER_TYPE = False
    HAS_WINDOW_FEEDBACK = False


# ------------------------------------------------------------- shared state --
class TouchContacts:
    """回调侧写入、timer 侧读出。只有主线程访问，不需要锁。"""

    def __init__(self):
        self.contacts = {}          # dwID -> dict(x, y, size, t) 客户区物理像素
        self.client_size = (0, 0)   # 最近一次已知客户区尺寸（物理像素）
        self.last_event_time = 0.0
        self.generation = 0         # 每次有触点变化 +1，方便 timer 判断有无新数据
        self.raw_hits = 0           # 统计
        self.enabled = True
        self.swallow_touch_mouse = True
        self.palm_size = 0          # >0 时，接触面积（px²）超过它视为手掌
        self.swallowed = 0          # 被吞掉的假鼠标消息计数
        self.view3d_rects = []      # 兼容旧字段，未使用
        self.own_rects = {}         # hwnd -> (正, 排除, 侧栏)，客户区物理像素，y 向下
        self.own_hwnd = None        # 当前这一笔 3D 手势发生在哪个窗口上
        self.own_until = 0.0        # 3D 视图手势的尾巴时间，用来吞残留的假鼠标
        self.stream_time = 0.0      # 最近一次收到触摸消息的时间（判断"触摸流还活着"）
        self.press_pt = {}          # hwnd -> (x, y) 客户区像素：这一笔的按下点
        self.pinned = 0             # 被钉回按下点的抬起次数（诊断用）
        self.dragging = False       # 这一笔已经被识别成"拖动"（不是轻点）
        self.swallow_hold_rmb = True  # 吞掉长按被系统提升出来的右键
        self.hold_rmb = 0           # 被吞掉的长按右键次数（诊断用）
        self.intercept_touch = False  # 触摸只做手势：画布上提升出来的鼠标消息全部吞掉
        self.intercept_pointer = False  # 同时拦 Windows Ink 指针消息（默认关，见偏好设置说明）
        self.pen_pick_button = 'ANY'  # 笔上哪个键用来取色：ANY/RMB/MMB/XB1/XB2/OFF
        self.pen_pick = None        # 待处理的取色点 (x, y, 时间)，客户区物理像素
        self.pen_pick_until = 0.0   # 取色按键的这一"按"还没结束（用来吞掉配对的抬起）
        self.pen_picks = 0          # 取色次数（诊断用）
        self.pen_barrel_until = 0.0  # 杆键"按着"的有效期（读数会抖，留 0.35s 宽限）
        self.pen_suppress = False    # 取色那一笔正在吞掉（笔尖刚点下、还没抬）
        self.pen_suppress_until = 0.0  # 吞消息的超时保护：收不到抬笔也不会把笔卡死
        self.pen_contact_done = False  # 这一"贴"屏幕上已经取过色了
        self.pen_was_contact = False   # 上一条消息里笔尖是否贴着屏幕（判"刚离屏"）
        # 笔尖当前位置 / 是否贴屏（倾角：纹理绘制时用来判断"正在落笔"）
        self.pen_x = None
        self.pen_y = None
        self.pen_hwnd = None
        self.pen_contact = False
        self.pen_t = 0.0
        # 「只在落笔处绘制」：bpy 侧置 True 时，把笔/鼠标的按下先暂扣起来，
        # 等 timer 把面遮罩设好后再放行（否则落笔时遮罩还没生效，而且
        # 笔画进行中改网格选区会让 Blender 投影绘制的缓存失效崩溃）。
        self.paint_lock_defer = False
        self.deferred_down = None    # (hwnd, msg, wparam, lparam)
        self.deferred_up = None      # 还没放行就抬笔时的抬起消息
        self.deferred_pos = None     # 按下时的客户区物理像素 (x, y)
        self.intercepted = 0        # 被「拦截触摸」吞掉的次数（诊断用）
        self.debug = False          # 把看到的输入消息写进日志（排查"拦截没生效"用）
        self.dbg_count = 0          # 调试日志里 MOUSEMOVE 的抽样计数
        self.cancels = 0            # 因取消/失焦清空触点的次数（诊断用）

    def snapshot(self):
        return dict(self.contacts)


STATE = TouchContacts() if IS_WINDOWS else None

_old_procs = {}       # hwnd(int) -> old proc address
_hooked = {}          # hwnd(int) -> WNDPROC 实例（保持引用，避免 GC）


def _in_rects(rects, x, y):
    for x0, y0, x1, y1 in rects or ():
        if x0 <= x <= x1 and y0 <= y <= y1:
            return True
    return False


def _hit_own(state, hwnd, x, y):
    """这一笔触摸是否落在该窗口的 3D 视图画布上。

    own_rects[hwnd] = (正矩形, 排除矩形, 侧栏矩形)：正矩形是 3D 区域的 WINDOW 区域，
    排除矩形是同一个 area 里的侧栏/工具栏/标题栏，避免按在 N 面板上却去转视角。
    只有主窗口有非空表；弹出菜单/对话框等其它窗口一律为空 -> 触摸照常点击。
    """
    entry = state.own_rects.get(hwnd)
    if not entry:
        return False
    pos, neg = entry[0], entry[1]
    if not _in_rects(pos, x, y):
        return False
    return not _in_rects(neg, x, y)


def _hit_sidebar(state, hwnd, x, y):
    """这一笔是否落在 3D 视图的侧栏（N 面板）那一条上。"""
    entry = state.own_rects.get(hwnd)
    if not entry or len(entry) < 3:
        return False
    return _in_rects(entry[2], x, y)


def _promoted_kind():
    """这条鼠标消息是手指/笔"提升"出来的，还是真鼠标。

    返回 'touch' / 'pen' / 'mouse'。笔的事件永远不吞，保证压感绘制不受影响。
    判据只有一位：签名低字节的 0x80 —— 置位是手指，清零是笔。
    """
    info = int(user32.GetMessageExtraInfo()) & 0xFFFFFFFF
    if (info & _SYNTHETIC_MOUSE_MASK) != _SYNTHETIC_MOUSE_SIGNATURE:
        return "mouse"
    return "touch" if (info & _PROMOTED_TOUCH_BIT) else "pen"


def _is_synthetic_mouse():
    return _promoted_kind() != "mouse"


def _pen_button(wparam, msg):
    """这条鼠标按键消息对应笔上的哪个键：'RMB' / 'MMB' / 'XB1' / 'XB2'；不是按键就 None。"""
    if msg == WM_RBUTTONDOWN:
        return "RMB"
    if msg == WM_MBUTTONDOWN:
        return "MMB"
    if msg == WM_XBUTTONDOWN:
        return "XB2" if ((int(wparam) >> 16) & 0xFFFF) == XBUTTON2 else "XB1"
    return None


def _pen_pick_hit(state, msg, wparam):
    """这一条是不是「笔取色」要的那个按键。"""
    want = state.pen_pick_button
    if not want or want == 'OFF':
        return None
    btn = _pen_button(wparam, msg)
    if btn is None or _promoted_kind() != "pen":
        return None
    if want == 'ANY' or want == btn:
        return btn
    return None


def _lparam_xy(lparam):
    """从鼠标消息的 lParam 里取客户区坐标（可能为负，用有符号 short）。"""
    try:
        x = ctypes.c_short(int(lparam) & 0xFFFF).value
        y = ctypes.c_short((int(lparam) >> 16) & 0xFFFF).value
        return x, y
    except Exception:
        return 0, 0


def _pointer_client_xy(hwnd, lparam):
    """WM_POINTER 消息 lParam 里的坐标是屏幕坐标，转成客户区坐标。"""
    x, y = _lparam_xy(lparam)
    if IS_WINDOWS and hwnd:
        try:
            pt = wintypes.POINT(int(x), int(y))
            if user32.ScreenToClient(ctypes.c_void_p(hwnd), ctypes.byref(pt)):
                return int(pt.x), int(pt.y)
        except Exception:
            pass
    return x, y


def expire_contacts():
    """丢掉长期没更新的触点。可由 bpy 侧 timer 调用（只碰 dict，不碰 bpy）。

    判据是"整条触摸流还在不在"：WM_TOUCH 只带这次有变化的触点，
    按住不动（或转视角时当支点）的手指根本不会出现在消息里，
    拿单个触点的时间戳判过期会把还按着的手指删掉，双指环绕中途就散架了。
    """
    state = STATE
    if state is None:
        return 0
    now = time.perf_counter()
    if now - state.stream_time <= _CONTACT_TTL:
        return 0
    n = len(state.contacts)
    state.contacts.clear()
    return n


def _handle_touch(hwnd, wparam, lparam):
    count = wparam & 0xFFFF
    if count <= 0:
        return

    state = STATE
    if state is None:
        return

    buf = (TOUCHINPUT * count)()
    if not user32.GetTouchInputInfo(ctypes.c_void_p(lparam), count, buf,
                                    ctypes.sizeof(TOUCHINPUT)):
        return

    rect = wintypes.RECT()
    user32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
    cw = max(1, rect.right - rect.left)
    ch = max(1, rect.bottom - rect.top)
    state.client_size = (cw, ch)

    now = time.perf_counter()
    # 触摸流断了（漏掉 TOUCH UP / 面板掉线）才清空触点，兜底防止"假鼠标"被永久吞掉；
    # 只要还在收消息就一个都不删——没出现在这条消息里的手指只是没动。
    if now - state.stream_time > _CONTACT_TTL:
        state.contacts.clear()
    state.stream_time = now
    changed = False

    for i in range(count):
        ti = buf[i]
        flags = ti.dwFlags
        if flags & (TOUCHEVENTF_PEN | TOUCHEVENTF_PALM):
            continue

        tid = ti.dwID
        if flags & TOUCHEVENTF_UP:
            old = state.contacts.pop(tid, None)
            if old is not None:
                changed = True
                if old.get("own"):
                    # 抬起后系统紧跟着补一条"假鼠标抬起"，把窗口续上再吃掉它
                    state.own_until = max(state.own_until, now + _TOUCH_LINGER)
                if not any(c.get("own") for c in state.contacts.values()):
                    state.press_pt.pop(hwnd, None)
            continue

        area = ti.cxContact * ti.cyContact
        if state.palm_size > 0 and area > state.palm_size:
            state.contacts.pop(tid, None)
            changed = True
            continue

        pt = wintypes.POINT(ti.x // 100, ti.y // 100)
        if not user32.ScreenToClient(ctypes.c_void_p(hwnd), ctypes.byref(pt)):
            continue
        # 这一笔归不归手势，按下时就定了：双指滑动转视角时手指很容易滑到侧栏/工具栏上，
        # 如果每帧都按当前位置重判，滑出去的那根手指会当场退出手势，转到大角度就卡住。
        prev = state.contacts.get(tid)
        if prev is not None:
            own = bool(prev.get("own"))
            side = bool(prev.get("side"))
        else:
            own = _hit_own(state, hwnd, pt.x, pt.y)
            # 侧栏：单指仍然是纯点击，但两指在这里也该出手势（侧栏常驻时
            # 右边那一整条不至于变成死区）。是否采纳由手势层按手指数决定。
            side = _hit_sidebar(state, hwnd, pt.x, pt.y)
        if own:
            state.own_hwnd = hwnd
            state.own_until = now + _TOUCH_LINGER
            if prev is None:
                # 第一根落在画布上的手指：记下按下点，后面所有提升出来的
                # 鼠标消息都钉在这个点上，Blender 就不会把拖动当成框选
                state.press_pt[hwnd] = (pt.x, pt.y)
                state.dragging = False
        state.contacts[tid] = {
            "x": float(pt.x),
            "y": float(pt.y),
            "size": float(area),
            "t": now,
            "own": own,
            "side": side,
        }
        changed = True

    user32.CloseTouchInputHandle(ctypes.c_void_p(lparam))

    if changed:
        state.generation += 1
        state.raw_hits += 1
        state.last_event_time = now


def _own_active():
    """当前是否有**新鲜**触点落在 3D 视图里（那一笔才归手势管）。

    "新鲜"看的是触摸流还活着，而不是这根手指最近动过：
    双指环绕时当支点的手指可以一动不动按着。
    """
    state = STATE
    if state is None:
        return False
    now = time.perf_counter()
    if now - state.stream_time > _CONTACT_TTL:
        return False
    return any(c.get("own") for c in state.contacts.values())


def _touch_recently_active():
    state = STATE
    if state is None:
        return False
    return bool(state.contacts) or (time.perf_counter() - state.last_event_time) < _TOUCH_LINGER


def _cursor_client(hwnd):
    """系统光标在客户区里的位置（物理像素，y 向下）；拿不到返回 (None, None)。"""
    if not IS_WINDOWS or not hwnd:
        return None, None
    pt = wintypes.POINT()
    try:
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return None, None
        if not user32.ScreenToClient(ctypes.c_void_p(hwnd), ctypes.byref(pt)):
            return None, None
        return int(pt.x), int(pt.y)
    except Exception:
        return None, None


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


_SRCCOPY = 0x00CC0020
_CAPTUREBLT = 0x40000000
_DIB_RGB_COLORS = 0


def screen_pixel(sx, sy):
    """屏幕物理像素 (sx, sy) 处的颜色，返回 sRGB 的 (r, g, b)（0..1），失败返回 None。

    1×1 BitBlt：桌面由 DWM 合成，屏幕 DC 的 BitBlt 拿到的就是最终画面，
    GPU 渲染的视口也在里面（耗时可忽略，实测 < 2 ms）。
    注意不能用 GetPixel：同一个屏幕 DC 上它这里一律返回白色。
    """
    if not IS_WINDOWS or sx is None or sy is None:
        return None
    gdi = ctypes.windll.gdi32
    user = ctypes.windll.user32
    # 句柄是指针宽度：不声明 restype，ctypes 会按 int 截断成 32 位，句柄就废了
    user.GetDC.restype = ctypes.c_void_p
    user.GetDC.argtypes = [ctypes.c_void_p]
    user.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi.CreateCompatibleBitmap.restype = ctypes.c_void_p
    gdi.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi.SelectObject.restype = ctypes.c_void_p
    gdi.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi.DeleteDC.argtypes = [ctypes.c_void_p]
    hdc_screen = hdc_mem = hbmp = None
    old = None
    try:
        hdc_screen = user.GetDC(0)
        if not hdc_screen:
            return None
        hdc_mem = gdi.CreateCompatibleDC(ctypes.c_void_p(hdc_screen))
        if not hdc_mem:
            return None
        hbmp = gdi.CreateCompatibleBitmap(ctypes.c_void_p(hdc_screen), 1, 1)
        if not hbmp:
            return None
        old = gdi.SelectObject(ctypes.c_void_p(hdc_mem), ctypes.c_void_p(hbmp))
        ok = gdi.BitBlt(ctypes.c_void_p(hdc_mem), 0, 0, 1, 1,
                        ctypes.c_void_p(hdc_screen), int(sx), int(sy),
                        _SRCCOPY | _CAPTUREBLT)
        if not ok:
            return None
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = 1
        bmi.bmiHeader.biHeight = 1
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0        # BI_RGB
        buf = (ctypes.c_ubyte * 4)()        # 用 ubyte 数组：char 数组取出来是 bytes，不是数字
        if not gdi.GetDIBits(ctypes.c_void_p(hdc_mem), ctypes.c_void_p(hbmp), 0, 1,
                             buf, ctypes.byref(bmi), _DIB_RGB_COLORS):
            return None
        b, g, r = buf[0], buf[1], buf[2]
        return (r / 255.0, g / 255.0, b / 255.0)
    except Exception:
        log.debug("取色 screen_pixel 异常", exc_info=True)
        return None
    finally:
        try:
            if hdc_mem and old:
                gdi.SelectObject(ctypes.c_void_p(hdc_mem), ctypes.c_void_p(old))
            if hbmp:
                gdi.DeleteObject(ctypes.c_void_p(hbmp))
            if hdc_mem:
                gdi.DeleteDC(ctypes.c_void_p(hdc_mem))
            if hdc_screen:
                user.ReleaseDC(0, ctypes.c_void_p(hdc_screen))
        except Exception:
            pass


def left_button_down():
    """物理/提升的左键当前是否按着（用 GetAsyncKeyState，拿不到按 False）。"""
    if not IS_WINDOWS:
        return False
    try:
        return bool(user32.GetAsyncKeyState(0x01) & 0x8000)
    except Exception:
        return False


def take_deferred():
    """取走暂扣的按下/抬起消息，返回 (down, up, pos)。"""
    state = STATE
    if state is None:
        return None, None, None
    down = state.deferred_down
    up = state.deferred_up
    pos = state.deferred_pos
    state.deferred_down = None
    state.deferred_up = None
    state.deferred_pos = None
    return down, up, pos


def replay_deferred(down, up):
    """把暂扣的窗口消息直接交给 GHOST 原来的窗口过程（在 bpy 主线程里调用）。"""
    if not IS_WINDOWS:
        return
    for item in (down, up):
        if not item:
            continue
        try:
            hwnd, msg, wparam, lparam = item
            old = _old_procs.get(hwnd)
            if not old:
                continue
            user32.CallWindowProcW(ctypes.c_void_p(old), ctypes.c_void_p(hwnd),
                                   int(msg), ctypes.c_size_t(int(wparam) & 0xFFFFFFFFFFFFFFFF),
                                   ctypes.c_ssize_t(int(lparam)))
        except Exception:
            log.debug("replay_deferred 异常", exc_info=True)


def _cursor_screen():
    """系统光标在屏幕上的位置（物理像素，左上角为原点）；拿不到返回 (None, None)。"""
    if not IS_WINDOWS:
        return None, None
    pt = wintypes.POINT()
    try:
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return None, None
        return int(pt.x), int(pt.y)
    except Exception:
        return None, None


def _pen_barrel(pointer_id):
    """这支笔现在是不是按着杆键。返回 (按着?, pointerFlags, penFlags)；
    信息拿不到时第一项为 None。"""
    if not HAS_PEN_INFO:
        return None, 0, 0, 0
    info = POINTER_PEN_INFO()
    try:
        if not user32.GetPointerPenInfo(ctypes.c_uint32(int(pointer_id) & 0xFFFF),
                                        ctypes.byref(info)):
            return None, 0, 0, 0
    except Exception:
        return None, 0, 0, 0
    flags = int(info.pointerInfo.pointerFlags)
    pen_flags = int(info.penFlags)
    pressure = int(info.pressure)
    # 只认 penFlags：这台机器的 pointerFlags 里 SECONDBUTTON 一直挂着，
    # 用它判会每帧都当成"按着杆键"。
    down = bool(pen_flags & (PEN_FLAG_BARREL | PEN_FLAG_INVERTED | PEN_FLAG_ERASER))
    return down, flags, pen_flags, pressure


def _pointer_kind(pointer_id):
    """WM_POINTER 里的 pointerId 是手指/笔/触摸板（拿不到返回 0：别乱拦）。"""
    if not HAS_GET_POINTER_TYPE:
        return 0
    out = ctypes.c_int(0)
    try:
        if user32.GetPointerType(ctypes.c_uint32(int(pointer_id) & 0xFFFF),
                                 ctypes.byref(out)):
            return out.value
    except Exception:
        pass
    return 0


def _intercept_swallow(state, hwnd, msg, lparam):
    """「拦截触摸」：这条鼠标消息是不是画布上那根手指派生出来的。

    判据按可靠程度排：
    1. 提升标记说"这是笔" -> 放行；说"这是手指" -> 只看落点在不在画布上。
       这一条**不要求**已经收到 WM_TOUCH：系统补的假鼠标常常比触摸消息先到，
       以前要求"触点已登记"，第一笔就被漏过去（正好就是"点了还是选中"）。
    2. 驱动不写提升标记（判成 mouse）时，退回旧判据：这一笔确实是画布上的触摸才吞。
       真鼠标不带提升标记，不会被当手指吞掉。
    """
    kind = _promoted_kind()
    if kind == "pen":
        return False
    px, py = _lparam_xy(lparam)
    on_canvas = _hit_own(state, hwnd, px, py)
    if kind == "touch":
        return on_canvas
    if state.own_hwnd != hwnd:
        return False
    if not (_own_active() or time.perf_counter() < state.own_until):
        return False
    return on_canvas or _own_active()


def _intercept_pointer(state, hwnd, msg, lparam, wparam):
    """手指走 WM_POINTER 这条路时，鼠标层一条消息都收不到，只能在这里拦。"""
    if _pointer_kind(wparam) != PT_TOUCH:
        return False
    px, py = _pointer_client_xy(hwnd, lparam)
    if msg in (WM_POINTERDOWN, WM_POINTERENTER):
        return _hit_own(state, hwnd, px, py)
    return _hit_own(state, hwnd, px, py) or _own_active()


def _log_msg(hwnd, msg, wparam, lparam):
    """调试：把一条输入消息连同"被判成了什么"写进日志。"""
    name = _MSG_NAMES.get(msg)
    if name is None or msg == WM_TOUCH:      # 触摸消息太多，手势起止里已经有了
        return
    state = STATE
    if msg in (WM_MOUSEMOVE, WM_POINTERUPDATE):
        state.dbg_count += 1
        if state.dbg_count % 25:
            return
    try:
        extra = int(user32.GetMessageExtraInfo()) & 0xFFFFFFFF
    except Exception:
        extra = 0
    kind = _promoted_kind() if msg in _MOUSE_MSGS else "-"
    ptr = _pointer_kind(wparam) if msg in _POINTER_MSGS else 0
    px, py = _lparam_xy(lparam)
    on_canvas = _hit_own(state, hwnd, px, py) if msg != WM_TOUCH else None
    log.info("msg %-14s hwnd=0x%X kind=%-5s extra=0x%08X ptr=%d xy=(%d,%d) "
             "canvas=%s same_hwnd=%s active=%s contacts=%d intercept=%s",
             name, hwnd, kind, extra, ptr, px, py, on_canvas,
             state.own_hwnd == hwnd, _own_active(), len(state.contacts),
             state.intercept_touch)



def _dispatch(hwnd, msg, wparam, lparam):
    state = STATE
    old = _old_procs.get(hwnd)
    try:
        if state is not None and state.enabled:
            if state.debug:
                try:
                    _log_msg(hwnd, msg, wparam, lparam)
                except Exception:
                    pass
            if msg == WM_TOUCH:
                _handle_touch(hwnd, wparam, lparam)
                return 0
            if msg in (WM_POINTERDOWN, WM_POINTERUPDATE, WM_POINTERUP) \
                    and _pointer_kind(wparam) == PT_PEN:
                # 记录笔尖位置和接触状态（供“只在落笔处绘制”用）。
                # 这里一个消息都不改，只旁听——除了下面需要暂扣落笔的情况。
                try:
                    px, py = _pointer_client_xy(hwnd, lparam)
                    down, pflags, _penf, pressure = _pen_barrel(wparam)
                    contact = bool(pressure > 0) or bool(pflags & POINTER_FLAG_INCONTACT)
                    if msg == WM_POINTERUP:
                        contact = False
                    elif msg == WM_POINTERDOWN:
                        contact = True
                    state.pen_x, state.pen_y = float(px), float(py)
                    state.pen_hwnd = hwnd
                    state.pen_contact = contact
                    state.pen_t = time.perf_counter()
                    # 落笔暂扣：等 bpy timer 设好面遮罩后由 replay_deferred 放行。
                    # 按着杆键时不扣，留给下面「笔取色」的拦截逻辑。
                    if msg == WM_POINTERDOWN and state.paint_lock_defer \
                            and state.deferred_down is None and not down:
                        state.deferred_down = (hwnd, msg, int(wparam), int(lparam))
                        state.deferred_up = None
                        state.deferred_pos = (float(px), float(py))
                        return 0
                    if state.deferred_down is not None:
                        if msg == WM_POINTERUPDATE and contact:
                            return 0
                        if msg == WM_POINTERUP:
                            state.deferred_up = (hwnd, msg, int(wparam), int(lparam))
                            return 0
                except Exception:
                    pass
            if msg in (WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP):
                try:
                    kind = _promoted_kind()
                    if kind == "pen":
                        px, py = _lparam_xy(lparam)
                        state.pen_x, state.pen_y = float(px), float(py)
                        state.pen_hwnd = hwnd
                        state.pen_t = time.perf_counter()
                        if msg == WM_LBUTTONDOWN:
                            state.pen_contact = True
                        elif msg == WM_LBUTTONUP:
                            state.pen_contact = False
                    # 真鼠标左键落笔也一样先暂扣（暂存指针落下时同时吞掉提升的
                    # 笔鼠标消息，免得 Blender 抢先开始笔画）
                    if state.deferred_down is not None:
                        if msg in (WM_MOUSEMOVE, WM_LBUTTONDOWN):
                            return 0
                        if msg == WM_LBUTTONUP:
                            state.deferred_up = (hwnd, msg, int(wparam), int(lparam))
                            return 0
                    if kind == "mouse":
                        px, py = _lparam_xy(lparam)
                        if msg == WM_LBUTTONDOWN and state.paint_lock_defer \
                                and state.deferred_down is None:
                            state.deferred_down = (hwnd, msg, int(wparam), int(lparam))
                            state.deferred_up = None
                            state.deferred_pos = (float(px), float(py))
                            return 0
                        if msg == WM_MOUSEMOVE and state.deferred_down is not None:
                            return 0
                        if msg == WM_LBUTTONUP and state.deferred_down is not None:
                            state.deferred_up = (hwnd, msg, int(wparam), int(lparam))
                            return 0
                except Exception:
                    pass
            if msg in (WM_POINTERDOWN, WM_POINTERUPDATE, WM_POINTERUP) \
                    and _pointer_kind(wparam) == PT_PEN \
                    and state.pen_pick_button not in (None, '', 'OFF'):
                # 笔的杆键在鼠标层完全看不到（这台机器一次右键都没有）：
                # 只剩 POINTER_PEN_INFO.penFlags 这一处能看见它。
                # 实测这台机器的笔：杆键按下时 penFlags 0x00000000 -> 0x00000002，
                # 松开回到 0；而 pointerFlags 里的 SECONDBUTTON 一直在（抬手悬停都有），
                # 拿它判会每帧都算"按着"——所以只认 penFlags。
                #
                # 注意：这里**一个字都不吞**。以前把 POINTERUP 一起吞掉，Blender 收不到
                # 抬笔，就卡在"一直绘制"状态里了。指针消息原样放行，只旁听 + 取色。
                # 交互：**按住杆键 + 笔尖点屏幕** 才取色，只是悬停不取。
                # 杆键状态只有 POINTER_PEN_INFO.penFlags 看得见（鼠标层一条消息都没有）；
                # 是否接触屏幕用 pressure（悬停是 0）+ POINTER_FLAG_INCONTACT 判。
                down, pflags, penflags, pressure = _pen_barrel(wparam)
                now = time.perf_counter()
                if state.debug and down is not None and (
                        msg == WM_POINTERDOWN or penflags
                        or (pflags & 0x000F0000)):
                    log.info("笔指针 %-11s flags=0x%08X penFlags=0x%08X 压力=%d 杆键=%s",
                             _MSG_NAMES.get(msg, msg), pflags, penflags, pressure, down)
                contact = bool(pressure > 0) or bool(pflags & POINTER_FLAG_INCONTACT)
                if down:
                    # 杆键按着：读数会抖（0x1/0x2/0x0 之间跳），留 0.25s 宽限，
                    # 但这份"证据"只在本笔悬停期间有效——一离屏就作废，
                    # 否则下一次不按杆键的点击会被上一次的读数带着一起取色。
                    state.pen_barrel_until = now + 0.25
                if state.pen_was_contact and not contact:
                    # 上一次贴屏刚刚结束：杆键证据清零（同一条消息里的读数不算数）
                    state.pen_barrel_until = 0.0
                state.pen_was_contact = contact
                held = now < state.pen_barrel_until

                if state.pen_suppress:
                    # 上一笔取色还没收尾：笔尖这一下不交给 Blender，免得画出一个点
                    if msg == WM_POINTERUP or now > state.pen_suppress_until or not contact:
                        state.pen_suppress = False
                        state.pen_contact_done = False
                    if msg == WM_POINTERUP:
                        return 0
                    if now <= state.pen_suppress_until:
                        return 0
                if not contact:
                    state.pen_contact_done = False

                if held and contact and not state.pen_contact_done:
                    # 杆键按着 + 笔尖落到屏幕上：取这一点的颜色，然后这一笔不画。
                    # 采样点在这里就定死（屏幕坐标），后面取色不再读光标：
                    # 取色要等下一帧，这中间笔尖可能已经挪开了。
                    state.pen_contact_done = True
                    state.pen_suppress = True
                    state.pen_suppress_until = now + 1.0
                    # 这一次的杆键证据已经用掉：下一下点击必须重新看到杆键才取色
                    state.pen_barrel_until = 0.0
                    cx, cy = _cursor_client(hwnd)
                    lx, ly = _lparam_xy(lparam)
                    if cx is None:
                        cx, cy = lx, ly
                    sx, sy = _cursor_screen()
                    state.pen_pick = (cx, cy, sx, sy, now)
                    state.pen_pick_until = now + 1.0
                    state.pen_picks += 1
                    log.info("笔取色：杆键+触点 光标=(%d,%d) lParam=(%d,%d) "
                             "penFlags=0x%08X 压力=%d", cx, cy, lx, ly, penflags, pressure)
                    return 0
                if msg == WM_POINTERUP:
                    state.pen_barrel_until = 0.0
            if msg in _PEN_BUTTON_MSGS:
                # 笔的侧键/第三键 = 取色：不在 Blender 里弹右键菜单，只记一个取色点，
                # 由 bpy 侧（gesture.tick）截屏读像素，写进前景/背景色。
                btn = _pen_pick_hit(state, msg, wparam)
                if btn is not None:
                    px, py = _lparam_xy(lparam)
                    sx, sy = _cursor_screen()
                    state.pen_pick = (px, py, sx, sy, time.perf_counter())
                    state.pen_pick_until = time.perf_counter() + 1.0
                    state.pen_picks += 1
                    state.swallowed += 1
                    log.info("笔取色：按键=%s xy=(%d,%d)", btn, px, py)
                    return 0
                if state.debug and _promoted_kind() == "pen":
                    # 记下笔到底发的是哪个键，方便在偏好设置里对准
                    log.info("笔按键：%s kind=pen xy=%s（未匹配取色键）",
                             _MSG_NAMES.get(msg, msg), _lparam_xy(lparam))
            if msg in (WM_RBUTTONUP, WM_MBUTTONUP, WM_XBUTTONUP) \
                    and time.perf_counter() < state.pen_pick_until:
                # 取色的那一"按"结束：抬起也吞掉，别让 Blender 收到半截事件
                state.pen_pick_until = 0.0
                return 0
            if state.intercept_touch and state.intercept_pointer \
                    and msg in _POINTER_MSGS \
                    and _intercept_pointer(state, hwnd, msg, lparam, wparam):
                # 手指走 WM_POINTER（Windows Ink）时，鼠标层根本没消息，只能拦这里
                state.swallowed += 1
                state.intercepted += 1
                if state.debug:
                    log.info("  吞：指针 %s ptr=%d", _MSG_NAMES.get(msg, msg),
                             _pointer_kind(wparam))
                return 0
            if state.intercept_touch and msg in _INTERCEPT_MSGS \
                    and _intercept_swallow(state, hwnd, msg, lparam):
                # 「拦截触摸」：画布上的手指不再等于鼠标——不点选、不弹菜单、不拖拽。
                state.swallowed += 1
                state.intercepted += 1
                if state.debug:
                    log.info("  吞：鼠标 %s kind=%s", _MSG_NAMES.get(msg, msg),
                             _promoted_kind())
                return 0
            if msg in (WM_CANCELMODE, WM_KILLFOCUS, WM_DESTROY) \
                    or (msg == WM_ACTIVATE and (wparam & 0xFFFF) == 0):
                # 失去焦点/被系统取消：触摸序列已经不可信，直接清空，
                # 否则残留触点会让"假鼠标"一直被吞，整个窗口像卡死。
                if state.debug and state.contacts:
                    log.info("  清空触点：%s（原 %d 个）",
                             _MSG_NAMES.get(msg, msg), len(state.contacts))
                state.cancels += 1
                state.contacts.clear()
                state.own_hwnd = None
                state.own_until = 0.0
                state.press_pt.clear()
                state.pen_contact = False
                # 暂扣的落笔还没放行就失焦：直接作废，别再补发
                state.deferred_down = None
                state.deferred_up = None
                state.deferred_pos = None
            elif msg in _SWALLOW_MSGS and state.swallow_touch_mouse:
                # 只吞"同一个主窗口里、3D 画布上那一笔"的鼠标移动，避免手指拖动
                # 被 Blender 当成框选/拖拽。按下和抬起照常透传：
                # 单指轻点 = 一次原生点击（菜单、按钮、gizmo、选中物体全都正常）。
                # 真鼠标、笔、右键、中键、滚轮一律不动。
                if state.own_hwnd == hwnd:
                    kind = _promoted_kind()
                    active = _own_active()
                    fresh = time.perf_counter() < state.own_until
                    # 笔永不吞；真鼠标只在"手正在画布上拖"时才吞（兜底没打标记的驱动）
                    if (kind == "touch" and (active or fresh)) or (kind == "mouse" and active):
                        state.swallowed += 1
                        return 0
            elif msg in (WM_RBUTTONDOWN, WM_RBUTTONUP) and state.swallow_hold_rmb:
                # Windows 的"长按=右键"会在手指按住不动 ~0.5s 后合成一次右键。
                # 拖动时手一慢就会挨一下（Blender 里会弹右键菜单/中断当前操作），
                # 所以只要这一笔是画布上的手势，就把长按右键吞掉。
                if state.own_hwnd == hwnd and (_own_active()
                                               or time.perf_counter() < state.own_until):
                    state.swallowed += 1
                    state.hold_rmb += 1
                    return 0
            elif msg in (WM_LBUTTONDOWN, WM_LBUTTONUP) and state.own_hwnd == hwnd:
                # 抬起点被钉回按下点：不然 Blender 会拿"按下点→抬起点"这段距离
                # 当框选范围，手指拖完就框出一片东西。
                pt = state.press_pt.get(hwnd)
                if pt is not None and _promoted_kind() in ("touch", "mouse"):
                    lparam = ((int(pt[1]) & 0xFFFF) << 16) | (int(pt[0]) & 0xFFFF)
                    state.pinned += 1
                    if msg == WM_LBUTTONUP and state.dragging:
                        # 拖动结束时把系统光标也放回按下点：GHOST 有些路径用
                        # 光标位置算事件坐标，只改 lParam 不够稳。
                        sp = wintypes.POINT(int(pt[0]), int(pt[1]))
                        if user32.ClientToScreen(ctypes.c_void_p(hwnd), ctypes.byref(sp)):
                            user32.SetCursorPos(sp.x, sp.y)
    except Exception:  # 回调里绝不允许异常逃逸
        pass

    if old:
        return user32.CallWindowProcW(ctypes.c_void_p(old), ctypes.c_void_p(hwnd),
                                      msg, wparam, lparam)
    return user32.DefWindowProcW(ctypes.c_void_p(hwnd), msg, wparam, lparam)


# 全局唯一回调；用 hwnd 从 _old_procs 里找原过程
_wndproc = WNDPROC(_dispatch) if IS_WINDOWS else None


# ------------------------------------------------------------ window lookup --
def _iter_blender_windows():
    pid = os.getpid()
    found = []

    @WNDENUMPROC
    def _cb(hwnd, _lparam):
        proc_id = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(proc_id))
        if proc_id.value != pid:
            return 1
        if not user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            return 1
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(ctypes.c_void_p(hwnd), buf, 256)
        rect = wintypes.RECT()
        user32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if buf.value == "GHOST_WindowClass" or (w > 200 and h > 150):
            found.append(int(hwnd))
        return 1

    user32.EnumWindows(_cb, 0)
    return found


def _set_touch_feedback(hwnd, enabled):
    """按窗口开关系统自带的触摸手势反馈，返回成功项数。

    为什么需要它：Windows 对自己的触摸手势（点击、双击、长按、长按后右键）
    会在窗口上叠一层视觉反馈——按住不动时冒出来的那个方块就是
    FEEDBACK_TOUCH_PRESSANDHOLD。Blender 的窗口在系统眼里是"支持触摸、
    但鼠标仍是提升出来"的老式目标，所以这套反馈照旧执行。
    本插件自己读触点、自己做手势，长按方块只会和"双指按住不动再滑"的
    起手动作打架（方块出来了，右键却被我们吞掉），于是按窗口逐项关掉；
    卸钩子时再还原成开启。
    触点可视反馈（手指下面的圆圈）不在此列：那是用户在系统设置里主动开的。
    """
    if not IS_WINDOWS or not HAS_WINDOW_FEEDBACK:
        return 0
    ok = 0
    value = wintypes.BOOL(1 if enabled else 0)
    for kind in _TOUCH_FEEDBACK_OFF:
        try:
            if user32.SetWindowFeedbackSetting(ctypes.c_void_p(hwnd), kind, 0,
                                               ctypes.sizeof(value),
                                               ctypes.byref(value)):
                ok += 1
        except Exception:
            pass
    return ok


def hook_all():
    """给所有 Blender 顶层窗口装钩子（含新开的偏好设置等窗口）。"""
    if not IS_WINDOWS:
        return 0
    n = 0
    for hwnd in _iter_blender_windows():
        if hwnd in _old_procs:
            continue
        user32.RegisterTouchWindow(ctypes.c_void_p(hwnd), TWF_FINETOUCH)
        old = user32.SetWindowLongPtrW(ctypes.c_void_p(hwnd), GWLP_WNDPROC,
                                       ctypes.cast(_wndproc, ctypes.c_void_p))
        if not old:
            log.warning("SetWindowLongPtrW 失败 hwnd=%s err=%s", hwnd,
                        ctypes.get_last_error())
            continue
        _old_procs[hwnd] = old
        _hooked[hwnd] = _wndproc
        n += 1
        muted = _set_touch_feedback(hwnd, False)
        log.info("已挂钩窗口 hwnd=0x%X（系统手势反馈关掉 %d 项）", hwnd, muted)
    return n


def unhook_all():
    if not IS_WINDOWS:
        return
    for hwnd, old in list(_old_procs.items()):
        try:
            if user32.IsWindow(ctypes.c_void_p(hwnd)):
                user32.SetWindowLongPtrW(ctypes.c_void_p(hwnd), GWLP_WNDPROC,
                                         ctypes.c_void_p(old))
                _set_touch_feedback(hwnd, True)   # 还原系统手势反馈
        except Exception:
            pass
        _old_procs.pop(hwnd, None)
        _hooked.pop(hwnd, None)
    if STATE is not None:
        STATE.contacts.clear()
        STATE.deferred_down = None
        STATE.deferred_up = None
        STATE.deferred_pos = None


def prune():
    """清掉已经销毁的窗口句柄。"""
    for hwnd in list(_old_procs):
        if not user32.IsWindow(ctypes.c_void_p(hwnd)):
            _old_procs.pop(hwnd, None)
            _hooked.pop(hwnd, None)


def hooked_count():
    return len(_old_procs)


def current_client_size():
    """当前主窗口客户区尺寸（物理像素）。用来把 UI 坐标换算成触摸坐标。"""
    if not IS_WINDOWS:
        return (0, 0)
    best = (0, 0)
    for hwnd in list(_old_procs):
        w, h = client_size_of(hwnd)
        if w * h > best[0] * best[1]:
            best = (w, h)
    return best


def client_size_of(hwnd):
    rect = wintypes.RECT()
    if user32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
        return (max(1, rect.right - rect.left), max(1, rect.bottom - rect.top))
    return (0, 0)


def hooked_windows():
    """[(hwnd, (cw, ch))]，供 bpy 侧逐窗口算 3D 画布矩形。"""
    return [(hwnd, client_size_of(hwnd)) for hwnd in list(_old_procs)]


def main_hwnd():
    """面积最大的那个窗口当主窗口；其余（弹出菜单、对话框、渲染预览）都不算。"""
    best = None
    best_area = 0
    for hwnd in list(_old_procs):
        w, h = client_size_of(hwnd)
        if w * h > best_area:
            best_area = w * h
            best = hwnd
    return best


def overlay_rects(main):
    """主窗口客户区里，被其它 Blender 窗口（弹出菜单、对话框、子窗口）盖住的矩形。

    弹出菜单在 Blender 里是自己的窗口（有的是子窗口），它可能正压在 3D 画布上。
    把这些矩形当作排除区，触摸落上去就不会被当成立势，照常点击。
    """
    if not IS_WINDOWS or not main:
        return []
    out = []
    pid = os.getpid()

    def _cb(h, _lparam):
        try:
            if h == main or not user32.IsWindowVisible(ctypes.c_void_p(h)):
                return 1
            proc_id = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(ctypes.c_void_p(h), ctypes.byref(proc_id))
            if proc_id.value != pid:
                return 1
            # 只认 Blender 自己的窗口（主窗口/弹出菜单/对话框/偏好设置都是 GHOST 类）。
            # 触摸驱动、输入法、工具提示这类浮层不是能点的界面，可它们常常正好
            # 压在视口右下角（例如数位板驱动的 PalmInputUIStatus），当成遮挡
            # 就会让那一块三角区彻底没手势。
            buf = ctypes.create_unicode_buffer(128)
            if (not user32.GetClassNameW(ctypes.c_void_p(h), buf, 128)
                    or not buf.value.startswith("GHOST_")):
                return 1
            ex = user32.GetWindowLongW(ctypes.c_void_p(h), GWL_EXSTYLE) & 0xFFFFFFFF
            if ex & (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE):
                return 1       # 透明穿透/不激活的浮层收不到点击，别拿来挡画布
            r = wintypes.RECT()
            if not user32.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(r)):
                return 1
            if r.right - r.left < 4 or r.bottom - r.top < 4:
                return 1
            p0 = wintypes.POINT(r.left, r.top)
            p1 = wintypes.POINT(r.right, r.bottom)
            user32.ScreenToClient(ctypes.c_void_p(main), ctypes.byref(p0))
            user32.ScreenToClient(ctypes.c_void_p(main), ctypes.byref(p1))
            out.append((float(p0.x), float(p0.y), float(p1.x), float(p1.y)))
        except Exception:
            pass
        return 1

    cb = WNDENUMPROC(_cb)
    user32.EnumWindows(cb, 0)
    user32.EnumChildWindows(ctypes.c_void_p(main), cb, 0)
    return out
