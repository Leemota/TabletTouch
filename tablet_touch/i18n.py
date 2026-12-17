"""界面文案对照表：源字符串是中文，这里给出 en_US 的英文。

用法：
* Blender 会自动翻译 RNA 文案——面板 `bl_label`、操作符 `bl_label/bl_description`、
  属性 `name/description`、以及 `layout.label(text=…)` / `layout.operator(text=…)`
  这些 `text=` 参数。只要把中文原样写在代码里，再把对照条目放进 _STRINGS 就行。
* 代码里自己拼出来的字符串（模板 + format、report 消息）交给 `t()` 包一层。

注册/注销在包里的 register()/unregister() 里做一次；语言不是英语时查不到对照，
原样显示中文，没有额外开销。
"""

import bpy

_CTX = "*"

# 中文原文 -> 英文译文
_STRINGS = {
    # ---------------------------------------------------------- 偏好设置：开关
    "启用手势": "Enable gestures",
    "关闭后立刻卸掉窗口钩子，等同于没装":
        "Turning this off unhooks the window procedure at once, as if the add-on "
        "were not installed.",
    "拦截触摸": "Intercept touch",
    "开启后，落在 3D 视图里的触摸只做手势：不再产生点击、不会选中物体、"
    "也不会弹出菜单；面板、工具栏等界面上的触摸照常可用":
        "When on, touch inside the 3D viewport only performs gestures: no clicks, "
        "no selection, no menus. Touch on panels, the toolbar and other UI still "
        "works normally.",
    "同时拦截指针消息": "Also intercept pointer messages",
    "备用开关。手指被提升成鼠标消息这条路已经拦住了；如果实机仍然能"
    "点选物体，说明这台机器的点击来自 Windows Ink 指针消息，再打开它。"
    "打开后若手势失灵就关回去":
        "Fallback switch. The promoted mouse path is already blocked; if the "
        "machine can still select objects, its clicks come from Windows Ink "
        "pointer messages, so turn this on. If gestures stop working, turn it "
        "back off.",
    "只在落笔处绘制": "Paint only where the stroke starts",
    "纹理绘制时，在落笔瞬间按笔刷大小检测笔尖附近的网格面并自动打开「面选择遮罩」，"
    "整笔只画这几个面，不会画到屏幕上重叠的远处网格；勾选本项时会自动关闭一次视口叠加层"
    "（避免面遮罩的白色蒙版晃眼），之后可自行重新打开，不会再被强行关闭；抬笔恢复选区，悬停时不做检测":
        "In Texture Paint, at pen-down the brush footprint is sampled and only the "
        "nearby hit faces (same depth band) are masked through Face Selection "
        "Masking, so the stroke never touches distant surfaces that overlap on "
        "screen. Checking the option turns viewport overlays off once (to avoid "
        "Blender's white face-mask flash); you can turn them back on manually "
        "afterwards and they will not be forced off again. The mask is restored "
        "on pen-up, and nothing is ray-cast while hovering.",

    # ---------------------------------------------------------- 偏好设置：速度
    "平移速度": "Pan speed",
    "1 指拖动的跟手倍率": "Follow ratio for one-finger panning.",
    "缩放速度": "Zoom speed",
    "旋转速度": "Orbit speed",
    "双指滑动时质心每移动一个像素转多少弧度（0.005 约 0.29°/px）":
        "Radians per pixel of centroid travel when two fingers slide "
        "(0.005 ≈ 0.29°/px).",

    # ---------------------------------------------------------- 偏好设置：其他
    "手掌过滤": "Palm filter",
    "接触面积（像素²）超过它的触点忽略；0 = 不过滤。手掌一般是几千以上":
        "Contacts whose area (px²) exceeds this value are ignored; 0 = no "
        "filtering. A palm is usually several thousand.",
    "吞掉触摸产生的假鼠标": "Swallow synthetic mouse",
    "触摸会被 Windows 提升成左键消息，开启后这些假消息被吞掉，避免手指按下时误选中物体":
        "Windows promotes touch to left-button messages. When on, those synthetic "
        "messages are swallowed so a finger press does not select objects.",
    "吞掉长按右键": "Swallow press-and-hold right click",
    "手指按住不动时 Windows 会合成一次右键（在 Blender 里会弹右键菜单、打断拖动）。"
    "开着时，画布上的这次长按右键被吞掉":
        "Holding a finger still makes Windows synthesise a right click, which "
        "opens menus and interrupts drags in Blender. When on, that click is "
        "swallowed over the viewport.",
    "写调试日志": "Write debug log",
    "把钩子状态和触点统计写到临时目录的 tablet_touch.log":
        "Write hook state and contact statistics to tablet_touch.log in the "
        "temp directory.",
    "拖动结束后还原选中": "Restore selection after drag",
    "手指按下会被系统当成一次左键点击（弹出菜单/按钮/gizmo 就靠它）。"
    "开着时，一次拖动结束后把那次点选撤销，带动画就只改视角、不改选择":
        "A finger press is seen by the system as a real left click (that is how "
        "menus, buttons and gizmos work). When on, the selection made by that "
        "click is rolled back after a drag, so dragging only moves the view.",
    "侧栏也认手势": "Sidebar gestures",
    "侧栏（N 面板）那一条在视口右边缘，默认不响应手势，看起来就是一条死区。"
    "开启后，在侧栏上用两根手指同样能缩放、滑动环绕；单指仍然只是点面板":
        "The sidebar (N panel) strip sits on the right edge of the viewport and "
        "does not respond to gestures by default, which makes it look dead. "
        "When on, two fingers there also zoom and orbit; one finger still taps "
        "the panel.",
    "侧栏单指也平移": "Single-finger pan on sidebar",
    "再把侧栏上的单指也算成平移手势。代价：手指拖拾色器/滑条时视角会跟着动，"
    "一般不需要开":
        "Also count one finger on the sidebar as panning. Cost: dragging the "
        "colour picker or a slider moves the view too, which is usually not "
        "wanted.",
    "笔取色按键": "Pen pick button",
    "按下笔上这个键 = 取色：把笔尖下那个像素的颜色写进前景/背景色，"
    "同时吞掉这次按键（不会弹右键菜单）。按不到就打开「写调试日志」，"
    "日志里会打印笔实际发出的按键名":
        "Pressing this pen button picks the colour under the tip into the "
        "foreground/background colour, and the press itself is swallowed (no "
        "context menu). If it does not trigger, turn on the debug log — it "
        "prints the button name the pen actually sends.",
    "任意笔按键": "Any pen button",
    "笔尖以外的任何键（侧键、第三键）按下就取色":
        "Picking starts when any button other than the tip is pressed.",
    "侧键（右键）": "Side button (right)",
    "Windows 上最常见的笔侧键映射": "The most common pen side-button mapping on Windows.",
    "第三键（中键）": "Third button (middle)",
    "笔上的第三个按键映射成中键时选这个":
        "Choose this when the pen's third button is mapped to the middle button.",
    "X 键 1": "X button 1",
    "笔键映射成鼠标 XBUTTON1 时选这个":
        "Choose this when the pen button is mapped to mouse XBUTTON1.",
    "X 键 2": "X button 2",
    "笔键映射成鼠标 XBUTTON2 时选这个":
        "Choose this when the pen button is mapped to mouse XBUTTON2.",
    "关闭": "Off",
    "不做取色": "No colour picking.",

    # ------------------------------------------------------------ 偏好设置面板
    "已挂钩窗口：{}": "Hooked windows: {}",
    "仅 Windows 支持": "Windows only",
    "已拦截触摸派生鼠标：{}": "Touch-derived mouse messages intercepted: {}",
    "日志：{}": "Log: {}",

    # ---------------------------------------------------------------- 操作符
    "重新挂钩": "Re-hook",
    "重新扫描 Blender 窗口并安装触摸钩子（新开过窗口时用）":
        "Rescan Blender's windows and install the touch hook (use it after a new "
        "window appears).",
    "挂钩窗口 {} 个": "{} windows hooked",
    "手势自检": "Gesture self-test",
    "用合成位移依次演示平移/缩放/环绕，验证数学部分是否正常，结束后还原视角":
        "Replays pan, zoom and orbit with scripted motion to verify the maths, "
        "then restores the view.",
    "请在 3D 视图里运行": "Run this from a 3D viewport",
    "找不到 3D 视图区域": "3D viewport region not found",
    "区域没有 3D 视图数据": "This area has no 3D view data",
    "自检中：平移 → 缩放 → 环绕，结束后自动还原":
        "Self-test: pan → zoom → orbit; the view is restored afterwards",

    # ------------------------------------------------------------ 侧栏 N 面板
    "触屏工具": "Touch Tools",
    "撤销": "Undo",
    "撤销上一步（等同于 Ctrl+Z）": "Undo the last step (same as Ctrl+Z).",
    "重做": "Redo",
    "重做刚撤销的一步（等同于 Ctrl+Shift+Z）":
        "Redo the step just undone (same as Ctrl+Shift+Z).",
    "选择要编辑的颜色": "Choose the colour to edit",
    "点哪个，上面的拾色器就编辑哪个颜色":
        "The colour you press is the one the picker above edits.",
    "前景色": "Foreground colour",
    "第 3 行的拾色器编辑前景色": "The picker edits the foreground colour.",
    "背景色": "Background colour",
    "第 3 行的拾色器编辑背景色": "The picker edits the background colour.",
    "激活的颜色": "Active colour",
    "前景": "FG",
    "背景": "BG",
    "色相": "Hue",
    "饱和度": "Saturation",
    "明度": "Value",
}


def t(msgid):
    """当前界面语言下的文案；没有对照（比如中文界面）就原样返回。"""
    try:
        return bpy.app.translations.pgettext_iface(msgid)
    except Exception:
        return msgid


def register(domain):
    """domain 取插件包名（tablet_touch）。重复注册先注销一次，热重载才不会报错。"""
    try:
        bpy.app.translations.unregister(domain)
    except Exception:
        pass
    try:
        bpy.app.translations.register(domain, {
            "en_US": {(_CTX, zh): en for zh, en in _STRINGS.items()},
        })
    except Exception:
        pass


def unregister(domain):
    try:
        bpy.app.translations.unregister(domain)
    except Exception:
        pass
