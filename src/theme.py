"""界面主题：暗色/浅色样式表，以及系统深浅色判断。

主题是纯装饰：任何一步失败都只该"这层样式没上成"，不能影响程序启动。
所以系统主题判断、样式表应用、占位色设置全都自带兜底。
"""

from PyQt5.QtCore import QEvent, QObject, QPointF, Qt
from PyQt5.QtGui import QColor, QGuiApplication, QPainter, QPalette, QPolygonF
from PyQt5.QtWidgets import (
    QComboBox,
    QDialog,
    QMainWindow,
    QProxyStyle,
    QStyle,
    QStyleOptionComboBox,
)

# 浅色基本用 Qt 默认样式。这一条是例外：序号槽（垂直表头）在最后一行下方的
# 空白区，Qt 默认刷的是表头那种浅灰，表格空白区是白的，于是序号槽会拖一条
# 更深色的竖条到底部。显式跟表格对齐，接缝就没了。
# 水平表头铺满列宽（商品名那列是 Stretch），用不到这条。
LIGHT_QSS = """
QHeaderView {
    background-color: #ffffff;
}
"""

TOOLTIP_DELAY_MS = 2000  # 悬停多久才弹提示（Qt 默认约 0.7 秒）

# 近期成交高亮色的兜底。与 config.DEFAULTS["deal_highlight_color"] 同值：
# 那边是「默认配置」，这边是「配置给的色认不出来时的最后一道」，各守一层。
DEAL_HIGHLIGHT_COLOR = "#e07000"

# 次要信息的弱化色（「原价」列用它跟现价拉开层次）。深浅各一档：
# 白底上要比正文浅但仍读得出，暗底上反过来要比正文暗一档但不能糊成一团。
MUTED_COLOR_LIGHT = "#6e7781"
MUTED_COLOR_DARK = "#85878e"

# 涨跌色：红涨绿跌。深浅各一套——暗色底下纯红（#c62828）几乎沉进背景里，
# 得提亮到粉红才读得出；绿色同理。
PRICE_UP_COLOR_LIGHT = "#c62828"
PRICE_DOWN_COLOR_LIGHT = "#1a7f37"
PRICE_UP_COLOR_DARK = "#ff7b72"
PRICE_DOWN_COLOR_DARK = "#3fb950"

# 收藏那格的实心星色：黄。深浅各一档——浅色底下偏亮的黄在白底上会糊掉，
# 暗色底下偏暗的黄又沉进背景里，两边都得挑一档才看得清。
FAVORITE_COLOR_LIGHT = "#d99500"
FAVORITE_COLOR_DARK = "#f0c419"

# 总结窗口里可点的商品名（见 app._name_html）。深浅各一档，跟正文有区别但别抢眼：
# 它是一条"跳到表格那一行"的入口，不是警告也不是价格信号
LINK_COLOR_LIGHT = "#0b62c4"
LINK_COLOR_DARK = "#6cb6ff"

# 「自营」徽标的底色。深浅共用一个粉：它是品牌色，不该随主题漂移。
# 比会员购原版 #fb7299 压暗了一档——白字压在原版上只有 2.6:1（读不清），
# 这一档是 4.5:1，刚好够 WCAG 对小字的底线
SELF_BADGE_COLOR = "#d6396f"

DARK_QSS = """
QWidget {
    background-color: #1e1f22;
    color: #e3e3e3;
}
QTableWidget {
    background-color: #26272b;
    alternate-background-color: #2b2d31;
    gridline-color: #3a3c42;
    selection-background-color: #3d5a80;
    selection-color: #ffffff;
}
QTableWidget::item {
    padding: 2px;
}
QHeaderView {
    /* 序号槽在最后一行下方的空白区：不显式指定的话会刷成 QWidget 那层底色，
       比表格空白区深，于是序号槽拖一条深色竖条到底部 */
    background-color: #26272b;
}
QHeaderView::section {
    background-color: #2f3136;
    color: #dcdcdc;
    padding: 4px;
    border: none;
    border-right: 1px solid #3a3c42;
    border-bottom: 1px solid #3a3c42;
}
QTableCornerButton::section {
    background-color: #2f3136;
    border: none;
}
QTabWidget::pane {
    /* 内容区那一圈边框。不写的话由原生样式自己画，颜色跟暗色对不上 */
    border: 1px solid #3a3c42;
    top: -1px;  /* 页签压住上面那条线，接缝处不留双线 */
}
QTabBar::tab {
    /* 页签是子控件，拿不到 QWidget 那层的底色，而是由原生样式（Windows 那套）
       自己画成浅色；字色却照 QWidget 走 #e3e3e3，于是深色下成了白底白字。
       这里显式给全底色和字色，样式表一旦接手，原生样式就不画了 */
    background-color: #2f3136;
    color: #c9cbd1;
    padding: 6px 16px;
    border: 1px solid #3a3c42;
    border-bottom: none;
    border-top-left-radius: 4px;
    border-top-right-radius: 4px;
    margin-right: 2px;
}
QTabBar::tab:selected {
    background-color: #1e1f22;  /* 跟内容区同色，看着是一整页 */
    color: #e3e3e3;
}
QTabBar::tab:hover:!selected {
    background-color: #3d4046;
}
QTabBar::tab:!selected {
    margin-top: 3px;  /* 没选中的矮一截，选中的那页像抽屉拉出来 */
}
QPushButton {
    background-color: #33353a;
    color: #e3e3e3;
    border: 1px solid #4a4d55;
    border-radius: 4px;
    padding: 5px 14px;
}
QPushButton:hover {
    background-color: #3d4046;
}
QPushButton:pressed {
    background-color: #2a2c31;
}
QPushButton:checked {
    /* 筛选栏那几个条件开关：勾上时要一眼看得出来，不靠原生样式那点差别 */
    background-color: #3d5a80;
    border-color: #6cb6ff;
    color: #ffffff;
}
QPushButton:disabled {
    color: #7a7d85;
    border-color: #3a3c42;
}
QLabel {
    background: transparent;
}
QLineEdit {
    /* 设预期价格那个输入框。不给边框的话，输入框底色跟 QWidget 那层的对话框
       底色一模一样，看上去就只剩两行字，看不出哪儿能填 */
    background-color: #26272b;
    color: #e3e3e3;
    border: 1px solid #4a4d55;
    border-radius: 4px;
    padding: 4px;
    selection-background-color: #3d5a80;
    selection-color: #ffffff;
}
QLineEdit:focus {
    border-color: #3d5a80;
}
QPlainTextEdit, QTextEdit {
    /* QTextEdit 用在抓取总结窗口里（渲染 HTML 明细表），配色与输入框一致 */
    background-color: #26272b;
    color: #e3e3e3;
    border: 1px solid #4a4d55;
    border-radius: 4px;
    padding: 4px;
}
QComboBox {
    /* 设置窗口里「抓取范围」那个下拉框。跟输入框一个路子：不写这段，框身就交给
       原生样式画（Windows 上是一块白底），而字色照 QWidget 走 #e3e3e3——
       深色下白底白字。量过：不写这条时同一个框在 Fusion 与 windowsvista 下
       画出来的底色不一样（45 对 34），说明是原生样式在画 */
    background-color: #26272b;
    color: #e3e3e3;
    border: 1px solid #4a4d55;
    border-radius: 4px;
    padding: 3px 6px;
}
QComboBox:focus {
    border-color: #3d5a80;
}
QComboBox::drop-down {
    /* 右边那一格。只写上面那条 QComboBox 的话，这一格仍归原生样式（Windows 上
       是一块浅色按钮），深色底下格外扎眼；写了这条才轮到样式表接手。
       代价是原生样式不再被问到箭头，得由 ComboBox 自己画——见那个类 */
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 20px;
    border: none;
    background: transparent;
}
QComboBox QAbstractItemView {
    /* 弹出来的那份列表是另一个窗口，拿不到 QComboBox 这层的底色，得单独写。
       不写的话选中那行还是系统那套亮蓝高亮，深色底下很跳 */
    background-color: #26272b;
    color: #e3e3e3;
    border: 1px solid #4a4d55;
    selection-background-color: #3d5a80;
    selection-color: #ffffff;
    outline: none;
}
QToolTip {
    background-color: #2f3136;
    color: #e3e3e3;
    border: 1px solid #4a4d55;
}
QScrollBar:vertical {
    background: #26272b;
    width: 12px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #4a4d55;
    border-radius: 6px;
    min-height: 30px;
}
QScrollBar::handle:vertical:hover {
    background: #5a5e66;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    background: #26272b;
    height: 12px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #4a4d55;
    border-radius: 6px;
    min-width: 30px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}
"""


def system_uses_dark() -> bool:
    """判断系统当前是否为暗色主题（Windows 读注册表，其他系统/失败时按浅色）。

    注册表项缺失、被裁剪、值被写成别的类型都可能出现，
    这里只认 0 / 1 两种取值，认不出来就当浅色——启动路径不能因为主题判断崩掉。
    """
    try:
        import winreg
    except ImportError:
        return False

    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        )
        with key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
    except OSError:  # 键不存在 / 没权限（老系统、被裁剪的精简版）
        return False
    except Exception as err:  # 注册表被写坏时可能抛别的（如类型错误）
        print(f"[theme] 读取系统主题失败：{err}")
        return False

    if isinstance(value, bool):  # bool 是 int 的子类，先按布尔语义走
        return not value
    if isinstance(value, int):
        return value == 0
    return False  # 字符串等认不出来的值一律按浅色


def qss_for(dark: bool) -> str:
    return DARK_QSS if dark else LIGHT_QSS


# Windows 的标题栏默认由系统画，样式表管不到。暗色主题下它仍是白的，像在
# 深色窗口上贴了一条白纸。这里用 DWM 的「沉浸式暗色」属性把它一起压暗。
# 20 是 Win10 2004+ / Win11 的值，19 是更老的 Win10；逐个试，成功就停。
DARK_TITLE_BAR_ATTRIBUTES = (20, 19)
_dark_title_bar_filter = None


def _is_windows() -> bool:
    """当前 Qt 平台是不是 Windows 的原生窗口（offscreen 等测试平台直接跳过）。"""
    try:
        return QGuiApplication.platformName().startswith("windows")
    except Exception:
        return False


def _set_dwm_attribute(hwnd, attribute, value) -> bool:
    """调一次 DwmSetWindowAttribute；成功（HRESULT 为 0）返回 True。

    DwmSetWindowAttribute 在「没开桌面合成 / 老系统」上会失败，这是预期内的：
    调用方只当标题栏没上成色，不影响窗口本身。
    """
    try:
        import ctypes

        function = ctypes.windll.dwmapi.DwmSetWindowAttribute
        # 不写 argtypes 的话，64 位下 HWND 会按 c_int 截断，句柄直接传错
        function.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
        ]
        function.restype = ctypes.c_long
        data = ctypes.c_int(value)
        result = function(
            ctypes.c_void_p(hwnd), attribute, ctypes.byref(data), ctypes.sizeof(data)
        )
        return result == 0
    except Exception as err:  # 非 Windows、dwmapi 缺失、句柄已销毁……
        print(f"[theme] 设置标题栏配色失败：{err}")
        return False


def apply_dark_title_bar(window, dark: bool) -> bool:
    """把窗口的原生标题栏刷成暗色/浅色；Windows 以外或失败时安静跳过。

    必须等窗口有原生句柄（`winId()`）之后才能调，所以主要挂在 Show 事件上；
    换主题时对已经开着的窗口再补一遍。
    """
    if window is None or not _is_windows():
        return False
    try:
        hwnd = int(window.winId())
    except (RuntimeError, TypeError, ValueError) as err:
        print(f"[theme] 取窗口句柄失败：{err}")
        return False
    if not hwnd:
        return False
    value = 1 if dark else 0
    for attribute in DARK_TITLE_BAR_ATTRIBUTES:
        if _set_dwm_attribute(hwnd, attribute, value):
            return True
    return False


class _DarkTitleBarFilter(QObject):
    """给每个新出现的窗口补标题栏配色：窗口 Show 的时候原生句柄才靠谱。"""

    def __init__(self):
        super().__init__()
        self.dark = False

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Show and isinstance(obj, (QDialog, QMainWindow)):
            apply_dark_title_bar(obj, self.dark)
        return False


def install_dark_title_bar(app, dark: bool):
    """装一次全局过滤器，并让已经开着的窗口立刻跟着主题走。"""
    global _dark_title_bar_filter

    if app is None or not hasattr(app, "installEventFilter") or not _is_windows():
        return
    try:
        if _dark_title_bar_filter is None:
            _dark_title_bar_filter = _DarkTitleBarFilter()
            app.installEventFilter(_dark_title_bar_filter)
        _dark_title_bar_filter.dark = dark
        # 隐藏的窗口不用管：Show 的时候过滤器会补上，也省得提前造原生句柄
        for widget in app.topLevelWidgets():
            if isinstance(widget, (QDialog, QMainWindow)) and widget.isVisible():
                apply_dark_title_bar(widget, dark)
    except Exception as err:  # 对象已销毁（RuntimeError）等：配色没上成不影响使用
        print(f"[theme] 安装标题栏配色失败：{err}")


def deal_highlight_color(text) -> QColor:
    """把配置里的「近期成交」高亮色解析成 QColor；认不出来退回默认色。

    config 那边只校验了「长得像个颜色」（#rrggbb 或纯字母），像
    "orangejuice" 这种过了形状校验、其实并不存在的颜色名归这里兜住——
    否则表格里会静默少掉一处高亮，用户还以为是功能没生效。
    """
    if isinstance(text, str):
        color = QColor(text.strip())
        if color.isValid():
            return color
    print(f"[theme] 无法识别的成交高亮色 {text!r}，已退回 {DEAL_HIGHLIGHT_COLOR}")
    return QColor(DEAL_HIGHLIGHT_COLOR)


def muted_color(dark: bool) -> QColor:
    """次要信息的弱化色（「原价」这类"有就行、别抢眼"的内容用它）。"""
    return QColor(MUTED_COLOR_DARK if dark else MUTED_COLOR_LIGHT)


def button_text_color(dark: bool) -> QColor:
    """按钮正文的颜色，跟两套 QSS 里 QPushButton 的 color 对齐。

    给自绘图标用（筛选栏展开/收起按钮前面的三角形）：图标不跟着 QSS 的文字色走，
    得按当前主题自己取。
    """
    return QColor("#e3e3e3" if dark else "#000000")


def section_bg_color(dark: bool) -> QColor:
    """分类表头行的底色：比普通行略深/略浅一档，像一条分组带。"""
    return QColor("#2f3136" if dark else "#eef1f5")


def section_text_color(dark: bool) -> QColor:
    """分类表头行的字色：正文色，不用弱化色，表头要能一眼扫到。"""
    return QColor("#e3e3e3" if dark else "#30343b")


def self_badge_color() -> QColor:
    """「自营」徽标的底色（不随主题变，见 SELF_BADGE_COLOR）。"""
    return QColor(SELF_BADGE_COLOR)


def price_delta_color(change: int, dark: bool) -> QColor:
    """价格涨跌那一小段的颜色：涨红、跌绿。

    持平（change == 0）走弱化色：没有方向可指的时候用红绿只会误导人。
    其他认不出来的值也一并按持平处理。
    """
    if change > 0:
        return QColor(PRICE_UP_COLOR_DARK if dark else PRICE_UP_COLOR_LIGHT)
    if change < 0:
        return QColor(PRICE_DOWN_COLOR_DARK if dark else PRICE_DOWN_COLOR_LIGHT)
    return muted_color(dark)


def expected_reached_color(dark: bool) -> QColor:
    """现价跌到预期价以下时，「预期价格」那格的颜色：跟跌色同一个绿。

    到价就是"便宜到位了"，方向和降价一致，没必要另调一个色。单写一个函数只是
    让调用处读起来是「到价色」而不是「跌色」——颜色本身仍然只有
    PRICE_DOWN_COLOR 一处定义，改配色时不会漏掉这一格。
    """
    return price_delta_color(-1, dark)


def below_average_color(dark: bool) -> QColor:
    """现价低于近 30 天均价时，「30日均价」那格的颜色：跟跌色同一个绿。

    与 expected_reached_color 同一个路子：便宜到位了，方向跟降价一致，没必要
    另调一个色。单写一个函数只是让调用处读的是「比均价低」而不是「跌了」——
    颜色本身仍然只有 PRICE_DOWN_COLOR 一处定义，改配色时不会漏掉这一格。
    """
    return price_delta_color(-1, dark)


def link_color(dark: bool) -> QColor:
    """总结窗口里可点商品名的颜色（见 app._name_html）：看得出能点，又不抢眼。"""
    return QColor(LINK_COLOR_DARK if dark else LINK_COLOR_LIGHT)


def favorite_color(dark: bool, filled: bool) -> QColor:
    """「收藏」那格的星色：收藏了给实心黄星，没收藏给空心灰星。

    空心那颗用 muted_color：它跟「原价」「没到价的预期价」是同一档——"有就行、
    别抢眼"。一屏里没收藏的空心星占大多数，不该比商品名还显眼。
    """
    if not filled:
        return muted_color(dark)
    return QColor(FAVORITE_COLOR_DARK if dark else FAVORITE_COLOR_LIGHT)


def lowest_color(dark: bool) -> QColor:
    """现价就是史低价时，「史低价」那格的颜色：跟跌色同一个绿。

    与 expected_reached_color / below_average_color 同一个路子：便宜到位了，
    方向跟降价一致，没必要另调一个色。单写一个函数只是让调用处读的是「史低价」
    而不是「比均价低」——颜色本身仍然只有 PRICE_DOWN_COLOR 一处定义。
    """
    return price_delta_color(-1, dark)


def error_color(dark: bool) -> QColor:
    """表单里出错提示的颜色：跟「涨」同一个红。

    单写一个函数只是让调用处读的是「出错」而不是「涨了」——颜色本身仍然只有
    PRICE_UP_COLOR_* 一处定义（与 lowest_color 一个路子）。
    """
    return price_delta_color(1, dark)


def success_color(dark: bool) -> QColor:
    """「成了」那一句的颜色：跟「跌」同一个绿（见设置窗口里的 webhook 测试结果）。

    与 lowest_color 一个路子：单写一个函数只是让调用处读的是「成功」而不是「跌了」
    ——颜色本身仍然只有 PRICE_DOWN_COLOR 一处定义。
    """
    return price_delta_color(-1, dark)


def trend_low_color(dark: bool) -> QColor:
    """走势图里本机每天看到的最低在售价：绿，跟「跌价/史低」同一个方向。"""
    return price_delta_color(-1, dark)


def trend_lowest_color(dark: bool) -> QColor:
    """走势图里史低价的参考线：橙。

    它跟每日最低价的绿线是同一条价位的两个说法（一个是这根横线，一个是那条
    折线），同色就会在两边重合时糊成一根；换成橙之后按颜色就分得开，
    画的时候也压在绿线下面（见 trend_dialog.paintEvent）。
    """
    return QColor("#ff9f45" if dark else "#e07000")


def trend_official_color(dark: bool) -> QColor:
    """走势图里已与官方逐日数据对上的均价与成交量：粉。"""
    return QColor("#ff6faa" if dark else "#e83e8c")


def trend_local_color(dark: bool) -> QColor:
    """走势图里本机整理、尚未复核的均价与成交量：灰。"""
    return muted_color(dark)


def trend_volume_color(dark: bool) -> QColor:
    """走势图里官方已公布的成交量柱：蓝，跟粉色的官方均价线分开。"""
    return QColor("#5aa9ff" if dark else "#2474d1")


def trend_grid_color(dark: bool) -> QColor:
    """走势图的网格与坐标轴：弱化色再压一档。"""
    color = muted_color(dark)
    color.setAlpha(90)
    return color


def style_placeholder(widget, dark: bool):
    """给输入框的占位文字（灰字）上色。

    占位文字走的是 QPalette.PlaceholderText，样式表管不到；
    不显式设的话暗色主题下会跟着正文色走，几乎看不出是提示。
    """
    if widget is None or not hasattr(widget, "setPalette"):
        return  # 传进来的不是控件（None / 假对象）时静静跳过
    color = "#7a7d85" if dark else "#9aa0a6"  # 暗色这档与禁用按钮文字同色
    palette = widget.palette()
    palette.setColor(QPalette.PlaceholderText, QColor(color))
    widget.setPalette(palette)


# 下拉框右边那颗箭头由 ComboBox 自己画（原因见那个类）。颜色跟框里的字一致
# （DARK_QSS 里 QComboBox 的 color 就是这个值）：它是这个控件唯一的操作提示，
# 不该比字还弱。
COMBO_ARROW_COLOR = "#e3e3e3"


class ComboBox(QComboBox):
    """设置窗口里的下拉框：右边那颗箭头自己画。

    DARK_QSS 一旦写下 ::drop-down，原生样式就整格交权——这是甩掉它那块浅色按钮
    的唯一办法（只写 QComboBox 那几条的话，那一格还是它画），连箭头也一并不画了。
    两头只能选一头：不接管则那格是原生的浅色，接管则没有箭头。选后者，箭头由这里
    补上，颜色和大小就都归自己管。

    浅色主题不走这套（LIGHT_QSS 里没有下拉框规则）：那边仍是原生样式，箭头原生
    就会画，这里再画一颗就成了两颗。
    """

    ARROW_WIDTH = 9    # 箭头底边长
    ARROW_HEIGHT = 5   # 箭头高：比原生的略小一点，深色底下不显得笨重

    def __init__(self, dark=False, parent=None):
        super().__init__(parent)
        self._dark = dark

    def SetDark(self, dark: bool):
        self._dark = dark
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)  # 框身、文字、右边那一格都照样式表来
        if not self._dark:
            return
        # 画在哪一格问样式要：哪儿属 ::drop-down 是 QSS 说了算，别在这儿再写一遍
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        rect = self.style().subControlRect(
            QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxArrow, self
        )
        center = rect.center()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(COMBO_ARROW_COLOR))
        painter.drawPolygon(QPolygonF([
            QPointF(center.x() - self.ARROW_WIDTH / 2,
                    center.y() - self.ARROW_HEIGHT / 2),
            QPointF(center.x() + self.ARROW_WIDTH / 2,
                    center.y() - self.ARROW_HEIGHT / 2),
            QPointF(center.x(), center.y() + self.ARROW_HEIGHT / 2),
        ]))


class _ToolTipDelayStyle(QProxyStyle):
    """只改「悬停多久弹提示」，其余样式提示全部交还原来的样式。

    Qt 把这类延时放在 QStyle 的样式提示里（不是样式表能管的东西），
    唯一的下手处就是套一层代理样式。
    """

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.SH_ToolTip_WakeUpDelay:
            return TOOLTIP_DELAY_MS
        return super().styleHint(hint, option, widget, returnData)


_installed_style = None  # 装上的代理样式，只用来记住「装过了」（所有权归 QApplication）


def install_tooltip_delay(app):
    """拉长整个应用的悬停提示延时（拿不到 QApplication 时静默跳过）。

    和本模块其他函数一样：装不上只是「延时不生效」，不影响程序运行。

    装过没有只能自己记：设了样式表之后，Qt 会在外层再套一个内部的
    QStyleSheetStyle，app.style() 拿到的已经不是这里装的那层了。
    """
    global _installed_style

    if app is None or not hasattr(app, "setStyle") or _installed_style is not None:
        return  # 已经装过了：再包一层只会让代理链越套越长
    try:
        style = _ToolTipDelayStyle(app.style())
        app.setStyle(style)
        _installed_style = style
    except Exception as err:  # 对象已销毁（RuntimeError）等
        print(f"[theme] 设置悬停延时失败：{err}")


def apply_theme(app, dark: bool):
    """把主题应用到整个应用（拿不到 QApplication 时静默跳过）。"""
    if app is None or not hasattr(app, "setStyleSheet"):
        return
    try:
        app.setStyleSheet(qss_for(dark))
        install_dark_title_bar(app, dark)
    except Exception as err:  # 对象已销毁（RuntimeError）等：样式没上成也不影响数据
        print(f"[theme] 应用主题失败：{err}")
