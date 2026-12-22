"""市集商品价格监视器 · PyQt5 主窗口 + 轮询调度。

启动流程：
1. 读取 watchlist.txt，并让缓存库严格跟随清单（缺的补、多的删）；
2. 把能显示的数据（名称、缩略图、clusterID）摆上表格；
3. 点「开始抓取」（或按 F5，两者等价）时逐个抓取价格，新商品连名称、缩略图一起抓；
   抓取过程中可以「暂停抓取」（两条商品之间生效）或「停止抓取」（已抓到的保留）。
   也可以在 config.toml 里开自动抓取：按固定间隔自己跑，范围可限到收藏或售罄的商品。

与旧版 src/App.py 的关键区别：轮询放在 QThread 子线程里做，
通过信号槽把每条结果回传主线程刷新表格，避免界面假死。
"""

import html
import os
import queue
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta

from PyQt5.QtCore import (
    QEvent,
    QItemSelectionModel,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QSize,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
)
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QDrag,
    QFont,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
    QPolygonF,
)
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QShortcut,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTableWidgetSelectionRange,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import client
import config
import history_store
import links
import net
import notifier
import parser
import settings
import store
import theme
import thumbs
import trend_dialog

IMAGE_SIZE = 96  # 缩略图边长（配合 CDN 裁剪后缀减小流量）
IMAGE_SUFFIX = f"@{IMAGE_SIZE}w_{IMAGE_SIZE}h_85q.webp"
IMAGE_TIMEOUT = 10  # 单张图等多久算失败（拉图不重试：留白总比卡着强）
IMAGE_WORKERS = 8  # 同时拉几张缩略图：多了反而更慢（见 ImageFetcher 的说明）

# 双击缩略图看的大图：原图是 1280x1280、动辄 1MB 出头，720w 有 60 多 KB，
# 铺满默认大小的预览窗口（约 860）正合适，再往上放大才见糊。
# 大图也走 thumbs 的磁盘缓存：key 是带这个后缀的完整地址，跟 96 的缩略图互不覆盖
PREVIEW_SIZE = 720
PREVIEW_SUFFIX = f"@{PREVIEW_SIZE}w_{PREVIEW_SIZE}h_85q.webp"
PREVIEW_LOADING_TEXT = "正在加载大图…"
PREVIEW_FAILED_TEXT = "大图没下下来，稍后再双击试试"
NO_THUMBNAIL_TEXT = "这一行还没有缩略图，先抓取一次再双击查看"

# 预览窗口默认开多大：尽量摊开看，但不超出屏幕，也不小于一个能看的尺寸
PREVIEW_DEFAULT_SIDE = 860
PREVIEW_MIN_SIDE = 320
PREVIEW_BUTTON_ROW = 40  # 底下「关闭」那一行占的高度，从边长里留给它

ZOOM_STEP = 1.25  # 滚轮每滚一格的放大倍数
ZOOM_MAX = 4.0    # 最多放到铺满的 4 倍；720 的图再往上就是马赛克了

ROW_NUMBER_PADDING = 16  # 序号槽左右留白，免得数字贴着分隔线
SECTION_HEIGHT = 24  # 分类表头行的高度：比商品行矮，像一条分组带
CATEGORY_BAR_HEIGHT = 34  # 分类跳转按钮那一行的高度（分类关闭时整行隐藏）

# 拖拽排序时的自动滚动（见 ReorderableTable）：光标进到可视区上下这么宽的一条里就
# 自己滚，越靠边滚得越快。Qt 自带的那套在自定义 QDrag 下不生效，只能自己接管。
# 速度是"每 tick 滚多少像素"，可以带小数：一行 104px，贴边 0.6px/tick ≈ 0.2 行/秒，
# 刚进边缘 0.25px/tick ≈ 0.08 行/秒。一个 tick 攒不够一像素的零头会留到下次（见
# _on_drag_scroll），所以给 0.1 也照样滚得动，只是更慢
DRAG_SCROLL_EDGE = 40
DRAG_SCROLL_INTERVAL_MS = 30
DRAG_SCROLL_MIN_STEP = 0.25
DRAG_SCROLL_MAX_STEP = 0.6

COL_FAVORITE = 0
COL_IMG, COL_NAME, COL_PRICE, COL_LOW, COL_EXPECT, COL_REF, COL_AVG = (
    1, 2, 3, 4, 5, 6, 7
)
COL_DEAL_BASE = 8  # 成交① 占 8/9/10 三列
COL_TREND = 11  # 单击「查看」打开该商品的历史价格/成交走势窗口
COL_LINK = 12

# 没有单独的「ID」列：11 位 clusterID 横着要占一百来像素，纵着折两行也要六七十，
# 而它日常没人看——那点宽度给商品名更值。真要核对某一行是哪个商品，悬停商品名
# 那格会连 ID 一起报（见 FillRow），也可以直接看 data/watchlist.txt 里的
#「clusterId | 名称」。
HEADERS = ["收藏", "图片", "商品名", "现价", "史低价", "预期价", "原价",
           "30日均价", "成交1", "成交2", "成交3", "价格走势", "链接"]

# 表格上方的筛选栏：四个条件开关（可多选，取交集）+ 关键词预设下拉 + 搜索框。
# 键名只在这一层用，跟 config 里的 filter_keywords 没有关系
FILTER_BUTTONS = (
    ("favorite", "收藏", "只看收藏的商品"),
    ("lowest", "史低价", "只看现价等于史低价的商品（售罄不算）"),
    ("target", "低于预期价", "只看现价低于预期价的商品（没设预期价的不算）"),
    ("avg", "低于30日均价", "只看现价低于30日均价的商品（售罄不算）"),
)
FILTER_LABEL_TEXT = "筛选"
FILTER_KEYWORD_ALL_TEXT = "关键词：全部"
FILTER_SEARCH_PLACEHOLDER = "搜索商品名 / ID / 分类 / 店铺"
FILTER_CLEAR_TEXT = "清除筛选"
FILTER_EXPAND_TEXT = "展开筛选"
FILTER_COLLAPSE_TEXT = "收起筛选"
FILTER_EXPAND_ACTIVE_TEXT = "展开筛选（筛选中）"
FILTER_ARROW_SIZE = 10  # 展开/收起按钮前面那颗三角形的边长（像素）
FILTER_COUNT_TEXT = "共 {total} 件"
FILTER_COUNT_ACTIVE_TEXT = "筛选出 {shown} / {total} 件"
FILTER_COUNT_TIP = "筛选栏命中的商品件数 / 清单总件数"

PENDING_TEXT = "…"      # 等待抓取
NO_DATA_TEXT = "—"      # 无数据
CLEARED_TEXT = "--"     # 抓取开始前把价格清成这个，好看出刷到哪一行了
FAILED_TEXT = "（查询失败）"
SOLD_OUT_TEXT = "已售罄"  # 现价格的前缀：售罄时那一格装的不是市集现价

# 「预期价格」列（用户自己设的参照价，存在 watchlist.txt 里）
EXPECTED_DIALOG_TITLE = "设置预期价格"
EXPECTED_DIALOG_LABEL = "只填数字就行，显示时前面会自动加上「¥」；\n" \
                        "现价低于它时这一格会变色，留空表示不设。"
EXPECTED_HEADER_TIP = (
    "自己设的目标价：现价低于它时这一格会变绿加粗\n"
    "双击任意一行的这一格即可设置或修改，留空表示不设\n"
    "输入框里只填数字，表格里显示时会自动加上「¥」\n"
    "存在 watchlist.txt 里，跟着清单一起备份"
)
SET_EXPECTED_TIP = "双击设置预期价格"
EDIT_EXPECTED_TIP = "双击修改预期价格"

# 「30日均价」列
AVG_HEADER_TIP = (
    "接口给的近 30 天成交均价\n"
    "现价比它低时，这一格会变绿加粗——说明这会儿买比最近一个月都划算"
)

# 「收藏」列（用户自己打的标记，存在 watchlist.txt 里）
FAVORITE_ON_TEXT = "★"
FAVORITE_OFF_TEXT = "☆"
FAVORITE_ON_TIP = "点击取消收藏"
FAVORITE_OFF_TIP = "点击加入收藏"
FAVORITE_HEADER_TIP = (
    "自己打的收藏标记：单击这一格切换\n"
    "收藏的商品是实心黄星（☆ -> ★），没收藏的是空心灰星\n"
    "存在 watchlist.txt 里（行尾那段 | *），跟着清单一起备份，抓取动不了它"
)

# 自动抓取（配置项见 config.DEFAULTS 的 auto_poll_* 各项）
AUTO_SCOPE_LABELS = {"all": "全部", "favorite": "收藏", "sold_out": "售罄"}
AUTO_POLL_OFF_TEXT = "自动：关"
AUTO_POLL_LABEL_TIP = (
    "自动抓取的状态，由 config.toml 里的 auto_poll_* 各项决定\n"
    "间隔从上一轮结束算起，所以不会因为某轮抓得慢就把下一轮叠上来\n"
    "没货且近期没成交的商品会降档，按更长的降档间隔抓\n"
    "关掉时显示「自动：关」；这几项在「设置」窗口里改，改完就重挂定时器"
)
AUTO_POLL_EMPTY_TEXT = "自动抓取：本次范围内没有商品，已跳过"
AUTO_POLL_DOWNGRADED_TEXT = "自动抓取：本次范围内的商品都在降档间隔内，已跳过"

# 企业微信推送（配置项见 config.DEFAULTS 的 notify_* 八项）
# 成功那句文案由 notifier 自己发过来（见 Notifier._work），这里只管显示
NOTIFY_FAIL_PREFIX = "企业微信推送失败："

# 通知里那行标签的写法。一件商品同一轮可能同时踩中几条，全列在一行里，
# 如「恢复在售 · 创史低」——比拆成几条消息省事，也看得出一件事的分量
NOTIFY_TAG_RESTOCK = "恢复在售"
NOTIFY_TAG_TARGET = "低于预期价"
NOTIFY_TAG_LOWEST = "创史低"

# 设置窗口（内容在 settings.py 里）：按钮行最右边那个按钮。主题开关也并进了这个
# 窗口，所以按钮行上不再单留一个「暗色模式 / 浅色模式」
SETTINGS_TEXT = "设置"
SETTINGS_TIP = (
    "基本设置 / 定时抓取 / 企业微信推送三页都在这里改\n"
    "按「确定」立即生效；只把改过的项写回 config.toml，注释不会被动\n"
    "正在跑的那一轮仍用它开始时的参数"
)
# 写 config.toml 失败（文件只读、盘满）：一样都不生效，也别只改内存——
# 那样表格里的和文件里的就对不上了
SETTINGS_FAIL_TITLE = "设置没存住"
SETTINGS_FAIL_TEXT = "写 config.toml 失败，这次改的都没生效：\n{error}"
SETTINGS_NO_CHANGE_TEXT = "没有改动"

# 状态栏那行字的两个宽度（见 StatusLabel）：
#   想要的宽度封顶 700——按钮行在默认窗口（1500）下正好空出这么多，量过：现有
#   最长的那条文案（「共 N 件商品（缓存新增 x，删除 y），点「开始抓取」开始
#   查询」495px）照原样显示，再加一句推送失败的回执也还看得见开头；
#   最小宽度 120——挤到这个程度还能读出几个字，再长的文案靠省略号收尾。
# 两者都不跟文字长短走，所以文案再长也不会把窗口的最小宽度顶上去。
STATUS_PREFERRED_WIDTH = 700
STATUS_MIN_WIDTH = 120

# 「史低价」列
LOWEST_HEADER_TIP = (
    "历次抓到的现价里最低的那个\n"
    "每轮抓到更低的价就刷新，价格涨回去也不会把这个记录改高\n"
    "售罄时那一格装的是原价，不参与比较\n"
    "现价正落在史低价上（没比它贵）时，这一格会变绿加粗"
)

# 「商品名」列头：说明名字前面的徽标和下面那行小字是什么
NAME_HEADER_TIP = (
    "名字前面标着「自营」的，是会员购自己卖的\n"
    "名字下面那行小字是商家店铺名（自营商品不显示）\n"
    "店铺按会员购主商品查一次就沿用；商品被删掉的显示「未知」\n"
    "悬停在这一格上能看到完整名称、店铺和 clusterID"
)

EXPECTED_BAD_INPUT = "预期价格得是大于 0 的数字，比如 50。"
EXPECTED_BAD_TITLE = "预期价格认不出来"

# 展示时统一补的货币符号；清单里存的是数字本身（见 expected_number）。
# 用半角 ¥ 而不是全角 ￥：全角那个自带一个字宽的留白，渲染出来像「¥ 8」多塞了个空格
EXPECTED_PREFIX = "¥"
# 手写进清单的货币符号：展示前先脱掉，免得叠成「¥¥50」
_CURRENCY_CHARS = "¥￥$€"

DELTA_ROLE = Qt.UserRole + 1        # 「现价」格末尾那截涨跌（形如「↓6」）
DELTA_COLOR_ROLE = Qt.UserRole + 2  # 上面那截的颜色（随主题走，重画时重算）
DELTA_GAP = " "                     # 现价与涨跌之间空一格

STOCK_ROLE = Qt.UserRole + 3        # 涨跌后面那截剩余件数（形如「 · 3件」，间隔号带在它身上）
STOCK_COLOR_ROLE = Qt.UserRole + 4  # 上面那截的颜色（弱化色，随主题走）

# 「商品名」列（见 NameDelegate）：自营徽标 + 商品名，店名画在第二行。
# 店名不占横向空间——1280 宽的窗口里商品名列只剩约 270px，店名和名字抢同一行
# 会把名字挤掉一多半（量过：只剩 167px），而行高本来就跟着缩略图够两行
NAME_SELF_ROLE = Qt.UserRole + 5        # 是否在名字前面画「自营」徽标
NAME_SHOP_ROLE = Qt.UserRole + 6        # 第二行的店名；None 表示不画
NAME_SHOP_COLOR_ROLE = Qt.UserRole + 7  # 店名的颜色（弱化色，随主题重算）

SELF_BADGE_TEXT = "自营"
SELF_BADGE_PAD = 6       # 徽标内部左右留白
SELF_BADGE_GAP = 6       # 徽标和名字之间空多少
SELF_BADGE_HEIGHT = 17   # 徽标高：比正文字矮一点，别比商品名还抢眼
SELF_BADGE_RADIUS = 3
SHOP_LINE_GAP = 2        # 名字和店名之间空多少
MIN_SHOP_POINT_SIZE = 7.0  # 徽标/店名比正文小一档，但不小于这个点数（再小就成糊点）
UNKNOWN_SHOP_TEXT = "未知"        # 悬停提示里的说法：「店铺：未知（商品可能已下架）」
UNKNOWN_SHOP_LINE = "店铺未知"    # 第二行那个占位：查过但认不出，别留一片空白
SHOP_RECHECK_DAYS = 7             # 「查过但认不出」的记录隔多久再问一次

# 「现价」列一律左对齐：涨跌和剩余件数两截的落点都是从文本区左边算起的（见 segment_rect）
PRICE_ALIGN = Qt.AlignLeft | Qt.AlignVCenter

PAUSE_TEXT = "暂停抓取"
RESUME_TEXT = "继续抓取"
# 一轮跑完补抓失败的那几件时，进度那行字的前缀（见 StartRetryPass）
RETRY_PROGRESS_PREFIX = "补抓失败的商品"
# 顶部那行「上次更新时间」：一次都没抓到过的时候显示这个（有数据时见 _cached_note）
NO_UPDATE_TEXT = "尚未抓取过"
LAST_UPDATE_PREFIX = "上次更新时间："
# 「开始抓取」的快捷键：按钮提示里的字和实际键位都从这一个常量来，改一处就够
FETCH_SHORTCUT = "F5"
ADD_PLACEHOLDER = "粘贴商品 ID 或分享链接，一行一个…"

# 一轮抓取跑完后的总结窗口（见 SummaryDialog）
SUMMARY_TITLE = "本轮抓取总结"
# 总结里的商品名是链接：点一下跳回表格里那件商品，报告留着（见 OnSummaryItemClicked）。
# 用自定义 scheme，免得跟真链接混在一起；主窗口只认这一种前缀
SUMMARY_ITEM_SCHEME = "bmm-item"
SUMMARY_ITEM_MISSING_TEXT = "这件商品已经不在清单里了"
# 顶部信息栏里那个「查看上次总结」：关了窗口还能看回来（见 OnShowLastSummary）。
# 文案两处说同一件事——用户第一眼看到的是悬停提示
LAST_SUMMARY_TEXT = "查看上次总结"
LAST_SUMMARY_TIP = (
    "重新打开最近一次正常跑完的抓取总结\n"
    "只记最近的一份；再跑一轮就被替换掉了\n"
    "还没跑过一轮时按钮是灰的"
)
NO_CHANGE_TEXT = "本次没有变化"
CHANGE_UP, CHANGE_DOWN = "up", "down"
CHANGE_SOLD_OUT, CHANGE_ON_SALE = "sold_out", "on_sale"
CHANGE_LABELS = {
    CHANGE_DOWN: "降价",
    CHANGE_UP: "涨价",
    CHANGE_SOLD_OUT: "新售罄",
    CHANGE_ON_SALE: "恢复在售",
}
# 分类在头一句话里的排列顺序：先跌后涨，再状态变化
CHANGE_KINDS = (CHANGE_DOWN, CHANGE_UP, CHANGE_SOLD_OUT, CHANGE_ON_SALE)

# 累积确认（见 OnAcknowledge / BuildAckSummary）：报告里多出来的第四块，
# 攒的是"自上次确认以来"的所有变化，跨多少轮都在，直到用户点一次确认
ACK_HEADING = "自上次确认以来"
ACK_SINCE_PREFIX = "上次确认："
ACK_BUTTON_TEXT = "确认（标记已读）"
ACK_BUTTON_TIP = (
    "把这一屏当作已读：每件商品的当前状态都记成新基线\n"
    "报告里那块「自上次确认以来」随即清零\n"
    "只改缓存里的基线，不动清单，也不影响企业微信推送"
)
# 顶部那句累积状态（见 UpdateAckLabel）。只有「有基线、还没确认过、且攒到了变化」
# 和「确认过、之后又攒到了变化」两种情况会说件数
ACK_NONE_TEXT = "尚未确认"
ACK_DONE_PREFIX = "已确认"
ACK_COUNT_TEXT = "未确认 {count} 项变化"
ACK_LABEL_TIP = (
    "自上次确认以来攒下的变化：报告里会多一块「自上次确认以来」\n"
    "没点确认就一直攒着，跨多少轮都在（轮次报告本身只覆盖那一轮）\n"
    "确认状态记在缓存库 data/cache.db 里，删掉缓存会一并丢失"
)

# 总结窗口里那三块明细的小标题（见 summary_sections）
CHANGES_HEADING = "价格变动"
DEALS_HEADING = "新增成交"
TARGET_HEADING = "低于预期价格"
SECTION_SEPARATOR = "<br><br>"  # 块与块之间的空行：QTextEdit 的 CSS 边距靠不住
TARGET_PRICE_TIP = "已低于预期价"

# 判「同一条成交」时给年龄区间留的容限（秒）：挡两轮之间的时钟抖动，
# 以及「区间边界上差一秒」这种取整噪声（见 new_deals）
DEALS_MATCH_GRACE_SECONDS = 60


def _skipped_note(duplicated: int, invalid: int) -> str:
    """「添加」结果里的补充说明：有几条已存在、几行没认出来。"""
    notes = []
    if duplicated:
        notes.append(f"{duplicated} 条已存在")
    if invalid:
        notes.append(f"{invalid} 行无法识别")
    return "（已忽略：" + "、".join(notes) + "）" if notes else ""


def _deal_text(deal) -> str:
    """一条成交记录的展示文本：「¥48 · 3天前」；没有时间就只显示价格，不留个空尾巴。"""
    if not isinstance(deal, dict):  # 渲染路径上多一层保险，别让脏数据把表格卡住
        return ""
    return " · ".join(part for part in (deal.get("price"), deal.get("time")) if part)


def _amount(value) -> str:
    """涨跌的数字：优先整数，其次两位小数（末尾凑数的 0 去掉，别写「6.50」）。"""
    rounded = round(abs(value), 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip("0")


def price_delta(previous_price, previous_sold_out, current_price, current_sold_out):
    """两次抓取之间现价的变化，返回 (显示文本, 变化量)；没法比就给 None。

    三种情况不给涨跌：
    - 有一边是售罄：售罄行的价格装的是原价，跟市集现价比出来的"涨跌"没有意义，
      售罄前后更是两个不同的东西；
    - 价格认不出数字：宁可这一格不显示涨跌，也不要拿猜出来的数去误导人；
    - 两边一样：没变就不占地方，格子里干干净净一个价格，别尾随个「-」。
    """
    if previous_sold_out or current_sold_out:
        return None
    old = parser.price_number(previous_price)
    new = parser.price_number(current_price)
    if old is None or new is None:
        return None
    change = round(new - old, 2)
    if change > 0:
        return f"↑{_amount(change)}", change
    if change < 0:
        return f"↓{_amount(change)}", change
    return None


def updated_lowest(lowest, price, sold_out):
    """这次抓到的价格要不要刷新史低价；要就给这个价格（原样存），不要给 None。

    None 表示"这次不动它"——store.upsert_item 那边按 COALESCE 语义保留旧值，所以
    下面这几种情况都从这里退化成"不更新"，不必让存储层再判一遍：

    - 售罄的不参与：那格的"现价"其实是原价（见 PriceText），记进去就是一条假史低；
    - 这次的价格认不出数字就不比：宁可不动，也不要拿猜出来的数当史低；
    - 不比现存的更低就不写：史低价是一条只降不升的记录，涨回去当然不能改高，
      持平也没必要重写一遍。

    现存的值认不出数字（老缓存、手改过的库）时按"没有记录"处理，让这次的价格顶上
    ——至少它是个认得出的数字，比留一条读不出来的记录强。
    """
    if sold_out:
        return None
    current = parser.price_number(price)
    if current is None:
        return None
    stored = parser.price_number(lowest)
    if stored is not None and current >= stored:
        return None
    return price


def expected_reached(expected_price, price, sold_out) -> bool:
    """现价是不是已经跌到预期价以下了（到价）。

    判"没得比"的口径与 price_delta 一致：
    - 售罄行不比：那格的"现价"装的其实是原价（见 PriceText），拿它跟预期价
      比出来的"到价"没有意义；
    - 有一边认不出数字就不比：宁可这格不变色，也不要拿猜出来的数骗人。
    """
    if sold_out:
        return False
    target = parser.price_number(expected_price)
    current = parser.price_number(price)
    if target is None or current is None:
        return False
    return current < target


def below_average(price, avg_price, sold_out) -> bool:
    """现价是不是比近 30 天均价还低（这会儿买比最近一个月都划算）。

    判"没得比"的口径与 expected_reached 一致，理由也一样：
    - 售罄行不比：那格的"现价"装的其实是原价（见 PriceText），拿它跟均价
      比出来的"划算"没有意义；
    - 有一边认不出数字就不比：宁可这格不变色，也不要拿猜出来的数骗人。

    严格低于才算：持平说明就是均价那个水平，"比最近一个月划算"这话不成立。
    """
    if sold_out:
        return False
    average = parser.price_number(avg_price)
    current = parser.price_number(price)
    if average is None or current is None:
        return False
    return current < average


def at_lowest(price, lowest, sold_out) -> bool:
    """现价是不是正落在史低价这一档上（史上最便宜的时候，值得扫一眼）。

    判"没得比"的口径与 expected_reached / below_average 一致：
    - 售罄行不比：那格的"现价"装的其实是原价（见 PriceText）；
    - 有一边认不出数字就不比：宁可这格不变色，也不要拿猜出来的数骗人。

    不高于史低价就算命中。持平是常态——史低价本来就是历次抓到的现价里最低的那个，
    这一档多半是刚抓到的这个价自己刷出来的；真出现"比史低价还低"只可能是缓存被
    手改过，一起认下来，别为它单开一个分支。
    """
    if sold_out:
        return False
    low = parser.price_number(lowest)
    current = parser.price_number(price)
    if low is None or current is None:
        return False
    return current <= low


def expected_number(expected_price) -> str:
    """预期价里"算数"的那截：脱掉首尾空白和手写的货币符号。

    输入框回填用：用户双击时看到的就是存进清单的那个数字，框里只有一个数，
    不用先删掉一个「¥」再打字。
    """
    text = str(expected_price).strip() if expected_price else ""
    return text.lstrip(_CURRENCY_CHARS).strip() if text else ""


def expected_display(expected_price) -> str:
    """「预期价格」格的展示文本：数字前统一加上「¥」；没设给空串。

    清单里存的是数字，符号只在展示时补——存符号的话，输入框里就得先删掉它，
    还得靠"符号是不是重复了"来判断有没有存错。老清单和手写行里的「¥50」也照常
    认：先把已有的符号脱掉再加，不会叠成「¥¥50」。
    """
    number = expected_number(expected_price)
    return f"{EXPECTED_PREFIX}{number}" if number else ""


def price_change(previous, result):
    """本次抓到的结果相比缓存记录的一条变动；没变动（或没得比）就是 None。

    previous 是抓取前的缓存记录（可能为空），result 是本次解析成功的结果。
    返回的 dict 供总结窗口用：
      kind       up / down / sold_out / on_sale 四选一
      old_price  上一次的现价原文
      new_price  这一次的现价原文
      change     涨跌数字（只有 up/down 有，其余为 None）
      delta      形如「↓6」的显示文本（同上）

    判"没得比"的口径与 price_delta 一致：之前没抓到过价格就没有比较的基准
    （首次抓到不算变动）。售罄前后同样不比价格——那两个数不是一回事
    （见 PriceText）；但状态本身变了是实打实的一条变化，所以单独归成
    sold_out / on_sale 报出去。
    """
    if not isinstance(previous, dict) or not previous.get("price_text"):
        return None
    old_price = previous["price_text"]
    was_sold_out = bool(previous.get("sold_out"))
    is_sold_out = bool(result.get("sold_out"))
    if was_sold_out != is_sold_out:
        return {
            "kind": CHANGE_SOLD_OUT if is_sold_out else CHANGE_ON_SALE,
            "old_price": old_price,
            "new_price": result.get("price"),
            "change": None,
            "delta": "",
        }
    delta = price_delta(old_price, was_sold_out, result.get("price"), is_sold_out)
    if delta is None:
        return None
    return {
        "kind": CHANGE_UP if delta[1] > 0 else CHANGE_DOWN,
        "old_price": old_price,
        "new_price": result.get("price"),
        "change": delta[1],
        "delta": delta[0],
    }


def ack_change(record):
    """当前状态相对「上次确认」的变化，返回跟 price_change 同结构的 dict；没变化给 None。

    跟 price_change 是一对：那边比的是上一轮，这边比的是上次确认。判据一个字不
    改（售罄不参与价格比较、认不出数字就不比、状态变了单独报），所以直接把 ack_*
    那几列拼成一份「当时的记录」交给它——两边口径永远一致，将来改一处也就够了。

    基准一直停在"确认那一刻"：ack_* 是用户意图，抓取不碰它（见 store.ITEM_COLUMNS），
    用户不点确认就不动，跨多少轮都是拿它比。没确认过、或首次观察时压根没抓到价格
    （ack_price_text 为空）时给 None——首次观察只是记基线，不算一条变化。
    """
    record = record or {}
    return price_change(
        {"price_text": record.get("ack_price_text"), "sold_out": record.get("ack_sold_out")},
        {"price": record.get("price_text"), "sold_out": record.get("sold_out")},
    )


def ack_new_deals(record):
    """自上次确认以来新出现的成交（基准是确认那一刻存下的那份快照）。

    判定整条复用 new_deals：把 previous 换成 ack_deals_json、elapsed 换成
    "当前这份快照比基线又晚了多久"，_aged_from 一个字不用改。这份基线跟 ack_at
    一起存在缓存里，关掉程序再开还接着算——累积能跨轮就是靠它落了库。

    锚点用 ack_deals_updated_at（快照**抓回来**的时刻），不是 ack_at（用户**点确认**
    的时刻）：用户完全可能隔很久才点确认，拿确认时刻算间隔会把那几小时漏掉，老成交
    在下一轮就被当成"变年轻了"重新报成新增——这正是"已读之后下一次抓取还包含这次
    成交记录"那个 bug。老缓存没有这一列时退回 ack_at，行为跟以前一样。

    elapsed 是**两份快照各自的抓取时刻相减**，不是"基线抓回来到现在"：
    当前 record 里的成交可能已经是几分钟、几小时前抓的了（刚点完确认没再抓，
    或者最近一轮抓取失败），拿"现在"当它的年龄，等于把这段时间重复加了一遍，
    刚确认完就会冒出一批"新增成交"——这正是「未确认 N 项变化」清不掉的那个 bug。
    两边时刻只要有一个认不出来就闭嘴（宁可漏报，也不要把老成交说成"新增"）。
    """
    record = record or {}
    # 借用 cached_deals_of 的读取路径：它认的就是 deals_json + 它的抓取时刻这两格，
    # 而 ack 那组基线是同样的形状（见 store._snapshot_json）
    anchor = record.get("ack_deals_updated_at") or record.get("ack_at")
    baseline, anchor = store.cached_deals_of(
        {"deals_json": record.get("ack_deals_json"), "deals_updated_at": anchor}
    )
    if not baseline:
        return []
    current, current_anchor = store.cached_deals_of(record)
    elapsed = _elapsed_between(current_anchor, anchor)
    if elapsed is None:
        return []
    return new_deals(current, baseline, elapsed)


def ack_reached(entry, record) -> bool:
    """这件商品是不是「刚跌破预期价」：现在低于，而上次确认时不低。

    到价（expected_reached）每轮都报，累积这块只该报**新跌破的**——累积说的是
    "这段时间里发生了哪些事"，一件三个月前就跌破了的商品每轮都报一遍，那块清单
    就没法看了。

    预期价用**当前**那个（不存 ack_expected_price）：改了预期价等于重新设了目标，
    之前"没到价"的历史不该反过来冤枉它。确认基线没记下价格时（首次观察那次没抓到）
    expected_reached 判不出来，按"确认时不低"处理——多报一条，好过让它从此不吭声。
    """
    record = record or {}
    expected = entry.expected_price
    if not expected_reached(expected, record.get("price_text"), record.get("sold_out")):
        return False  # 现在都没到价（没设预期价也走这条）
    return not expected_reached(expected, record.get("ack_price_text"), record.get("ack_sold_out"))


def split_price_text(text, delta, stock=""):
    """把「¥44 ↓6 · 2件」拆成现价 / 涨跌 / 剩余件数三截（现价那截留着分隔的空格）。

    涨跌和剩余件数永远照这个顺序拼在末尾，从右往左按长度切比找分隔符稳——价格
    前面还顶着「已售罄」，里面也没准带空格。件数那截自带「 · 」，切掉它不会在末尾
    留下孤儿空格，所以比涨跌时不必再 trim 一道。

    留在现价那截末尾的空格是「现价与涨跌之间」的那一个：它得留着，量出来的间距
    才跟拼文本时一致（见 segment_rect）。

    两截各认各的：对不上就返回空串，那段文本照旧留在现价那截里。宁可让它在现价
    的位置按现价的颜色原样显示出来，也不要当成另一截、挪到别处去画。
    """
    if stock and text.endswith(stock):
        text = text[: len(text) - len(stock)]
    else:
        stock = ""
    if delta and text.endswith(delta):
        text = text[: len(text) - len(delta)]
    else:
        delta = ""
    return text, delta, stock


def segment_rect(metrics, text_rect, left, text):
    """补画的那截该画在哪儿：从 left 起、跟前面几截同一行；挤不下就返回 None。

    位置按「基类给文字留的矩形 + 前面几截量出来的宽度」算——基类画现价时用的也是
    同一块矩形，所以几截能接上。left 里已经含着分隔的空格，量出来的间距就跟
    单元格文本里的一致。
    """
    # QRect.right() 是闭区间，算宽度时要补回这 1 像素，不然右边会缺一条
    if left + metrics.horizontalAdvance(text) > text_rect.right() + 1:
        return None
    return QRect(left, text_rect.top(), text_rect.right() + 1 - left, text_rect.height())


def stock_text(count) -> str:
    """「现价」格末尾那截剩余件数（形如「 · 3件」）；没有件数就给空串。

    间隔号和它两边的空格都长在这一截里，是因为这几截是各画各的（见
    PriceDeltaDelegate）：夹在涨跌和件数中间的那段空隙没人画，把它写成一截之外的
    分隔符就等于没画。间隔号用「 · 」，跟成交列（见 deal_text）同一个写法。

    完整的说法留在悬停提示里（见 StockTooltip）。

    件数由解析层归一（见 parser._stock_count）：接口只在货少时才把件数写进按钮
    文案，货还够（「当前最低价」）和已售罄（「已售罄」）都没数字可报，到这里就是
    None——格子末尾也就不多这一截。
    """
    return f" · {count}件" if count else ""


def _parse_stamp(value):
    """缓存里的 ISO 时间串 → datetime；认不出来返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _format_stamp(stamp) -> str:
    """datetime →「2026-09-16 10:30:00」。跟缓存里存的格式差在中间那个 T 上。"""
    return stamp.strftime("%Y-%m-%d %H:%M:%S")


def _now_iso() -> str:
    """此刻的 ISO 时刻串，跟缓存里那些时间戳同一个格式（见 store._now）。

    确认要记下"用户是什么时候点的"，拿它跟 _parse_stamp / _elapsed_since 对得上，
    所以别处怎么存这里就怎么写。
    """
    return datetime.now().isoformat(timespec="seconds")


def _display_time(value) -> str:
    """缓存里的 ISO 时间串 →「2026-09-16 10:30:00」；认不出来就原样返回。"""
    if not isinstance(value, str) or not value.strip():
        return ""
    stamp = _parse_stamp(value)
    return _format_stamp(stamp) if stamp else value


def _cached_note(updated_at) -> str:
    """「这价格是什么时候抓的」的提示语；没有时间戳就什么都不说。

    宁可少一句提示，也不要拿当前时间凑一个，那是在骗人。
    """
    stamp = _display_time(updated_at)
    return f"{LAST_UPDATE_PREFIX}{stamp}" if stamp else ""


def _elapsed_since(anchor):
    """缓存里的时刻串 → 到现在过了多少秒；认不出来返回 None。

    跟 MainWindow.DealsElapsed 的区别就在认不出来的时候：那边按 0 算（判"有没有
    新成交"时退化成"年龄区间一格没挪"，宁可多报一条也不漏报），这边返回 None，
    调用处据此认定"这组数据是什么时候抓的都不知道"，该闭嘴的地方就闭嘴
    （见 _reaged_deals）。
    """
    stamp = _parse_stamp(anchor)
    if stamp is None:
        return None
    return max(0.0, (datetime.now() - stamp).total_seconds())


def _elapsed_between(later, earlier):
    """两个缓存时刻之间差了多少秒（later - earlier）；认不出或倒过来都返回 None。

    判"两份成交快照之间过了多久"要用它，不能用 _elapsed_since：后者算到"现在"，
    只对**刚抓回来**的那份成立。当前这份可能放了一阵子（见 ack_new_deals）。
    负数说明缓存里的时刻倒挂了（手改过库、时钟跳过），一律当认不出来。
    """
    end = _parse_stamp(later)
    start = _parse_stamp(earlier)
    if end is None or start is None:
        return None
    seconds = (end - start).total_seconds()
    return seconds if seconds >= 0 else None


def _reaged_deals(deals, elapsed):
    """缓存里那组成交，按「抓到它到现在又过了多久」重写成现在的说法。

    成交没有时间戳，缓存里存的是抓取那一刻接口给的人话（「1分钟前」）。原样搬到
    首屏就是在骗人：三天前抓的那条，到今天还写着「1分钟前」。抓取时刻到现在这段
    加上去，才是它此刻的年龄下界（见 parser.format_age）。

    两种认不出的情况分开处理，都往"少说一句"那边倒：
    - 认不出这条成交的年龄（绝对日期、错别字）→ 原文照旧，也不高亮。原文可能是
      个日期，照抄不算撒谎；
    - 认不出这组是什么时候抓的 → 相对说法一律不能留，只留价格。价格是抓到的值，
      它不会过期，时间会。
    """
    aged = []
    for deal in deals or []:
        if not isinstance(deal, dict) or not deal.get("price"):
            continue
        if elapsed is None:  # 不知道这组多老 → 相对说法留不得
            aged.append({"price": deal["price"], "time": "", "age_seconds": None})
            continue
        age = parser.parse_relative_time(deal.get("time"))
        if age is None:  # 认不出年龄 → 原文照旧，也不高亮
            text = deal.get("time") or ""
            aged.append({"price": deal["price"], "time": text, "age_seconds": None})
            continue
        age = int(age + elapsed)
        aged.append(
            {"price": deal["price"], "time": parser.format_age(age), "age_seconds": age}
        )
    return aged


def _tips(*parts) -> str:
    """拼提示文本：只留非空的那几段，一行一句。"""
    return "\n".join(part for part in parts if part)


def _esc(value) -> str:
    """转义要放进 HTML 的文本（商品名是接口给的，什么都可能有）。"""
    return html.escape("" if value is None else str(value))


def _name_html(item, dark) -> str:
    """总结里「商品」那一格：有 clusterId 就做成可点的链接，点了跳回表格那一行。

    没有 clusterId 的调用方（出图工具、旧快照）照旧给纯文本——不能因为它缺一个
    可选字段就让整张表渲染不出来。名字、ID 都转义过：两边都是接口给的。
    """
    name = _esc(item.get("name"))
    cluster_id = item.get("cluster_id")
    if not cluster_id:
        return name
    color = theme.link_color(dark).name()
    href = f"{SUMMARY_ITEM_SCHEME}:{_esc(cluster_id)}"
    return (
        f'<a href="{href}" style="color:{color}; text-decoration: underline">{name}</a>'
    )


def _dicts(items) -> list:
    """从传进来的东西里挑出成形的 dict：渲染路径上多一层保险，别让脏数据卡住重画。"""
    return [item for item in items or [] if isinstance(item, dict)]


def new_deals(deals, previous, elapsed, grace=DEALS_MATCH_GRACE_SECONDS) -> list:
    """本次抓到的成交里，上一次没出现过的那几条（见 SummaryDialog）。

    比的是「价格 + 年龄」，不比时间原文：原文是人话（「9小时前」），只给到
    精度有限的区间，同一条成交下一轮就渲染成「10小时前」了，拿它对字符串会把
    老成交一次次报成新的。所以判据是——价格完全相同，且这条现在所在的年龄格子，
    跟「老记录搁了 elapsed 秒之后该处的年龄区间」有重叠（见 _aged_from）。

    两轮的间隔由调用方按各自记录的抓取时刻算好递进来（见 OnResultReady）：
    缓存里的成交带着抓取时刻，重启后也能接着比。

    没有基准可比时（还没抓到过这件商品、或缓存里没存成交）一条都不报——
    把三条全说成「新增」是假的。宁可漏报也不误报：粗粒度下确实有分不清的时候
    （老记录「10分钟前」、两轮只隔 1 分钟，而新记录是「5分钟前」），这种按老的处理。
    """
    old = _dicts(previous)
    if not old:
        return []  # 没有基准就一条都不报，由这里挡住，别指望调用方记得判
    fresh = []
    claimed = set()  # 已经被认领走的老记录不再参与后面的比对
    for deal in _dicts(deals):
        index = _aged_from(old, deal, elapsed, claimed, grace)
        if index is None:
            fresh.append(deal)
        else:
            claimed.add(index)
    return fresh


def _aged_from(old_deals, deal, elapsed, claimed, grace):
    """在还没被认领的老记录里，找 deal 是「变老 elapsed 秒」的那一条，返回下标。

    新成交一定把老记录往下挤（列表按时间倒序、只留几条），所以「这条是老的」
    等价于「在没被认领过的老记录里找得到它」，与它现在排第几无关。

    找不到返回 None，调用方按新增成交处理。
    """
    price = str(deal.get("price") or "")
    bounds = parser.age_bounds(deal.get("time"))
    for index, candidate in enumerate(old_deals):
        if index in claimed:
            continue
        if str(candidate.get("price") or "") != price:
            continue  # 价格是精确值，对不上就不是同一条
        old_bounds = parser.age_bounds(candidate.get("time"))
        if bounds is None or old_bounds is None:
            # 时间认不出年龄（「刚刚」、绝对日期、错别字），退回原文相等比对
            if str(candidate.get("time") or "") == str(deal.get("time") or ""):
                return index
            continue
        # 老记录当时在「lo～hi 秒前」这格里，过去 elapsed 秒之后该在「lo+elapsed～
        # hi+elapsed」这段里；这条现在所在的是「lo'～hi'」这格。两段有重叠才可能是
        # 同一条（两端再各留一点容限）。
        #
        # 判「这条的下界落没落在移位后的区间里」是不行的：真实数据里格子很宽
        # （「5小时前」整整一小时宽），隔几分钟再抓一次，原文一个字都不会变，而它的
        # 下界"该"往右挪了那几分钟，一判就判成新的——一条老成交会被一轮轮报上来。
        # 重叠才是必要条件：这条当时的真实年龄既在该处的区间里，也在现在这格里。
        lower = old_bounds[0] + elapsed - grace
        upper = old_bounds[1] + elapsed + grace
        if lower <= bounds[1] and bounds[0] <= upper:
            return index
    return None


def summary_headline(changes, new_deals_by_item, targets) -> str:
    """总结窗口的头一句话：三块各报几项、合计多少；什么都没发生就直说。

    计数按"商品件数"算而不是按条数：一件商品新增两条成交，报的仍是
    「新增成交 1」——下面明细里它本来就占一行。价格变动那块的条数则
    照旧逐条数（与 CHANGES_HEADING 那块明细的行数一致），分类认不出来时宁可照常列出来，
    也不能让这行汇总跟明细对不上。
    """
    changes = _dicts(changes)
    deals = _dicts(new_deals_by_item)
    targets = _dicts(targets)
    if not (changes or deals or targets):
        return NO_CHANGE_TEXT
    counts = {}
    for change in changes:
        kind = change.get("kind")
        counts[kind] = counts.get(kind, 0) + 1
    parts = [
        f"{CHANGE_LABELS[kind]} {counts[kind]}"
        for kind in CHANGE_KINDS
        if counts.get(kind)
    ]
    unknown = len(changes) - sum(counts.get(kind, 0) for kind in CHANGE_KINDS)
    if unknown:
        parts.append(f"其他 {unknown}")
    if deals:
        parts.append(f"{DEALS_HEADING} {len(deals)}")
    if targets:
        parts.append(f"{TARGET_HEADING} {len(targets)}")
    total = len(changes) + len(deals) + len(targets)
    return f"本次 {total} 项：" + " · ".join(parts)


def format_duration(seconds) -> str:
    """把秒数写成人话：不到一分钟给「21 秒」，再往上给「1 分 36 秒」「2 小时」。

    精确到秒就够了——这个数是给人判"抓这点东西花这么久合不合理"的，不是拿来
    对账的，再细也没人看。下限取 1 秒：真跑起来总不止一秒，取整成「0 秒」看着
    像出了错。
    """
    total = max(1, int(round(max(0.0, seconds))))
    if total < 60:
        return f"{total} 秒"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        # 整分钟不写「1 分 0 秒」，那个 0 秒没有信息量
        return f"{minutes} 分 {secs} 秒" if secs else f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"


def summary_subtitle(total, failures, elapsed) -> str:
    """总结窗口的第二行：这一轮抓了多少件、花了多久、几件没抓到。

    查询失败的那几件这次没有可比的价格，不说明的话，"没有变化"看起来就像
    它们也没事——失败本身得在总结里有个交代。

    用时是这一轮的墙钟时间刨掉暂停的那段（见 MainWindow.RunElapsed）：暂停是
    用户自己按的，算进去会让人以为抓取本身就那么慢。
    """
    text = f"本次共抓取 {total} 件商品，用时 {format_duration(elapsed)}"
    if failures:
        text += f"，其中 {failures} 件查询失败（这几件看不出变化）"
    return text


def new_deals_html(items, dark) -> str:
    """新增成交的明细表：商品 / 成交记录。

    商品名和成交文本一律转义（都是接口给的）。同一件商品这次冒出好几条新成交
    就在一格里面排开——一件商品占一行，跟头一句话里的件数对得上。
    """
    muted = theme.muted_color(dark).name()
    rows = [
        (_name_html(item, dark),
         _esc(_join(*(_deal_text(d) for d in _dicts(item.get("deals"))))))
        for item in _dicts(items)
    ]
    return _section_html(DEALS_HEADING, ("商品", "成交记录"), rows, muted)


def targets_html(items, dark) -> str:
    """低于预期价那几件商品的明细表：商品 / 现价 / 预期价。

    现价上到价色（跟表格里「预期价格」格变色用的是同一个色），一眼看出是哪几件
    跌到了用户设的价下面；预期价照旧带「¥」，跟表格里的展示一致。
    """
    muted = theme.muted_color(dark).name()
    color = theme.expected_reached_color(dark).name()
    rows = []
    for item in _dicts(items):
        price = f'<span style="color:{color}">{_esc(item.get("price"))}</span>'
        rows.append(
            (_name_html(item, dark), price,
             _esc(expected_display(item.get("expected_price"))))
        )
    return _section_html(TARGET_HEADING, ("商品", "现价", "预期价"), rows, muted)


def summary_sections(changes, deals, targets, dark) -> str:
    """总结窗口正文：价格变动、新增成交、低于预期价三块，有一块写一块。

    三张表各带小标题、中间空一行隔开。没内容的那块整块省掉（标题也不留），
    所以没有明细时这里只回空串——窗口那边据此藏起这块空框。

    成交、低于预期这两块的空表会各回一个空串，拼进来正好不占位置；
    价格变动那块则由 changes_html 自己保证有条才画。
    """
    blocks = [
        changes_html(changes, dark),
        new_deals_html(deals, dark),  # 传的是 new_deals() 挑出来的那几条，不是原始成交
        targets_html(targets, dark),
    ]
    return SECTION_SEPARATOR.join(block for block in blocks if block)


def ack_html(ack, dark) -> str:
    """累积那块的正文：一句小标题（自上次确认以来 N 项）+ 三张明细表；没有就回空串。

    三张表直接复用 summary_sections()——它本来就是"三个可选块拼起来"的结构，
    累积这块的 changes / deals / targets 跟本轮那三块形状完全一样（见 BuildAckSummary），
    没必要另写一套渲染，改了配色或版式也是两边一起动。

    小标题比里头那三行大字高一层，所以单独拼一张表——但只用 QTextEdit 认得的
    table / td / span（见 _section_html）。"上次确认"那个时刻跟着列一行弱化小字：
    这堆变化是从哪儿攒起的，是这块里最容易被问的一句。
    """
    ack = ack if isinstance(ack, dict) else {}
    body = summary_sections(ack.get("changes"), ack.get("deals"), ack.get("targets"), dark)
    if not body:
        return ""  # 没有明细就整块省掉（标题也不留），窗口那边据此不显示这一块
    muted = theme.muted_color(dark).name()
    cells = [f"<tr><td><b>{_esc(f'{ACK_HEADING}（{ack.get('count', 0)} 项）')}</b></td></tr>"]
    if ack.get("since"):
        cells.append(
            f'<tr><td><span style="color:{muted}">'
            f"{_esc(ACK_SINCE_PREFIX + str(ack['since']))}</span></td></tr>"
        )
    title = (
        f'<table cellspacing="0" cellpadding="6" width="100%">{"".join(cells)}</table>'
    )
    return title + SECTION_SEPARATOR + body


def _section_html(heading, titles, rows, muted) -> str:
    """一块明细：加粗的小标题 + 一张表（几列由 titles 定）；没有内容就回空串。

    只用 QTextEdit 确定认得的标签（table / td / span）：这是给总结窗口渲染的，
    不是网页。表头用弱化色，跟下面的正文拉开层次——小标题不跟着弱化，
    它是这一块的名字，得比表头显眼。

    rows 里的格子是已经拼好的 HTML（要上色的地方各表自己带 span，文本也各自
    转义过），这里只负责摆进表格——三处明细共用同一套表格样式，改一处就够，
    不必每张表都抄一遍 cellpadding。
    """
    if not rows:
        return ""  # 空表留着一个孤零零的标题最难看，整块省掉
    cells = [f"<tr><td><b>{_esc(heading)}</b></td></tr>"]
    cells.append(
        "<tr>"
        + "".join(
            f'<td><span style="color:{muted}">{_esc(title)}</span></td>'
            for title in titles
        )
        + "</tr>"
    )
    for row in rows:
        cells.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>")
    return f'<table cellspacing="0" cellpadding="6" width="100%">{"".join(cells)}</table>'


def changes_html(changes, dark) -> str:
    """变动明细的表格：商品 / 价格 / 变动，涨跌那格上色（见 _section_html）。

    表格样式走公用的 _section_html，这里只管每一格写什么。转义在这一层做完：
    商品名是接口给的，名字里出现尖括号也不能把表格拆了。
    """
    muted = theme.muted_color(dark).name()
    rows = []
    for change in _dicts(changes):
        kind = change.get("kind")
        if kind in (CHANGE_UP, CHANGE_DOWN):
            price = f'{_esc(change.get("old_price"))} → {_esc(change.get("new_price"))}'
            detail = _esc(change.get("delta"))
            color = theme.price_delta_color(change.get("change"), dark).name()
        elif kind == CHANGE_SOLD_OUT:
            price, detail, color = "已售罄", "此前现价 " + _esc(change.get("old_price")), muted
        else:  # CHANGE_ON_SALE：状态写在价格那格，价格有就跟着报一下
            price, detail, color = "恢复在售", _join("现价", _esc(change.get("new_price"))), muted
        rows.append(
            (
                _name_html(change, dark),
                price,
                f'<span style="color:{color}">{detail}</span>',
            )
        )
    return _section_html(CHANGES_HEADING, ("商品", "价格", "变动"), rows, muted)


def _join(*parts) -> str:
    """拼一段文本：只留非空的那几段，中间空一格。"""
    return " ".join(str(part) for part in parts if part)


def picked_rows(sources, count):
    """从 sources 里挑出合法行号（升序去重）：非整数、越界、bool 一律忽略。

    move_rows 用它决定挪哪几行，OnRowsDropped 用它记"挪的是哪几件商品"——
    两处必须按同一个口径认行号，所以只留这一份。
    """
    if not isinstance(sources, (list, tuple, set, frozenset)):
        return []
    return sorted({
        i for i in sources
        if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < count
    })


def move_rows(items, sources, target):
    """把 items 里 sources 这几行整体挪到 target 处（插在该位置之前），返回新列表。

    纯函数，不碰界面：表格、清单两边的重排都走它，规则只有这一份。

    行号按"挪动之前"的下标算，越界或不是整数的忽略；被挪的行之间保持原有的
    相对顺序。target 超出末尾按挪到末尾算，入参形状不对就原样返回——
    排序是给人看的，宁可不动也不要把清单弄乱。
    """
    items = list(items)
    picked = picked_rows(sources, len(items))
    if not picked or not isinstance(target, int) or isinstance(target, bool):
        return items

    target = max(0, min(target, len(items)))
    moving = [items[i] for i in picked]
    picked_set = set(picked)
    rest = [item for i, item in enumerate(items) if i not in picked_set]
    # 落在目标之前的行被抽走后，后面的行会整体前移，插回时要减掉它们的数量。
    # 例：[A,B,C,D] 把 A 挪到 C 前面 -> rest=[B,C,D]，insert = 2-1 = 1 -> [B,A,C,D]
    insert = max(0, min(target - sum(1 for i in picked if i < target), len(rest)))
    return rest[:insert] + moving + rest[insert:]


class PollerThread(QThread):
    """依次（非并发）查询每个商品，单条失败重试 1 次后放弃。

    tasks 为 [(行号, LinkEntry)]，只轮询 watchlist 里的商品。

    pause()/resume() 在两条商品之间生效，不会打断正在进行的请求；
    stop() 直接中止本次抓取（已经 emit 出去的结果由主线程保留）。
    """

    result_ready = pyqtSignal(int, dict)     # 行号, 解析结果
    progress_changed = pyqtSignal(int, int)  # 当前第 x 条, 共 y 条
    finished_all = pyqtSignal()

    def __init__(
        self,
        tasks,
        poll_interval,
        retry_interval,
        request_timeout,
        shop_item_ids=None,
        fetch_item=None,
    ):
        super().__init__()
        self.tasks = tasks
        self.poll_interval = poll_interval
        self.retry_interval = retry_interval
        self.request_timeout = request_timeout
        # 缓存里那份店铺对应哪个 itemsId（clusterId -> itemsId）。跟这次解析出来的
        # 一样就不再问——店铺挂在会员购主商品上，几乎不变，问一次能用很久
        self.shop_item_ids = dict(shop_item_ids or {})
        self.fetch_item = fetch_item or client.fetch_item
        # 这一轮里已经问过的 itemsId -> 店铺结果：同一件主商品可能对应好几个
        # cluster（换个规格就是另一个），问一次就够
        self._shop_results = {}
        self._stop = False
        self._paused = False

    def stop(self):
        self._stop = True
        self._paused = False  # 顺手解除暂停，否则线程会卡在暂停里退不出去

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False

    def is_paused(self) -> bool:
        return self._paused

    def run(self):
        total = len(self.tasks)
        for i, (row, entry) in enumerate(self.tasks):
            if self._stop:
                break
            self._wait_if_paused()  # 暂停时不发下一个请求
            if self._stop:
                break
            self.progress_changed.emit(i + 1, total)

            result = None
            for attempt in (1, 2):  # 失败重试（单条 1 次）
                if self._stop:
                    break
                try:
                    resp = client.fetch_cluster(entry.cluster_id, self.request_timeout)
                    result = parser.parse_cluster(resp)
                    break
                except client.ApiError as err:
                    result = parser.parse_error(err)
                    if attempt == 1:
                        self._sleep(self.retry_interval)

            if result is not None:
                self._attach_shop(entry, result)
                self.result_ready.emit(row, result)
            if i < total - 1:
                self._sleep(self.poll_interval)
        self.finished_all.emit()

    def _attach_shop(self, entry, result):
        """顺手把售卖店铺查回来，挂进 result["shop"]（见 client.fetch_item）。

        只在必要时问：item_id 跟缓存里那份不一样才查。同一件主商品可能对应好几个
        cluster（换个规格就是另一个 cluster），店铺却只有一个，所以按 itemsId 复用。

        查不到就不带 shop：主线程按"这次没查到"处理（缓存里那份原样留着），下轮
        还会再问一次——网络闪断不该让某件商品永远没有店铺。唯独"商品已被删除"是
        确定的答案，这个由 parse_item_shop 判成 shop/self 都为 None，照样带回去，
        主线程记下 item_id 就不再问了。
        """
        if not result["ok"]:
            return
        item_id = result.get("item_id")
        if not item_id or self.shop_item_ids.get(entry.cluster_id) == item_id:
            return
        if item_id in self._shop_results:
            result["shop"] = self._shop_results[item_id]  # 这一轮已经问过同一件主商品
            return
        try:
            raw = self.fetch_item(item_id, self.request_timeout)
        except client.ApiError:
            return  # 传输层失败：下轮再试，别把"没问到"写成"没有店铺"
        parsed = parser.parse_item_shop(raw)
        if not parsed["ok"]:
            return
        self_sold = parsed["self_sold"]
        if self_sold is None and result.get("self_hint"):
            # 商品已删、问不出店铺，但 cluster 的服务标签说「自营 / 官仓直发」：
            # 徽标照给，别让这一行既没徽标也没店名（见 parser._self_hint）
            self_sold = True
        shop = {
            "item_id": item_id,
            "name": parsed["shop"],
            "self": self_sold,
        }
        self._shop_results[item_id] = shop
        result["shop"] = shop

    def _wait_if_paused(self):
        """暂停期间原地等着，直到 resume() 或 stop()。"""
        while self._paused and not self._stop:
            time.sleep(0.1)

    def _sleep(self, seconds):
        """分片 sleep，保证 pause()/stop() 能及时生效；暂停期间不计时。"""
        remaining = seconds
        while remaining > 0 and not self._stop:
            if self._paused:
                time.sleep(0.1)  # 暂停时不扣 remaining，恢复后接着睡完
                continue
            step = min(0.1, remaining)
            time.sleep(step)
            remaining -= step


class StatusLabel(QLabel):
    """状态栏那一行字：文案再长也不撑宽窗口，放不下就收成省略号，完整内容进悬停。

    QLabel 默认「想要多宽就有多宽」——sizeHint 等于整行文字的宽度，而布局会拿它
    当窗口的最小宽度。状态栏的文案长短全看运行时（推送失败的原因能有几百个字符，
    带 URL、带重试细节），一条这样的消息就能把窗口的最小宽度顶到 1700 多，
    在 1366 的笔记本上直接超出屏幕，而且缩不回去。

    所以这里两头都收住，而且都跟文字长短无关：想要的宽度封顶在
    STATUS_PREFERRED_WIDTH，最小宽度由 STATUS_MIN_WIDTH 兜底（不覆写
    minimumSizeHint 的话，它会跟着当前文字走，照样能顶宽窗口）。画出来的
    文字按控件实际宽度省略——QLabel 自己不会省略，只会把字裁掉半截。
    `text()` 返回的仍是完整文案：程序自己还要在它后面接着拼字
    （见 OnNotifyFailed），省略只发生在画面上。
    """

    def __init__(self, text="", parent=None):
        self._full_text = ""
        super().__init__("", parent)
        self.setText(text)

    def setText(self, text):
        self._full_text = "" if text is None else str(text)
        self.setToolTip(self._full_text)  # 省略掉的那截在悬停里能看全
        self._refresh()

    def text(self):
        return self._full_text

    def sizeHint(self):
        """想要的宽度：文字自然宽度封顶。

        短文案只要它够用的那点地方——状态栏跟七个按钮挤在同一行，白白要
        700px 会去挤按钮。
        """
        metrics = QFontMetrics(self.font())
        width = min(metrics.width(self._full_text), STATUS_PREFERRED_WIDTH)
        return QSize(width, metrics.height())

    def minimumSizeHint(self):
        """最小宽度固定，这是"文案不顶宽窗口"真正管用的那一处。

        QSizePolicy 是 Preferred，布局算窗口最小宽度时取的就是
        minimumSizeHint（而不是 sizeHint）；不覆写它的话，它会跟着当前
        文字走，一条长文案照样能把窗口的最小宽度顶上去。
        """
        return QSize(STATUS_MIN_WIDTH, QFontMetrics(self.font()).height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh()

    def changeEvent(self, event):
        # 换主题会换字体，字宽跟着变，省略的位置得重算（否则省略号的位置对不上）
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._refresh()
        super().changeEvent(event)

    def _refresh(self):
        metrics = QFontMetrics(self.font())
        super().setText(metrics.elidedText(self._full_text, Qt.ElideRight, self.width()))


class ImageFetcher(QObject):
    """在固定几个子线程里拉图，通过信号回传 QPixmap（避免卡界面）。

    信号里带的是调用方自己认的 key：缩略图用图片地址（同一张图可能有好几行在等，
    地址天然就是它的身份，用行号的话行列一重排就会贴错），双击放大用预览请求号。
    下载失败时发 failed 而不是静默丢弃——大图下不下来得跟用户说一声，
    缩略图那边只拿它清掉等待表，照样不吭声。

    几个要点：

    - **常驻 worker + 队列**，不是每张图起一个线程。几百个线程各自跟同一台 CDN
      重新握手，网络一抖就会互相拖成十几秒才回来第一张；8 个是实测的甜点
      （本地对照：200 个请求不限并发 1176ms，8 个 worker 536ms，32 个反而 1056ms）。
    - 用自建的 daemon 线程，不用 ThreadPoolExecutor：后者的线程不是 daemon，
      退出时会把正在跑的下载（最长 IMAGE_TIMEOUT）等完，关窗口就卡在那儿。
    - 同一个 (key, url) 已经在排队或在下就不再排第二次：重画表格会把每张图再要一遍。
    """

    fetched = pyqtSignal(object, QPixmap)
    failed = pyqtSignal(object)

    def __init__(self, cache=None, workers=IMAGE_WORKERS):
        """cache：给了就把下回来的字节交给它存一份（缩略图 / 大图落盘，见 thumbs.py）。"""
        super().__init__()
        self.cache = cache
        self.workers = workers
        self._queue = queue.Queue()
        self._threads = []
        self._pending = set()  # 已排队 / 在飞的 (key, url)
        self._stopped = False
        self._lock = threading.Lock()  # 只管 _pending 与 _threads 两样

    def fetch(self, key, url):
        with self._lock:
            if self._stopped or (key, url) in self._pending:
                return
            self._pending.add((key, url))
            self._ensure_workers()
        self._queue.put((key, url))

    def stop(self):
        """收尾：不再接新活儿，排着队的丢掉；在飞的那几张跑完也不再回包。"""
        with self._lock:
            self._stopped = True
            self._pending.clear()
            threads = list(self._threads)
        for _ in threads:
            self._queue.put(None)  # 一个哨兵放一个 worker，把它们从 get() 上叫醒

    def _ensure_workers(self):
        """第一次要用才起线程（不拉图就不占着）。调用方须持有 _lock。"""
        while len(self._threads) < self.workers:
            thread = threading.Thread(target=self._pump, daemon=True)
            thread.start()
            self._threads.append(thread)

    def _pump(self):
        while True:
            task = self._queue.get()
            if task is None or self._stopped:
                return
            key, url = task
            try:
                self._work(key, url)
            finally:
                with self._lock:
                    self._pending.discard((key, url))

    def _work(self, key, url):
        pixmap = QPixmap()
        data = b""
        try:
            # 走 net：同一线程里连着拉的这几张共用一条连接，不必每张都重握手
            data = net.get(url, timeout=IMAGE_TIMEOUT)
            pixmap.loadFromData(data)
        except Exception:
            pass  # 拿不到就当空图，统一走下面的失败分支
        if data and not pixmap.isNull() and self.cache is not None:
            self.cache(url, data)  # 顺手存一份，下次启动直接读盘（见 thumbs.py）
        with self._lock:
            stopped = self._stopped
        if stopped:
            return  # 窗口都收了，别再往主线程发信号
        if pixmap.isNull():
            self.failed.emit(key)
        else:
            self.fetched.emit(key, pixmap)


class PriceDeltaDelegate(QStyledItemDelegate):
    """「现价」列的绘制：现价照常画，后面那截涨跌和剩余件数各自上色。

    一个 QTableWidgetItem 只有一种前景色，而「¥44 ↓6 · 2件」要三截颜色，所以
    这一列自己画：先让基类按平常的样子画（背景、隔行色、选中态、对齐都一样），只是
    交给它的文本先收窄成现价那半截，再按同一个文本矩形接着往后补上另两截。

    文本位置由基类说了算，这里不自己摆——列宽不够时基类会加省略号，位置对不上
    的话几截会叠在一起。
    """

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.text, _, _ = split_price_text(
            option.text, index.data(DELTA_ROLE), index.data(STOCK_ROLE)
        )

    def paint(self, painter, option, index):
        if not index.data(DELTA_ROLE) and not index.data(STOCK_ROLE):
            super().paint(painter, option, index)
            return

        super().paint(painter, option, index)  # 现价那半截（已由上面收窄）

        prefix, delta, stock = split_price_text(
            index.data(Qt.DisplayRole) or "",
            index.data(DELTA_ROLE),
            index.data(STOCK_ROLE),
        )
        style_option = QStyleOptionViewItem(option)
        self.initStyleOption(style_option, index)
        style = option.widget.style() if option.widget else QApplication.style()
        # 基类给文字留的那块地方：界面上"现价"取的就是它的左边缘
        text_rect = style.subElementRect(
            QStyle.SE_ItemViewItemText, style_option, option.widget
        )
        metrics = QFontMetrics(style_option.font)
        left = text_rect.left() + metrics.horizontalAdvance(prefix)

        painter.save()
        painter.setFont(style_option.font)
        for text, color in (
            (delta, index.data(DELTA_COLOR_ROLE)),
            (stock, index.data(STOCK_COLOR_ROLE)),
        ):
            if not text:
                continue  # 这一截这次没有（比如价格没变就只剩件数那截）
            rect = segment_rect(metrics, text_rect, left, text)
            if rect is None:
                break  # 挤不下就收掉这截和它右边那截：叠着画比少显示一处更糟
            painter.setPen(color or style_option.palette.text().color())
            painter.drawText(rect, Qt.AlignLeft | Qt.AlignVCenter, text)
            left += metrics.horizontalAdvance(text)
        painter.restore()


class NameDelegate(QStyledItemDelegate):
    """「商品名」列的绘制：自营商品名字前挂个「自营」徽标，店名另起一行弱化显示。

    为什么要自己画：一个 QTableWidgetItem 只有一种前景色、一行字，而这里要
    「徽标 + 名字」同一行、店名第二行还跟名字不同色。行高是跟着缩略图走的
    （IMAGE_SIZE + 8），本来就够两行，第二行不额外占横向空间——商品名列是最窄的
    一列，店名挤在同一行会把名字砍掉一多半。

    文字全由这里摆（交给基类的文本先清空），背景、隔行色、选中态、焦点框仍然
    交给基类：主题一换，这一格跟别的列一起变。
    """

    def paint(self, painter, option, index):
        style_option = QStyleOptionViewItem(option)
        self.initStyleOption(style_option, index)
        name = style_option.text
        # 基类只管背景/选中态/焦点框：文字自己摆，不让它再画一遍
        style_option.text = ""
        style = option.widget.style() if option.widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, style_option, painter, option.widget)

        # 基类给文字留的那块地方：列宽、内边距都跟别的列一致，别在这儿另定一套
        rect = style.subElementRect(
            QStyle.SE_ItemViewItemText, style_option, option.widget
        )
        if rect.width() <= 0 or rect.height() <= 0:
            return

        font = style_option.font
        name_metrics = QFontMetrics(font)
        shop = index.data(NAME_SHOP_ROLE) or ""
        shop_font = QFont(font)
        shop_font.setPointSizeF(max(MIN_SHOP_POINT_SIZE, font.pointSizeF() - 1.0))
        shop_metrics = QFontMetrics(shop_font)
        self_sold = bool(index.data(NAME_SELF_ROLE))
        selected = bool(option.state & QStyle.State_Selected)

        text_color = style_option.palette.color(
            QPalette.HighlightedText if selected else QPalette.Text
        )
        shop_color = index.data(NAME_SHOP_COLOR_ROLE)
        if selected:
            # 蓝底上灰字会糊：选中时店名改用高亮字色，只压一点透明度
            shop_color = QColor(text_color)
            shop_color.setAlpha(200)
        elif not isinstance(shop_color, QColor):
            shop_color = style_option.palette.color(QPalette.Mid)

        name_h = name_metrics.height()
        shop_h = shop_metrics.height() if shop else 0
        block_h = name_h + (SHOP_LINE_GAP + shop_h if shop else 0)
        top = rect.top() + max(0, (rect.height() - block_h) // 2)

        badge_w = 0
        if self_sold:
            badge_font = QFont(font)
            badge_font.setBold(True)
            badge_font.setPointSizeF(max(MIN_SHOP_POINT_SIZE, font.pointSizeF() - 1.0))
            badge_w = (
                QFontMetrics(badge_font).horizontalAdvance(SELF_BADGE_TEXT)
                + SELF_BADGE_PAD * 2
            )
            # 窄到放不下「徽标 + 一点点名字」时就只留名字：徽标画到格子外面，
            # 会盖住旁边那一列
            if badge_w + SELF_BADGE_GAP >= rect.width():
                badge_w = 0
            else:
                badge_h = min(name_h, SELF_BADGE_HEIGHT)
                badge_rect = QRect(
                    rect.left(), top + (name_h - badge_h) // 2, badge_w, badge_h
                )
                painter.save()
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.setPen(Qt.NoPen)
                painter.setBrush(theme.self_badge_color())
                painter.drawRoundedRect(
                    badge_rect, SELF_BADGE_RADIUS, SELF_BADGE_RADIUS
                )
                painter.setFont(badge_font)
                painter.setPen(QColor("#ffffff"))
                painter.drawText(badge_rect, Qt.AlignCenter, SELF_BADGE_TEXT)
                painter.restore()

        # 名字：给徽标让出位置，放不下就省略号（完整名字在悬停提示里）
        name_left = rect.left() + (badge_w + SELF_BADGE_GAP if badge_w else 0)
        name_rect = QRect(name_left, top, max(0, rect.right() - name_left + 1), name_h)
        painter.save()
        painter.setFont(font)
        painter.setPen(text_color)
        painter.drawText(
            name_rect,
            Qt.AlignLeft | Qt.AlignVCenter,
            name_metrics.elidedText(name, Qt.ElideRight, name_rect.width()),
        )
        if shop:
            shop_rect = QRect(
                rect.left(), top + name_h + SHOP_LINE_GAP, rect.width(), shop_h
            )
            painter.setFont(shop_font)
            painter.setPen(shop_color)
            painter.drawText(
                shop_rect,
                Qt.AlignLeft | Qt.AlignVCenter,
                shop_metrics.elidedText(shop, Qt.ElideRight, shop_rect.width()),
            )
        painter.restore()


def shop_line_text(shop, self_sold, checked=False) -> str:
    """悬停提示里的「店铺：…」那一行；没有可说的返回空串。

    checked 表示这件商品的店铺"问过了"：问过却没有店名（自营、或商品已被删除），
    只有后者需要明说——自营那一行已经在名字前面标着了。
    """
    if self_sold is True:
        return "店铺：会员购（自营）"
    if shop:
        return f"店铺：{shop}"
    if self_sold is False:
        return f"店铺：{UNKNOWN_SHOP_TEXT}"  # 是商家，但接口没给店名
    if checked:
        return f"店铺：{UNKNOWN_SHOP_TEXT}（商品可能已下架）"
    return ""


def shop_answer_is_final(record) -> bool:
    """缓存里这份店铺算不算"问清楚了"：有店名，或者已经确认过自营/商家。"""
    if not isinstance(record, dict):
        return False
    if record.get("shop_name"):
        return True
    return record.get("shop_self") is not None


def shop_recheck_due(record, now=None) -> bool:
    """"问过但认不出"的那条记录，该不该再问一遍。

    `shop_item_id` 有值、店名和自营标记都空，说明当初问出来的是「商品已删除」。
    这个结论会过期：商品可能重新上架，接口也可能偶发误报。所以隔
    SHOP_RECHECK_DAYS 天重问一次；问出了结果的行、没问过的行都不归这里管。

    时间戳缺失或认不出来时当成过期——宁可多问一次，也别让一次误报把一行永久钉死。
    """
    if not isinstance(record, dict) or record.get("shop_item_id") is None:
        return False
    if shop_answer_is_final(record):
        return False
    stamp = record.get("shop_checked_at")
    if not stamp:
        return True
    try:
        checked = datetime.fromisoformat(str(stamp))
    except ValueError:
        return True
    return ((datetime.now() if now is None else now) - checked) >= timedelta(
        days=SHOP_RECHECK_DAYS
    )


def name_tooltip(head, cluster_id, shop=None, self_sold=None, checked=False) -> str:
    """「商品名」格的悬停提示：名称（抓失败时是失败原因）+ 店铺 + clusterID。

    ID 没有单独一列（那点宽度给了商品名，见 HEADERS），这里是界面上唯一看得见、
    又能选中复制它的去处，所以首屏和抓取回填两处改名字的地方都走这里拼——分头拼
    早晚会只改一处，抓着抓着提示就变了样。head 还是占位符（…/—）时只报 ID，
    免得弹一句没信息量的提示。

    店铺那行只在有话说时才出现（见 shop_line_text）：还没查过的商品弹一句
    「店铺：未知」只会让人以为查失败了。
    """
    if head in ("", NO_DATA_TEXT, PENDING_TEXT):
        head = ""
    lines = [head] if head else []
    shop_line = shop_line_text(shop, self_sold, checked)
    if shop_line:
        lines.append(shop_line)
    lines.append(str(cluster_id))  # 最后一行：能直接粘进 watchlist.txt
    return "\n".join(lines)


class PreviewArea(QScrollArea):
    """看大图用的滚动区：滚轮在这儿改缩放，按住左键还能拖着挪画面。

    别的滚动区滚轮是滚内容，可看图的当口「往下滚一屏」没什么用——放大才是。
    放大到超出窗口之后，滚动条能一根一根拨，但按住图直接拖更顺手，所以拖动和
    滚动条走的是同一套滚动位置，滚动条照旧留着。

    鼠标事件接在塞进来的控件上，不接在自己身上：真机上鼠标点的是那个控件，
    它不认鼠标事件往外冒的时候中间还隔着 viewport，接在源头最稳，省得赌 Qt
    把后续的 move 送回谁手上。
    """

    wheeled = pyqtSignal(int)  # 滚轮这一格的垂直步长（往上为正）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._drag_from = None  # 按下时的屏幕坐标，None 表示没在拖
        self._drag_bar = (0, 0)  # 按下时两根滚动条的位置

    def setWidget(self, widget):
        """接住塞进来的控件，顺手把它的鼠标事件也接过来。"""
        old = self.widget()
        if old is not None:
            old.removeEventFilter(self)
        super().setWidget(widget)
        if widget is not None:
            widget.installEventFilter(self)

    def wheelEvent(self, event):
        self.wheeled.emit(event.angleDelta().y())
        event.accept()

    def eventFilter(self, obj, event):
        """拖动挪画面。按下的那一刻定基准，之后都按屏幕位移算，别看控件坐标。

        控件自己在滚动里挪位置，拿控件坐标算位移会跟着滚动一起漂，一拖就飞。
        """
        kind = event.type()
        if kind == QEvent.MouseButtonPress:
            return self._Press(event)
        if kind == QEvent.MouseMove and self._drag_from is not None:
            return self._Drag(event)
        if kind == QEvent.MouseButtonRelease and self._drag_from is not None:
            return self._Release(event)
        return super().eventFilter(obj, event)

    def _Press(self, event):
        if event.button() != Qt.LeftButton or not self._Pannable():
            return False  # 没超出可视区就没什么可挪的，别白拦事件
        self._drag_from = event.globalPos()
        self._drag_bar = (
            self.horizontalScrollBar().value(),
            self.verticalScrollBar().value(),
        )
        self.RefreshCursor()
        event.accept()
        return True

    def _Drag(self, event):
        delta = event.globalPos() - self._drag_from
        # 画面跟着手走：往右拖，图也该往右挪，所以滚动条要往回退
        self.horizontalScrollBar().setValue(self._drag_bar[0] - delta.x())
        self.verticalScrollBar().setValue(self._drag_bar[1] - delta.y())
        event.accept()
        return True

    def _Release(self, event):
        if event.button() != Qt.LeftButton:
            return False
        self._drag_from = None
        self.RefreshCursor()
        event.accept()
        return True

    def RefreshCursor(self):
        """超出可视区时给个张开的手，明示这儿能拖；拖起来就把手攥上。"""
        if self._drag_from is not None:
            self.viewport().setCursor(Qt.ClosedHandCursor)
        elif self._Pannable():
            self.viewport().setCursor(Qt.OpenHandCursor)
        else:
            self.viewport().unsetCursor()  # 没得拖就还回箭头，别给假希望

    def _Pannable(self):
        """图比可视区大才有的拖——这时候才有内容可挪，也才该给抓手。

        比的是控件的 minimumSize 而不是滚动条的 range：range 要等滚动区排完版
        才是新值，刚放大那一档问它还是旧的，会正好漏掉第一档。
        """
        widget = self.widget()
        if widget is None:
            return False
        viewport = self.viewport().size()
        return (
            widget.minimumWidth() > viewport.width()
            or widget.minimumHeight() > viewport.height()
        )


class ImagePreviewDialog(QDialog):
    """双击缩略图弹出的大图。

    开窗不等图：大图比缩略图大几百倍，下载要一会儿，所以先把窗口摆出来，
    里面写着「正在加载大图…」，图回来了再换上（见 MainWindow.OnPreviewFetched）。
    窗口不开模态——看图的当口还想顺手点点表格，是很自然的事。

    窗口尺寸不写死：默认就开得比较大，还能接着往大拖，图始终铺满可视区。
    在这之上滚轮继续放大（以「铺满」为 1 倍，最多 ZOOM_MAX 倍），放过头了
    滚动条自己会出来，按住图拖着挪或者拨滚动条都行。
    """

    def __init__(self, title="", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title or "商品图")
        self.pixmap = None
        self.zoom = 1.0  # 相对「铺满」的倍数，滚轮调的就是这个

        self.label = QLabel(PREVIEW_LOADING_TEXT)
        self.label.setAlignment(Qt.AlignCenter)  # 图比可视区小的时候居中，文字也是

        self.area = PreviewArea()
        self.area.setWidget(self.label)
        # 控件跟着可视区长大：图小的时候由 label 的居中把留白摊匀，
        # 图大的时候靠 label 的 minimumSize 把滚动条撑出来
        self.area.setWidgetResizable(True)
        self.area.setAlignment(Qt.AlignCenter)
        self.area.wheeled.connect(self.OnWheel)

        layout = QVBoxLayout(self)
        layout.addWidget(self.area)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._ApplyDefaultSize()

    def _ApplyDefaultSize(self):
        """开窗尺寸：尽量摊开，但别把标题栏和关闭按钮顶到屏幕外去。"""
        side = PREVIEW_DEFAULT_SIDE
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            side = min(side, avail.width() - 80, avail.height() - 160)
        side = max(side, PREVIEW_MIN_SIDE)
        self.setMinimumSize(PREVIEW_MIN_SIDE, PREVIEW_MIN_SIDE)
        self.resize(side, side + PREVIEW_BUTTON_ROW)

    def SetImage(self, pixmap):
        """贴上大图。缩放兜个底：CDN 裁剪理论上给的就是 PREVIEW_SIZE，万一不是也别撑破窗口。"""
        self.pixmap = pixmap
        self.label.setText("")
        self._Update()

    def SetFailed(self):
        self.label.setText(PREVIEW_FAILED_TEXT)

    def OnWheel(self, delta):
        """滚轮缩放：往上滚放大，往下滚最多缩回铺满，到顶就不再涨。"""
        if self.pixmap is None or not delta:
            return
        self.zoom = min(ZOOM_MAX, max(1.0, self.zoom * ZOOM_STEP ** (delta / 120)))
        self._Update()

    def resizeEvent(self, event):
        """窗口一变大变小就把图重排一遍——铺满的基准跟着可视区走。"""
        super().resizeEvent(event)
        self._Update()

    def _Update(self):
        """按当前缩放把图摆好：1 倍正好铺满可视区，再乘上滚轮给的倍数。

        尺寸取整往下走（int 而不是 round）：铺满那一档要是反过来把图撑出可视区
        一个像素，滚动条就会自己冒出来，看着像没铺满。
        """
        if self.pixmap is None:
            return
        viewport = self.area.viewport().size()
        fit = min(
            viewport.width() / self.pixmap.width(),
            viewport.height() / self.pixmap.height(),
        )
        size = QSize(
            max(1, int(self.pixmap.width() * fit * self.zoom)),
            max(1, int(self.pixmap.height() * fit * self.zoom)),
        )
        self.label.setMinimumSize(size)
        self.label.setPixmap(
            self.pixmap.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )
        # 拉到正中：放大后要看的多半是中间那块，不这么做每滚一格都从左上角看起，
        # 想往中间看还得自己拖回去。图没超出可视区时 range 是 0，这一步等于没做。
        #
        # 这里读到的 maximum 有时候还是上一档的（滚动条的 range 要等滚动区排完版
        # 才是最终值），居中会差几个像素；下一档就准了，看着不碍事，不值得为它去
        # 转一圈事件循环。
        for bar in (self.area.horizontalScrollBar(), self.area.verticalScrollBar()):
            bar.setValue(bar.maximum() // 2)
        # 能不能拖跟着尺寸走：刚放大到超出可视区就该换上抓手
        self.area.RefreshCursor()


class AddDialog(QDialog):
    """添加商品：多行输入 ID/链接（一行一个），比单行输入框多留了批量粘贴的余地。"""

    def __init__(self, dark: bool, parent=None):
        super().__init__(parent)
        self.setWindowTitle("添加商品")
        self.resize(480, 260)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("商品 ID 或分享链接，一行一个："))

        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText(ADD_PLACEHOLDER)
        theme.style_placeholder(self.editor, dark)  # 灰字，深浅主题下都要看得清
        layout.addWidget(self.editor)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确定")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.editor.setFocus()

    def text(self) -> str:
        return self.editor.toPlainText()


class SummaryDialog(QDialog):
    """一轮抓取跑完后的总结窗口：先说这一轮有几项、抓了多少件、花了多久，
    再分块列出明细。

    明细有三块（各一张小表，见 summary_sections）：价格变动、新增成交、
    低于预期价格；有累积时后面再接一块「自上次确认以来」（见 ack_html）。

    底部除了「关闭」还有「确认（标记已读）」：按下只把事报出去（acknowledged），
    自己既不关窗、也不改任何状态——累积那块刷新成什么样，由主窗口算好再塞回来
    （见 SetAck）。跟项目里"窗口只管摆、收，不认识 MainWindow"的规矩一致。

    不开模态（和看图那个窗口同理）：总结是"看一眼"的东西，读的时候顺手点点
    表格、打开个详情页都很自然，没必要把主窗口锁住。

    明细里的商品名可点（见 `_name_html`）：点了发 `name_clicked`，由主窗口把表格
    滚到那一件并选中它。报告不关，方便接着点别的条目。窗口自己不做跳转——它不
    认识 MainWindow，跟「确认」按钮同一个分工。

    什么都没有时也照样弹（用户要的是每轮都有个收尾交代），此时藏掉明细那块空框。
    """

    acknowledged = pyqtSignal()
    name_clicked = pyqtSignal(str)  # 商品名被点：参数是 clusterId

    def __init__(
        self, changes, deals, targets, total, failures, elapsed, dark,
        ack=None, parent=None,
    ):
        super().__init__(parent)
        self.changes = _dicts(changes)
        self.deals = _dicts(deals)
        self.targets = _dicts(targets)
        # 累积那块：count 为 0 等于"自上次确认以来什么都没发生"，跟没传一样处理
        self.ack = ack if isinstance(ack, dict) and ack.get("count") else None
        self.total = total
        self.failures = failures
        self.elapsed = elapsed  # 本轮实际耗时（秒，刨掉暂停），见 MainWindow.RunElapsed
        self.dark = dark  # SetAck 之后要按同一个主题重渲染
        self.setWindowTitle(SUMMARY_TITLE)
        self.setMinimumWidth(360)  # 没有明细时窗口会收得很窄，别让按钮挤成一团

        layout = QVBoxLayout(self)
        self.headline = QLabel()
        font = self.headline.font()
        font.setBold(True)  # 头一句「本次 N 项」要压过下面的明细
        self.headline.setFont(font)
        self.subtitle = QLabel()
        self.subtitle.setWordWrap(True)
        layout.addWidget(self.headline)
        layout.addWidget(self.subtitle)

        self.detail = QTextBrowser()
        # 链接不归它导航：自己的链接要交给主窗口跳表格，外部链接也不该在这里开
        self.detail.setOpenLinks(False)
        self.detail.setOpenExternalLinks(False)
        self.detail.anchorClicked.connect(self._OnAnchorClicked)
        self.detail.setReadOnly(True)  # 只读，但留着选中复制
        self.detail.setMinimumSize(520, 240)
        layout.addWidget(self.detail)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        # 确认是个动作按钮，不是收尾按钮，所以不进 Close/Reject 那一套：
        # 按了之后窗口留着，用户可能还想接着看本轮的明细
        self.btn_ack = buttons.addButton(ACK_BUTTON_TEXT, QDialogButtonBox.ActionRole)
        self.btn_ack.setToolTip(ACK_BUTTON_TIP)
        self.btn_ack.clicked.connect(self.acknowledged)
        layout.addWidget(buttons)

        self.SetDark(dark)
        # 定个大小而不是 adjustSize()：正文区的 sizeHint 跟着内容长，
        # 几十条变动时会把窗口撑成一条竖带。写死之后长清单在里面滚。
        if self.HasDetail():
            self.resize(620, 460)  # 三块明细都可能有，比只有变动时高一点
        else:
            self.resize(460, 180)  # 没有明细，矮一点就够

    def HasDetail(self) -> bool:
        """有没有要列的明细（决定正文区露不露、窗口开多大）。

        累积那块也算：本轮什么都可能没有，而攒了几轮没看的时候恰恰只有它有内容。
        """
        return bool(self.changes or self.deals or self.targets or self.ack)

    def _OnAnchorClicked(self, url):
        """点了正文里的链接：只认「跳到某件商品」那一种，其余一概不处理。

        不直接跳转是故意的——窗口不认识 MainWindow，也不知道表格长什么样；
        发个 clusterId 出去，谁开的窗口谁来落地。
        """
        text = url.toString()
        prefix = SUMMARY_ITEM_SCHEME + ":"
        if text.startswith(prefix):
            self.name_clicked.emit(text[len(prefix):])

    def SetAck(self, ack):
        """换掉累积那块（主窗口在用户点了确认之后叫一次）。

        窗口自己不去算新内容：它不知道缓存里有什么，也不认识 MainWindow。
        传 None（或 count 为 0）就是"清零了"，那块随即消失——那正是用户按完
        确认该看到的：屏幕上只剩本轮的明细。
        """
        self.ack = ack if isinstance(ack, dict) and ack.get("count") else None
        self.SetDark(self.dark)

    def SetDark(self, dark):
        """按主题重新渲染文案与配色（主窗口切换主题时再叫一次）。

        文案本来跟主题无关，但一起重渲染最省事——改动只有一处，
        不会出现"换了主题、数字还是旧的"这种对不上的情况。
        """
        self.dark = dark
        self.headline.setText(summary_headline(self.changes, self.deals, self.targets))
        self.subtitle.setText(
            summary_subtitle(self.total, self.failures, self.elapsed)
        )
        blocks = [
            summary_sections(self.changes, self.deals, self.targets, dark),
            ack_html(self.ack, dark),
        ]
        self.detail.setHtml(SECTION_SEPARATOR.join(block for block in blocks if block))
        self.detail.setVisible(self.HasDetail())  # 没有明细就别摆个空框


class ReorderableTable(QTableWidget):
    """行可以拖拽排序的表格：把行拖到别处松手，顺序就变了。

    表格只是"顺序"的视图——真正的顺序在 MainWindow.rows 和 watchlist.txt 里，
    所以这里算出落点后只发信号，一行都不自己搬。

    拖拽由本类整个接管（`startDrag` 里自己起一个 QDrag），不能退回用 Qt 现成的
    InternalMove：那条路上 Qt 搬完格子还会把源行从模型里删掉，表格就和窗口那边的
    行模型对不上了（QAbstractItemViewPrivate::clearOrRemove，拖拽的最终动作是
    Move 时触发）。想靠在 dropEvent 里把动作改成 Copy 拦住它也不行——Qt 只在
    候选集里挑动作，挑不中会静默退回默认动作（实测 Move→Copy 的降级无效）。
    自己起 QDrag 就没有这一步，`drag.exec_()` 的返回值没人接，源行自然没人动。
    """

    rows_dropped = pyqtSignal(list, int)  # 被拖的行号（升序）, 目标插入位置

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 关掉"覆盖"模式（默认是开的）：这模式是为"拖一格盖一格"设计的，
        # 和这里的"插到某两行之间"不是一回事
        self.setDragDropOverwriteMode(False)
        # 落点提示自己画（见 paintEvent）：Qt 自带的只在行上沿/下沿各 2px 内
        # 显示，一行的中间那 90% 压根没提示（实测那里给的是 OnViewport），
        # 拖动时等于看不见落点在哪儿
        self.setDropIndicatorShown(False)
        self._drop_at = None  # 正在拖时：落点（插入位置）；None 表示没在拖
        # 自动滚动也自己来：外面套的那个 QDrag 让 Qt 自带的那套不生效，
        # 拖到窗口边缘时页面纹丝不动，够不着屏幕外的行
        self.setAutoScroll(False)  # 关掉它，免得两边同时滚（或者只有它不滚）
        self._drag_pos = None      # 拖动中光标在可视区里的位置，滚动 tick 靠它更新落点
        self._drag_step = 0.0      # 每个 tick 滚多少像素（可带小数）；负数向上、正数向下
        self._drag_rest = 0.0      # 攒着还没滚的零头，见 _on_drag_scroll
        self._drag_scroll = QTimer(self)
        self._drag_scroll.setInterval(DRAG_SCROLL_INTERVAL_MS)
        self._drag_scroll.timeout.connect(self._on_drag_scroll)

    def startDrag(self, actions):
        """自己起拖拽，绕开 QAbstractItemView.startDrag 的"搬格子 + 删源行"。

        拖拽内容用模型自己的 mime（application/x-qabstractitemmodeldatalist），
        免得 Qt 那边 canDrop 认不出来，拖动过程中什么都不响应。
        """
        rows = self._selected_rows()
        if not rows:
            return
        mime = self.model().mimeData([
            self.model().index(row, col)
            for row in rows
            for col in range(self.columnCount())
        ])
        if mime is None:  # 模型给不出拖拽内容就干脆不拖，别起一个空拖拽
            return

        drag = QDrag(self)
        drag.setMimeData(mime)  # 所有权随之转移给 drag，不用自己释放
        pixmap, hotspot = self._drag_pixmap(rows)
        if not pixmap.isNull():
            drag.setPixmap(pixmap)
            drag.setHotSpot(hotspot)
        drag.exec_(Qt.MoveAction)
        drag.deleteLater()
        # 拖拽结束（松手、按 Esc 取消）后停止自动滚动；dropEvent 只覆盖"放下"那条路
        self._stop_drag_scroll()

    def dragEnterEvent(self, event):
        """只接自己拖自己；从文件管理器之类拖进来的内容一概不理。

        这一关就拦在这里：Qt 的规矩是 dragEnter 不接，后面的 dragMove / drop
        压根不会送过来，所以底下几处不用再各查一遍。
        （另外"从资源管理器拖文件进来"这类来源，source() 本来就是空的。）
        """
        if event.source() is self:
            super().dragEnterEvent(event)  # 交给 Qt：拖拽状态那一套还得它管
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        super().dragMoveEvent(event)  # 拖拽状态这些还得 Qt 管
        self._drag_pos = event.pos()
        self._set_drop_hint(self._drop_target(self._drag_pos))
        self._update_drag_scroll(event.pos())
        event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._stop_drag_scroll()
        self._set_drop_hint(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        """接住落点，交给窗口去重排——本类自己一行都不动。"""
        rows = self._selected_rows()
        target = self._drop_target(event.pos())
        self._stop_drag_scroll()
        self._set_drop_hint(None)
        if not rows:
            event.ignore()
            return
        event.accept()
        self.rows_dropped.emit(rows, target)

    def paintEvent(self, event):
        """正常画表格，顺带把落点那条横线画上。"""
        super().paintEvent(event)
        if self._drop_at is None:
            return
        y = self._drop_hint_y(self._drop_at)
        painter = QPainter(self.viewport())
        painter.setPen(QPen(self.palette().highlight().color(), 2))
        painter.drawLine(0, y, self.viewport().width(), y)

    # ---------------- 落点提示 ----------------

    def _set_drop_hint(self, target):
        """记住落点并重画那条横线；target 为 None 表示没有落点。"""
        if target != self._drop_at:
            self._drop_at = target
            self.viewport().update()

    def _drop_hint_y(self, target) -> int:
        """插入位置换算成横线的 y 坐标（行号会被滚动裁掉，所以得夹在可视区内）。"""
        viewport = self.viewport().rect()
        if target >= self.rowCount():
            rect = self.visualRect(self.model().index(self.rowCount() - 1, 0))
            y = rect.bottom() + 1 if rect.isValid() else viewport.bottom()
        else:
            rect = self.visualRect(self.model().index(target, 0))
            y = rect.top() if rect.isValid() else viewport.top()
        return max(viewport.top(), min(y, viewport.bottom()))

    # ---------------- 自动滚动 ----------------

    def _update_drag_scroll(self, pos):
        """按光标离上下边缘多远起停自动滚动：越靠边滚得越快，回到中间就停。

        pos 是可视区坐标（dragMoveEvent 给的就是这个）。到顶/到底时定时器会在
        tick 里自己停，这里只管"该不该滚、往哪边滚"。
        """
        y = pos.y()
        height = self.viewport().height()
        if y < DRAG_SCROLL_EDGE:
            depth = DRAG_SCROLL_EDGE - y
            step = -self._drag_scroll_step(depth)
        elif y > height - DRAG_SCROLL_EDGE:
            depth = y - (height - DRAG_SCROLL_EDGE)
            step = self._drag_scroll_step(depth)
        else:
            self._drag_scroll.stop()
            self._drag_step = 0.0
            self._drag_rest = 0.0  # 半路停了，零头作废，免得再压回边缘时先蹦一像素
            return
        self._drag_step = step
        if not self._drag_scroll.isActive():
            self._drag_scroll.start()

    @staticmethod
    def _drag_scroll_step(depth) -> float:
        """光标陷进边缘多深（像素）→ 每个 tick 滚多少像素：线性加速。

        返回浮点数，可以小于 1——慢档本来就是"好几个 tick 才挪一像素"，交给
        _on_drag_scroll 攒着滚。MIN_STEP 是刚进边缘那一档，MAX_STEP 是贴死边缘那一档，
        两档之间按陷进去的深度线性过渡。
        """
        ratio = min(1.0, max(0.0, depth) / DRAG_SCROLL_EDGE)
        return DRAG_SCROLL_MIN_STEP + (
            DRAG_SCROLL_MAX_STEP - DRAG_SCROLL_MIN_STEP
        ) * ratio

    def _on_drag_scroll(self):
        """定时器 tick：滚一格，并按新的滚动位置重算落点（光标没动，行动了）。

        一格常常不到一像素，所以零头得攒着：每次都 int(round()) 的话，慢档会全被
        抹成 0，页面压根不动。
        """
        if self._drag_pos is None:
            self._drag_scroll.stop()
            return
        bar = self.verticalScrollBar()
        want = self._drag_step + self._drag_rest
        pixels = int(want)  # 朝零取整：正负都不会冲过一像素，零头留到下次
        self._drag_rest = want - pixels
        if pixels:
            bar.setValue(bar.value() + pixels)
        hit_edge = (
            (self._drag_step < 0 and bar.value() == bar.minimum())
            or (self._drag_step > 0 and bar.value() == bar.maximum())
        )
        if hit_edge:
            self._drag_scroll.stop()  # 到顶/到底了，再滚也是空转
        # 滚动之后光标下面是别的行了，那条横线得跟着挪
        self._set_drop_hint(self._drop_target(self._drag_pos))

    def _stop_drag_scroll(self):
        """收掉自动滚动和拖动中的光标位置（松手、离开、取消拖拽都走这儿）。"""
        self._drag_scroll.stop()
        self._drag_pos = None
        self._drag_step = 0.0
        self._drag_rest = 0.0

    # ---------------- 内部 ----------------

    def _selected_rows(self):
        """当前选中的行号（升序）。

        拖拽开始和放下时都以选区为准——拖拽期间 Qt 不会动选区，
        两边拿到的是同一批行。
        """
        return sorted({index.row() for index in self.selectedIndexes()})

    def _drop_target(self, pos) -> int:
        """落点换算成插入位置：落在某行上半格就插它前面，下半格插它后面。"""
        index = self.indexAt(pos)
        if not index.isValid():
            return self.rowCount()  # 表格下方的空白区：挪到最后
        rect = self.visualRect(index)
        return index.row() + (1 if pos.y() > rect.center().y() else 0)

    def _drag_pixmap(self, rows):
        """被拖的那几行的截图，拖拽时跟着光标走，返回 (图, 光标在图上的位置)。"""
        rect = QRect()
        for row in rows:
            rect = rect.united(self.visualRect(self.model().index(row, 0)))
        rect = rect.intersected(self.viewport().rect())
        if rect.isEmpty():
            return QPixmap(), QPoint()
        cursor = self.viewport().mapFromGlobal(QCursor.pos())
        return self.viewport().grab(rect), cursor - rect.topLeft()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        # 先定主题标记：下面填单元格时要按它取颜色（「原价」的弱化色等），
        # 真正的样式在 InitUI 之后由 ApplyTheme 装上
        self.dark = False
        self.config, self.config_warnings = config.load_config()
        # 近期成交高亮：阈值换算成秒、颜色解析成画刷，启动时各算一次就够
        self.deal_highlight_seconds = self.config["deal_highlight_within_hours"] * 3600
        self.deal_highlight_brush = QBrush(
            theme.deal_highlight_color(self.config["deal_highlight_color"])
        )
        self.store = store.Store(store.default_db_path())
        # 构造阶段的提示（例如缓存库损坏已备份重建）要先留下来：
        # 后面任何一次正式操作都会清空 store.notes
        self.store_warnings = list(self.store.notes)
        # 历史走势单独放一个库：清缓存、清单同步都不该带走长期历史；
        # 这个库坏了也只是从下一次抓取重新攒，不影响当前价格与通知
        self.history = history_store.HistoryStore(
            history_store.default_history_db_path()
        )
        self.history_warnings = list(self.history.notes)
        self.last_note = ""      # 最近一次子模块降级提示的文案，供状态栏拼接
        self.watchlist_path = links.default_watchlist_path()
        self.watch_entries = []  # List[links.LinkEntry]，来自 watchlist.txt
        self.rows = []           # 表格行模型：见 MakeRow() 的字段说明
        # 分类：self.categories 是顺序（「未归类」固定最后），entry.category 记归属。
        # 表格行号 ≠ 商品下标：开了分类后每组前面多一行表头，下面三张表负责换算。
        self.categories = [links.UNCLASSIFIED]
        self.file_has_sections = False  # 清单文件里是否已有分类表头
        self.table_items = []     # 表格行 -> 商品下标（表头行是 None）
        self.item_rows = []       # 商品下标 -> 表格行
        self.table_categories = []  # 表格行 -> 分类名（商品行和表头行都有）
        self.section_rows = {}    # 分类名 -> 表头所在表格行
        self.section_ranges = {}  # 分类名 -> (start_item, end_item)（end 不含）
        self.category_buttons = []  # 分类跳转按钮，抓取中要禁用「＋ 分类」
        self.btn_new_category = None
        # 筛选栏的状态：条件开关、选中的关键词预设、搜索词。它们只活在本次运行里，
        # 重画表格/刷新清单都保留；筛选不改变 self.rows，只决定哪些行画进表格
        self.filter_conditions = {key: False for key, _, _ in FILTER_BUTTONS}
        self.filter_keyword = ""
        self.filter_search_text = ""
        self.filter_buttons = {}
        self.filter_keyword_combo = None
        self.filter_search = None
        self.filter_count_label = None
        self.btn_clear_filter = None
        self.filter_bar_widget = None
        self.btn_toggle_filter = None
        self.filter_expanded = False  # 筛选栏默认收起，点「展开筛选」才露出
        self.row_urls = {}       # 行号 -> 详情页链接
        self.row_images = {}     # 行号 -> 缩略图原始地址（下载回来时用来认领）
        self.icons = {}          # 缩略图原始地址 -> QPixmap，重画表格时复用
        # 缩略图地址 -> 正在等这张图的行号集合：同一张图只下一次，回来时一起贴上
        # （几个商品用同一张图是常事，行号在这儿只当"贴哪儿"用，重排后要核对）
        self.pending_images = {}
        self.poller = None
        self._orphan_pollers = []  # 换线程时没能当场等到的那些，等它们自己收尾（见 _RetirePoller）
        self.names_learned = False  # 本次抓取是否学到了新名称（决定要不要回写清单）
        self.poller_stopped = False  # 本次抓取是否被「停止抓取」中止
        self.last_unparsed = 0   # 上次读清单时认不出的行数（见 OnRefreshList 的重写判据）
        self.run_changes = []    # 本次抓取的价格变动，跑完弹总结用（见 price_change）
        self.run_deals = []      # 本次抓到的成交里新出现的几条（见 new_deals），按商品归拢
        self.run_targets = []    # 本次现价低于预期价的商品（见 SummaryDialog）
        self.run_failures = 0    # 本次抓取查询失败的条数：失败的那几件看不出变动
        self.run_total = 0       # 本次抓取的目标件数：总结里「共抓取 N 件」用它而不是
                                 # 清单总件数——「仅抓取新添加商品」只抓其中几件
        # 本次失败的行号。收尾时照它补抓一轮，失败数也按它现算（见 StartRetryPass）
        self.run_failed_rows = set()
        self.run_retried = False    # 补抓跑过了（只补一轮，不来回抓）
        self.run_retry_pass = False  # 正在跑的这轮是不是补抓，只影响进度文案
        # 本轮的计时：起点、已暂停的累计秒数、当前这次暂停的起点（见 RunElapsed）
        # 起点先落在建窗那一刻：没起过一轮就收尾（只有测试会这样）也不会崩
        self.run_started_at = time.monotonic()
        self.run_paused_seconds = 0.0
        self.run_paused_at = None
        self.run_elapsed = 0.0   # 收尾时算好存下来：总结窗口换主题重渲染时要拿它
        self.summary_dialog = None  # 最近一次弹的总结窗口，切主题时要跟着重画
        self.trend_dialog = None    # 当前打开的历史走势窗口
        # 最近一次正常跑完的总结快照（见 ShowSummary / OnShowLastSummary）。
        # 只留一份，不做栈：用户要的是「刚才那轮」，回溯更远的靠表格即可
        self.last_summary = None
        # 缩略图：key 是图片地址，下回来的字节顺手落盘（cache，见 thumbs.py）
        self.image_fetcher = ImageFetcher(cache=thumbs.save)
        self.image_fetcher.fetched.connect(self.OnImageFetched)
        self.image_fetcher.failed.connect(self.OnImageFailed)
        # 双击放大：另起一个 fetcher，因为它的 key 是预览请求号而不是地址。
        # 共用一个的话，两种号会混在一个槽里分不清谁是谁。
        # 它跟缩略图一样把字节落盘（key 带 PREVIEW_SUFFIX，不会盖掉 96 那张）
        self.preview_fetcher = ImageFetcher(cache=thumbs.save)
        self.preview_fetcher.fetched.connect(self.OnPreviewFetched)
        self.preview_fetcher.failed.connect(self.OnPreviewFailed)
        self.preview_seq = 0     # 大图请求号的发号器，一次一张，回包靠它认领
        self.previews = {}       # 未回来的大图请求号 -> (预览窗口, 图片地址)
        self.preview_images = {}  # 图片地址 -> 大图，看过的不再下一遍
        # 自动抓取：单次触发的定时器，每轮收尾时重挂（见 ScheduleAutoPoll）。
        # 不用周期定时器，是因为某一拍正撞上抓取时要额外写「跳过但别忘挂下一拍」，
        # 而单次触发天然就是「上一轮结束到下一轮开始」
        self.fetch_source = "manual"  # 这一轮是谁发起的：manual / auto
        # 下一拍到期的时刻：monotonic 是主口径，墙钟给休眠/改系统时间兜底
        # （判据见 AutoPollDue）。None = 没挂。
        self.auto_poll_due = None
        self.auto_poll_due_wall = None
        self.auto_poll_timer = QTimer(self)
        self.auto_poll_timer.setSingleShot(True)
        self.auto_poll_timer.timeout.connect(self.OnAutoPoll)
        # 企业微信推送（见 notifier.py）：要发的轮次里每条通知起一个小线程就完事，
        # 不发通知的轮次一个线程都不起。notify_queue 由「通知」那一节填，
        # last_notify_at 管限流——一轮里十件商品同时到价，只该收到一条消息
        self.notifier = notifier.Notifier()
        self.notifier.sent.connect(self.OnNotifySent)
        self.notifier.failed.connect(self.OnNotifyFailed)
        # 设置窗口里那颗「测试 Webhook」单独走一个 Notifier：测试结果只该回到
        # 设置窗口上（见 OnTestWebhook），落进状态栏的话，那一行滚动提示里就会
        # 多出一句不知道哪轮留下的「推送成功」
        self.test_notifier = notifier.Notifier()
        self.test_notifier.sent.connect(self.OnWebhookTestSent)
        self.test_notifier.failed.connect(self.OnWebhookTestFailed)
        self.settings_dialog = None  # 开着的那份设置窗口，测试结果要写回它上面
        self.notify_queue = []  # List[dict]：待推送的商品，字段见 BuildNotifyMarkdown
        # 限流的基准是「上次推送的时刻」，初值取负无穷表示「还没发过」。
        # 不能用 0.0：monotonic 走的是开机以来的秒数，开机头一分钟里启动程序，
        # 第一次推送就会被自己的限流挡掉——而边沿只发生一次，挡掉就是永远错过
        self.last_notify_at = float("-inf")
        self.InitUI()
        self.ApplyTheme(self.InitialDark())
        self.ScheduleAutoPoll()  # 开了自动抓取就挂上第一拍；没开就什么都不做

    # ---------------- 界面 ----------------

    def FetchTip(self) -> str:
        """「开始抓取」的提示：里头写着抓取间隔，改了设置要重拼一遍。"""
        return (f"逐个抓取价格，间隔 {self.config['poll_interval_seconds']:g} 秒\n"
                f"快捷键 {FETCH_SHORTCUT}")

    def LinkHeaderTip(self) -> str:
        """「链接」列头上的说明：里头写着详情页模板，改了设置要重拼一遍。"""
        return ("点击「打开」用浏览器访问商品详情页\n"
                f"链接由配置里的模板拼出：\n{self.config['detail_url_template']}")

    def InitUI(self):
        self.setWindowTitle("市集商品价格监视器")
        self.resize(1500, 900)

        central = QWidget()
        layout = QVBoxLayout(central)

        # 顶部第一行：「上次更新时间」。它说的是"这屏数据有多旧"，跟按钮不是一类东西；
        # 而且挤进按钮行会把窗口顶宽——七个按钮已经占到 1265px，默认窗口才 1500，
        # 这行字再加进去（约 290px）就溢出了。文字由 UpdateUpdatedLabel() 填。
        self.updated_label = QLabel()
        self.updated_label.setToolTip(
            "缓存里最新一次成功抓到价格的时间\n"
            "抓取失败的行不刷新它；一件都没抓到过时显示「尚未抓取过」"
        )
        # 清单都没读进来（比如没有 watchlist.txt）时也得有句话，空着比不显示还费解
        self.UpdateUpdatedLabel()
        # 自动抓取的状态跟它同一行、右对齐：也是「看一眼」的信息。本来打算搁在按钮行
        # 的主题按钮旁，但那一行加上它就超出了默认窗口宽度（见
        # test_updated_label_does_not_widen_the_window），这一行空着呢
        self.auto_poll_label = QLabel()
        self.auto_poll_label.setToolTip(AUTO_POLL_LABEL_TIP)
        self.UpdateAutoPollLabel()
        # 「查看上次总结」也搁这一行：按钮行已经有七个按钮，再加一个就顶到默认窗口
        # 宽度（那一行单是按钮就 1265px，见 test_updated_label_does_not_widen_the_window），
        # 而这一行除掉两截文字还空着大半
        self.btn_last_summary = QPushButton(LAST_SUMMARY_TEXT)
        self.btn_last_summary.setToolTip(LAST_SUMMARY_TIP)
        self.btn_last_summary.setEnabled(False)  # 有快照才点亮，见 ShowSummary
        self.btn_last_summary.clicked.connect(self.OnShowLastSummary)
        # 「未确认 N 项变化」/「已确认 · 3 小时前」也搁这一行：它说的是"总结里那块
        # 累积攒了多少"，跟旁边那个总结按钮是一回事，放一起才看得出关联。
        # 只是提示，动不了它——清零点在总结窗口里那个「确认」按钮上
        self.ack_label = QLabel()
        self.ack_label.setToolTip(ACK_LABEL_TIP)
        self.UpdateAckLabel()
        info_bar = QHBoxLayout()
        info_bar.addWidget(self.updated_label)
        info_bar.addStretch()
        info_bar.addWidget(self.auto_poll_label)
        info_bar.addWidget(self.ack_label)
        info_bar.addWidget(self.btn_last_summary)
        layout.addLayout(info_bar)

        # 顶部按钮行
        btn_bar = QHBoxLayout()
        self.btn_add = QPushButton("添加…")
        self.btn_delete = QPushButton("删除选中")
        self.btn_refresh_list = QPushButton("刷新列表")
        self.btn_fetch = QPushButton("开始抓取")
        self.btn_fetch_new = QPushButton("仅抓取新商品")
        self.btn_pause = QPushButton(PAUSE_TEXT)
        self.btn_stop = QPushButton("停止抓取")
        for btn, slot, tip in (
            (self.btn_add, self.OnAdd,
             "输入商品 ID 或分享链接（一行一个），追加写入 watchlist.txt 末尾"),
            (self.btn_delete, self.OnDeleteSelected,
             "把选中的商品从 watchlist.txt 和缓存中删除"),
            (self.btn_refresh_list, self.OnRefreshList,
             "重新读取 watchlist.txt（手工改动后点这里同步）\n"
             "全部行都认得出时，会顺手按规范格式重写一遍"), 
            (self.btn_fetch, self.OnFetchPrices, self.FetchTip()),
            (self.btn_fetch_new, self.OnFetchNew,
             "只抓还没有价格的商品（新添加的，以及一直没抓成功的），\n"
             "其他行的价格不动"),
            (self.btn_pause, self.OnTogglePause,
             "暂停 / 继续本次抓取（在两条商品之间生效，不打断正在进行的请求）"),
            (self.btn_stop, self.OnStopFetch,
             "中止本次抓取，已经抓到的结果会保留在表格和缓存里"),
        ):
            btn.setToolTip(tip)
            btn_bar.addWidget(btn)
        self.btn_add.clicked.connect(self.OnAdd)
        self.btn_delete.clicked.connect(self.OnDeleteSelected)
        self.btn_refresh_list.clicked.connect(self.OnRefreshList)
        self.btn_fetch.clicked.connect(self.OnFetchPrices)
        self.btn_fetch_new.clicked.connect(self.OnFetchNew)
        self.btn_pause.clicked.connect(self.OnTogglePause)
        self.btn_stop.clicked.connect(self.OnStopFetch)

        # F5 = 开始抓取。挂成窗口级快捷键，而不是给按钮 setShortcut：光标多半在
        # 表格里，按键先到的是表格，按钮收不到。
        self.shortcut_fetch = QShortcut(QKeySequence(FETCH_SHORTCUT), self)
        self.shortcut_fetch.setContext(Qt.WindowShortcut)
        self.shortcut_fetch.activated.connect(self.OnFetchPrices)

        btn_bar.addStretch()
        # 状态栏：文案长短全看运行时，用 StatusLabel 免得它把窗口顶宽
        self.progress_label = StatusLabel("就绪")
        # 设置钉在按钮行最右边：它弹的窗口是"改参数"的去处，跟左边那排"做事"的
        # 按钮不是一类，隔在最后一眼能找到
        self.btn_settings = QPushButton(SETTINGS_TEXT)
        self.btn_settings.setToolTip(SETTINGS_TIP)
        self.btn_settings.clicked.connect(self.OnOpenSettings)
        btn_bar.addWidget(self.progress_label)
        btn_bar.addWidget(self.btn_settings)
        layout.addLayout(btn_bar)

        # 分类跳转按钮：只在「开启分类」时显示。按钮多了会顶宽窗口，所以套一层
        # 横向滚动区，整行高度固定；关闭分类时整行藏起来，老界面一点不变。
        self.category_scroll = QScrollArea()
        self.category_scroll.setWidgetResizable(False)
        self.category_scroll.setFrameShape(QFrame.NoFrame)
        self.category_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.category_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.category_scroll.setFixedHeight(CATEGORY_BAR_HEIGHT)
        self.category_bar = QWidget()
        self.category_layout = QHBoxLayout(self.category_bar)
        self.category_layout.setContentsMargins(0, 0, 0, 0)
        self.category_layout.setSpacing(6)
        self.category_scroll.setWidget(self.category_bar)
        self.category_scroll.setVisible(False)
        # 分类按钮和「展开筛选」共用一行：分类开关关着时这行只剩右边的按钮，
        # 筛选栏收起后仍有地方把它叫回来
        category_row = QHBoxLayout()
        category_row.addWidget(self.category_scroll, 1)
        self.btn_toggle_filter = QPushButton(FILTER_EXPAND_TEXT)
        self.btn_toggle_filter.setToolTip(
            "展开 / 收起筛选栏\n收起后已勾的条件、关键词和搜索词仍然生效"
        )
        self.btn_toggle_filter.clicked.connect(self.ToggleFilterBar)
        category_row.addWidget(self.btn_toggle_filter, 0, Qt.AlignRight)
        layout.addLayout(category_row)

        # 筛选栏：默认收起，由上面那行的「展开筛选」按钮控制显隐；收起只是不占地方，
        # 已选条件仍然生效。
        # 条件开关可多选（取交集）；关键词预设来自 config 的 filter_keywords；
        # 搜索框匹配商品名 / clusterID / 分类 / 店铺名，空格分隔的多个词都须命中。
        self.filter_bar_widget = QWidget()
        filter_bar = QHBoxLayout(self.filter_bar_widget)
        filter_bar.setContentsMargins(0, 0, 0, 0)
        filter_bar.addWidget(QLabel(FILTER_LABEL_TEXT))
        for key, text, tip in FILTER_BUTTONS:
            button = QPushButton(text)
            button.setCheckable(True)
            button.setToolTip(tip + "\n再点一次取消；多个条件同时勾选时取交集")
            button.toggled.connect(
                lambda checked, name=key: self.OnFilterToggled(name, checked)
            )
            self.filter_buttons[key] = button
            filter_bar.addWidget(button)
        self.filter_keyword_combo = theme.ComboBox(dark=False)
        self.filter_keyword_combo.setToolTip(
            "按 config.toml 里的 filter_keywords 预设筛选商品名（不区分大小写）\n"
            "选「关键词：全部」就是不按关键词筛"
        )
        self.filter_keyword_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.filter_keyword_combo.setMinimumContentsLength(8)
        self.filter_keyword_combo.setMaximumWidth(180)
        self.filter_keyword_combo.currentIndexChanged.connect(
            self.OnFilterKeywordChanged
        )
        filter_bar.addWidget(self.filter_keyword_combo)
        self.filter_search = QLineEdit()
        self.filter_search.setPlaceholderText(FILTER_SEARCH_PLACEHOLDER)
        self.filter_search.setClearButtonEnabled(True)
        self.filter_search.setMinimumWidth(180)
        self.filter_search.setMaximumWidth(320)
        self.filter_search.setToolTip(
            "按商品名、clusterID、分类、店铺名搜索（不区分大小写）\n"
            "空格分隔的多个词都要命中；和上面的条件取交集"
        )
        self.filter_search.textChanged.connect(self.OnFilterSearchChanged)
        filter_bar.addWidget(self.filter_search, 1)
        self.filter_count_label = QLabel()
        self.filter_count_label.setToolTip(FILTER_COUNT_TIP)
        filter_bar.addWidget(self.filter_count_label)
        self.btn_clear_filter = QPushButton(FILTER_CLEAR_TEXT)
        self.btn_clear_filter.setToolTip("清空关键词、搜索词和所有筛选条件")
        self.btn_clear_filter.clicked.connect(self.ClearFilters)
        filter_bar.addWidget(self.btn_clear_filter)
        layout.addWidget(self.filter_bar_widget)
        self.filter_bar_widget.setVisible(self.filter_expanded)
        self.UpdateFilterPresets()
        self.UpdateFilterCountLabel()

        # 表格
        self.table = ReorderableTable(0, len(HEADERS))
        self.table.setHorizontalHeaderLabels(HEADERS)
        # 现价列自己画：现价和涨跌要两截颜色（见 PriceDeltaDelegate）
        self.table.setItemDelegateForColumn(COL_PRICE, PriceDeltaDelegate(self.table))
        # 商品名列也自己画：自营徽标 + 第二行的店名（见 NameDelegate）
        self.table.setItemDelegateForColumn(COL_NAME, NameDelegate(self.table))
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        # 行可拖拽排序（抓取中会被 SetBusy 关掉）
        self.table.setDragDropMode(QAbstractItemView.InternalMove)
        self.table.setAlternatingRowColors(True)
        # 序号槽（垂直表头）：排在数据列左边，横向滚动时钉在最左，不跟着列走
        row_number = self.table.verticalHeader()
        row_number.setVisible(True)
        row_number.setDefaultAlignment(Qt.AlignCenter)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        self.table.setIconSize(QSize(IMAGE_SIZE, IMAGE_SIZE))
        # 收藏那列只放一颗星：30 够「★」加左右留白了，宽了也是白占商品名的地
        header.resizeSection(COL_FAVORITE, 30)
        header.resizeSection(COL_IMG, IMAGE_SIZE + 8)
        # 要放得下「¥6.56 ↓0.73 · 1件」这种：现价、涨跌、剩余件数三截并排。
        # 190 是照更长的旧写法量的（那时最长的两种量到 173 和 203）；现在的写法去掉
        # 了箭头后的空格和件数前的「余」，每格都短了一截，所以眼下有富余。真放不下
        # 时（见 PriceDeltaDelegate）件数那截退到悬停提示里，不跟涨跌叠着画。
        header.resizeSection(COL_PRICE, 140)
        # 史低价跟原价/均价是一类参照值，宽度也照它们来；多出来的这 80 是从
        # 「商品名」那列（Stretch）身上抠的，其余列的宽度一个没动
        header.resizeSection(COL_LOW, 80)
        header.resizeSection(COL_EXPECT, 80)
        header.resizeSection(COL_REF, 80)
        header.resizeSection(COL_AVG, 80)
        # 成交三列只放个位数到五位数的成交量，100 就够；腾出来的 30 给「现价」列，
        # 免得去挤商品名——那列是 Stretch，加宽「现价」只会从它身上抠。
        for col in (COL_DEAL_BASE, COL_DEAL_BASE + 1, COL_DEAL_BASE + 2):
            header.resizeSection(col, 110)
        header.resizeSection(COL_LINK, 60)
        # 「价格走势」四个字量出来 68px，60 会把最后一个字截掉，70 刚好放下
        header.resizeSection(COL_TREND, 70)
        # 商品名占剩余全部横向空间
        header.setSectionResizeMode(COL_NAME, QHeaderView.Stretch)
        # 模板说明挂在「链接」列头上。以前是挂在主窗口上的，但 Qt 找 tooltip 会沿
        # 父链上溯，于是每个没设自己 tooltip 的单元格都会弹它。
        self.table.horizontalHeaderItem(COL_LINK).setToolTip(self.LinkHeaderTip())
        self.table.horizontalHeaderItem(COL_TREND).setToolTip(
            "点每行那格「查看」，查看本机每天的最低价与成交均价/成交量走势"
        )
        self.table.horizontalHeaderItem(COL_FAVORITE).setToolTip(FAVORITE_HEADER_TIP)
        self.table.horizontalHeaderItem(COL_LOW).setToolTip(LOWEST_HEADER_TIP)
        self.table.horizontalHeaderItem(COL_EXPECT).setToolTip(EXPECTED_HEADER_TIP)
        self.table.horizontalHeaderItem(COL_AVG).setToolTip(AVG_HEADER_TIP)
        self.table.horizontalHeaderItem(COL_NAME).setToolTip(NAME_HEADER_TIP)
        self.table.cellClicked.connect(self.OnCellClick)
        self.table.cellDoubleClicked.connect(self.OnCellDoubleClick)
        self.table.rows_dropped.connect(self.OnRowsDropped)
        # 右键菜单：只对商品行有用，用来换分类。表头行不弹
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.OnTableContextMenu)
        layout.addWidget(self.table)

        self.setCentralWidget(central)
        self.SetBusy(False)  # 空闲态：暂停/停止置灰

    # ---------------- 数据载入 ----------------

    def Note(self, *groups) -> str:
        """汇总子模块的降级提示：打印留档，返回可拼到状态栏的短句（没有则空串）。

        子模块（links/store）不抛异常，只把"这次哪里降级了"写进 notes 列表，
        统一在这里收集——留痕，但不打断用户正在做的事。
        """
        messages = [m for group in groups for m in (group or [])]
        for message in messages:
            print(f"[降级] {message}")
        return ("；" + "；".join(messages)) if messages else ""

    def _AddCategoryName(self, name):
        """把分类名收进顺序表：去重、拒绝保留名，未归类固定挪到最后。"""
        clean = links.parse_section(f"- {name}") if name is not None else ""
        if not clean:
            return
        if clean == links.UNCLASSIFIED:
            if links.UNCLASSIFIED in self.categories:
                self.categories.remove(links.UNCLASSIFIED)
            self.categories.append(links.UNCLASSIFIED)
            return
        if clean not in self.categories:
            at = (
                len(self.categories) - 1
                if self.categories and self.categories[-1] == links.UNCLASSIFIED
                else len(self.categories)
            )
            self.categories.insert(at, clean)

    def LoadWatchlist(self, path, show_errors=True):
        """读取清单 -> 同步缓存 -> 重建表格。"""
        notes = []
        stats = {}
        try:
            entries = links.load_links(path, notes, stats)
        except OSError as err:
            if show_errors:
                QMessageBox.warning(self, "读取失败", f"读取 watchlist 出错：\n{err}")
            return False
        self.watchlist_path = path
        self.watch_entries = entries
        self.file_has_sections = bool(stats.get("sections"))
        # 分类顺序取文件里的表头顺序；商品里出现但表头没列到的（手工粘贴等）
        # 补在「未归类」之前。未归类永远最后，哪怕是文件里写在中间的。
        self.categories = []
        for section in stats.get("sections", []):
            self._AddCategoryName(section)
        for entry in entries:
            self._AddCategoryName(entry.category)
        self._AddCategoryName(links.UNCLASSIFIED)
        # 记下认不出的行数：>0 时清单不能重写（重写是按解析结果重排的，
        # 那几行会被写没），见 OnRefreshList
        self.last_unparsed = stats.get("unparsed", 0)
        added, removed = self.store.sync(
            [(e.cluster_id, e.name, e.favorite) for e in entries]
        )
        # store.notes 每次操作都会重置，必须紧接着读；下面 RebuildRows 会查缓存
        self.last_note = self.Note(notes, self.store.notes)
        # 保留本次运行已抓到的值：手动改完清单点「刷新商品列表」时，
        # 已查到的价格不该退回「—」（值按 clusterId 对齐，重排/增删都安全）。
        # 启动时 self.rows 还是空的，这条保留对首次载入没有任何影响。
        self.RebuildRows()
        self.progress_label.setText(
            f"共 {len(self.rows)} 件商品（缓存新增 {added}，删除 {removed}）"
            f"，点「开始抓取」开始查询" + self.last_note
        )
        return True

    def MakeRow(self, entry):
        """行模型字段：

        entry          LinkEntry，来自清单（本工具只跟踪清单里的商品）
        record         缓存记录（名称、缩略图、上次抓到的价格）
        values         本次运行抓到的结果，表格重建时用来保留已显示的数据
        delta          本次抓取相比上次缓存价格的涨跌 (文本, 变化量)，没得比就是 None
        price_cleared  这一行在本次抓取里还没轮到，价格格留成「--」

        收藏以清单为准（entry.favorite），缓存里那份（record["favorite"]）只是
        备份——sync 已经把清单的收藏推进缓存了，两边平时一致；不一致时（手改过
        库、缓存坏了重建）该信清单，它是用户意图的家。
        """
        return {
            "entry": entry,
            "record": self.store.get_item(entry.cluster_id),
            "values": None,
            "delta": None,
            "price_cleared": False,
        }

    def RebuildRows(self, keep_values=True):
        """按清单重建行模型；keep_values=False 时丢弃本次抓到的数据。

        商品按 self.categories 的顺序分组，类内保持清单里的先后。分组只动行模型，
        不碰文件：分类表头只在 RenderTable 里按开关决定画不画。
        """
        old = {}
        if keep_values:
            old = {
                item["entry"].cluster_id: (
                    item.get("values"), item.get("delta"), item.get("price_cleared")
                )
                for item in self.rows
            }
        for entry in self.watch_entries:
            self._AddCategoryName(entry.category)
            entry.category = (
                links.parse_section(f"- {entry.category or links.UNCLASSIFIED}")
                or links.UNCLASSIFIED
            )
        buckets = {category: [] for category in self.categories}
        for entry in self.watch_entries:
            if entry.category == links.ALL_CATEGORY:
                entry.category = links.UNCLASSIFIED
            buckets.setdefault(entry.category, []).append(entry)
        rows = []
        for category in self.categories:
            for entry in buckets.get(category, []):
                item = self.MakeRow(entry)
                values, delta, cleared = old.get(entry.cluster_id, (None, None, False))
                item["values"] = values
                item["delta"] = delta
                item["price_cleared"] = cleared
                rows.append(item)
        self.rows = rows
        self.watch_entries = [item["entry"] for item in rows]
        self.RenderTable()

    def NumberRows(self):
        """重编序号。序号是商品下标（1..N），不是表格行号。

        开了分类后每组前面多一行表头，表头行的序号留空；商品行仍按 1..N 编，
        这样「第 N 件」不会因为加了几条分类表头就变。
        """
        labels = []
        for item_index in self.table_items:
            labels.append("" if item_index is None else str(item_index + 1))
        self.table.setVerticalHeaderLabels(labels)
        # 按最大序号定宽，涨到两位数、三位数时它自己会变宽；位数没变就不动，
        # 免得每重画一次就抖一下
        count = len(self.rows)
        header = self.table.verticalHeader()
        width = header.fontMetrics().horizontalAdvance(str(max(count, 1))) + ROW_NUMBER_PADDING
        if header.width() != width:
            header.setFixedWidth(width)

    def ItemIndexAt(self, table_row):
        """表格行号 -> 商品下标；表头行/越界返回 None。"""
        if isinstance(table_row, int) and not isinstance(table_row, bool):
            if 0 <= table_row < len(self.table_items):
                return self.table_items[table_row]
        return None

    def TableRowOfItem(self, item_index):
        """商品下标 -> 表格行号；越界返回 None。"""
        if isinstance(item_index, int) and not isinstance(item_index, bool):
            if 0 <= item_index < len(self.item_rows):
                return self.item_rows[item_index]
        return None

    def FillHeaderRow(self, row, category, count=None):
        """填一行横跨整个表格的分类表头。"""
        if count is None:
            count = sum(1 for item in self.rows if item["entry"].category == category)
        cell = QTableWidgetItem(f"  {category}  ·  {count} 件")
        cell.setFlags(Qt.ItemIsEnabled)
        cell.setBackground(QBrush(theme.section_bg_color(self.dark)))
        cell.setForeground(QBrush(theme.section_text_color(self.dark)))
        font = cell.font()
        font.setBold(True)
        cell.setFont(font)
        cell.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        cell.setToolTip(f"{category}：{count} 件商品；点上方分类按钮可跳转")
        self.table.setItem(row, 0, cell)
        self.table.setSpan(row, 0, 1, self.table.columnCount())
        self.table.setRowHeight(row, SECTION_HEIGHT)

    def RenderTable(self):
        """按行模型重画整张表（已抓到的数据通过 values 保留）。

        这里把「商品下标」和「表格行号」分开：关闭分类时两者相同；开启后每组
        前面插一行表头，所有按行号读写表格的地方都得先经过 ItemIndexAt /
        TableRowOfItem，不能再用 self.rows[row] 直接当商品取。
        """
        self.table.clearSpans()
        self.table.setRowCount(0)
        self.table_items = []
        self.item_rows = [None] * len(self.rows)
        self.table_categories = []
        self.section_rows = {}
        self.section_ranges = {}

        # 防御性一行：行模型里如果冒出新分类（手工改过内存），先补进顺序表，
        # 否则下面的分组会把它漏掉
        for item in self.rows:
            self._AddCategoryName(item["entry"].category)

        # 筛选只决定「画哪些商品」，self.rows 的顺序和内容一个都不动；
        # 分类表头在这时也只画还有可见商品的那些类
        visible = self.VisibleItemIndices()
        filtering = self.FiltersActive()
        buckets = {category: [] for category in self.categories}
        for item_index in visible:
            item = self.rows[item_index]
            buckets.setdefault(item["entry"].category, []).append(item_index)

        plan = []
        if self.config["categories_enabled"]:
            for category in self.categories:
                if filtering and not buckets.get(category):
                    continue  # 筛选时没有命中商品的分类不画空表头
                plan.append(("header", category))
                for item_index in buckets.get(category, []):
                    plan.append(("item", item_index))
        else:
            for item_index in visible:
                plan.append(("item", item_index))

        self.table.setRowCount(len(plan))
        self.table.clearContents()
        self.row_urls.clear()
        self.row_images.clear()  # 行号会整体挪位，缩略图的归属得跟着重算

        for row, (kind, value) in enumerate(plan):
            if kind == "header":
                category = value
                self.table_items.append(None)
                self.table_categories.append(category)
                self.section_rows[category] = row
                self.FillHeaderRow(
                    row, category, len(buckets.get(category, []))
                )
            else:
                item_index = value
                item = self.rows[item_index]
                category = item["entry"].category
                self.table_items.append(item_index)
                self.item_rows[item_index] = row
                self.table_categories.append(category)
                self.FillRow(row, item)
        # 分类在行模型里的区间按全部行算（不管筛没筛）——拖拽落点拿它当商品下标
        # 边界，拿可见行数去加会错位到别的商品上
        for category in self.categories:
            all_items = [
                i for i, item in enumerate(self.rows)
                if item["entry"].category == category
            ]
            start = all_items[0] if all_items else self._CategoryStart(category)
            end = all_items[-1] + 1 if all_items else start
            self.section_ranges[category] = (start, end)
            if not self.config["categories_enabled"]:
                shown = buckets.get(category, [])
                self.section_rows[category] = shown[0] if shown else None

        self.NumberRows()
        self.UpdateCategoryBar()
        self.UpdateFilterCountLabel()
        self.UpdateUpdatedLabel()
        # 顶部那句累积状态跟着重画一起刷新（增删、排序、刷新清单、确认之后都会走到
        # 这儿）：它数的是"清单里这些商品攒了多少变化"，商品没了就得跟着变
        self.UpdateAckLabel()

    def _CategoryStart(self, category):
        """空分类在行模型里的插入位置（它前面的分类件数之和）。"""
        at = 0
        for name in self.categories:
            if name == category:
                return at
            at += sum(1 for item in self.rows if item["entry"].category == name)
        return at

    def _CategoryEndIndex(self, category, rows):
        """在 rows 里，category 这一类的末尾下标（插到它后面用）。"""
        at = 0
        for name in self.categories:
            count = sum(1 for item in rows if item["entry"].category == name)
            if name == category:
                return at + count
            at += count
        return len(rows)

    def UpdateCategoryBar(self):
        """重建分类跳转按钮：全部 / 各分类 / 未归类 / ＋ 分类。"""
        while self.category_layout.count():
            entry = self.category_layout.takeAt(0)
            widget = entry.widget()
            if widget is not None:
                widget.deleteLater()
        self.category_buttons = []
        self.btn_new_category = None
        if not self.config["categories_enabled"]:
            self.category_scroll.setVisible(False)
            return

        visible = self.VisibleItemIndices()
        counts = {category: 0 for category in self.categories}
        for item_index in visible:
            item = self.rows[item_index]
            category = item["entry"].category
            counts[category] = counts.get(category, 0) + 1

        def add(label, slot, tip):
            button = QPushButton(label)
            button.setToolTip(tip)
            button.clicked.connect(slot)
            self.category_layout.addWidget(button)
            # 重画时窗口已经显示着，新按钮默认是 hidden；不显式 show 一下，
            # layout 的 sizeHint 会把它当空气，分类按钮整排就塌成 0 高
            button.show()
            self.category_buttons.append(button)
            return button

        add(
            f"{links.ALL_CATEGORY} {len(visible)}",
            self.ScrollToTop,
            "回到表格最上面",
        )
        for category in self.categories:
            add(
                f"{category} {counts.get(category, 0)}",
                lambda _checked=False, name=category: self.ScrollToCategory(name),
                f"跳到「{category}」分类的表头",
            )
        self.btn_new_category = add(
            "＋ 分类", self.OnNewCategory, "在「未归类」之前新建一个空分类"
        )
        self.category_bar.adjustSize()
        self.category_scroll.setVisible(True)
        if self.btn_new_category is not None:
            self.btn_new_category.setEnabled(not self.IsPolling())

    # ---------------- 筛选 ----------------

    def FiltersActive(self) -> bool:
        """有没有任何一个筛选条件生效（用来决定是否跳过重画等）。"""
        return (
            any(self.filter_conditions.values())
            or bool(self.filter_keyword.strip())
            or bool(self.filter_search_text.strip())
        )

    def VisibleItemIndices(self):
        """当前筛选下该画进表格的商品下标；没开筛选就是全部。"""
        if not self.FiltersActive():
            return list(range(len(self.rows)))
        return [
            i for i, item in enumerate(self.rows) if self.ItemMatchesFilters(item)
        ]

    @staticmethod
    def CurrentPriceValues(item):
        """筛选用到的现价 / 售罄 / 30日均价：跟表格显示同一优先级。

        本次抓到了就取本次的，抓失败或还没抓过退回缓存里上一轮的——跟
        SetPriceCells 的口径一致，筛选结果才跟屏幕上看到的那一行对得上。
        """
        values = item.get("values") or {}
        record = item.get("record") or {}
        if values.get("ok"):
            return (
                values.get("price"),
                values.get("sold_out"),
                values.get("avg_price"),
            )
        return (
            record.get("price_text"),
            record.get("sold_out"),
            record.get("avg_text"),
        )

    def ItemMatchesFilters(self, item) -> bool:
        """这件商品是否满足当前全部筛选条件（条件之间取交集）。"""
        entry = item["entry"]
        record = item.get("record") or {}
        values = item.get("values") or {}
        conditions = self.filter_conditions

        if conditions.get("favorite") and not entry.favorite:
            return False
        price, sold_out, avg = self.CurrentPriceValues(item)
        if conditions.get("lowest") and not at_lowest(
            price, record.get("lowest_price"), sold_out
        ):
            return False
        if conditions.get("target"):
            if not expected_display(entry.expected_price) or not expected_reached(
                entry.expected_price, price, sold_out
            ):
                return False
        if conditions.get("avg") and not below_average(price, avg, sold_out):
            return False

        name = (
            values.get("name")
            or record.get("name")
            or entry.name
            or entry.cluster_id
        )
        keyword = self.filter_keyword.strip()
        if keyword and keyword.casefold() not in str(name).casefold():
            return False

        terms = self.filter_search_text.casefold().split()
        if terms:
            shop = values.get("shop")
            shop_name = (
                shop.get("name")
                if isinstance(shop, dict) and isinstance(shop.get("name"), str)
                else ""
            ) or record.get("shop_name") or ""
            haystack = " ".join(
                str(part)
                for part in (name, entry.cluster_id, entry.category, shop_name)
                if part
            ).casefold()
            if not all(term in haystack for term in terms):
                return False
        return True

    def ApplyFilters(self):
        """筛选条件变了：重画表格，选中态按商品搬回去。"""
        selected = self.SelectedClusterIds()
        self.RenderTable()
        self.SelectItems(selected)

    def RefreshFilteredView(self) -> bool:
        """数据变了之后如果开着筛选就重画（抓取回填、改收藏/预期价后调）。"""
        if not self.FiltersActive():
            return False
        selected = self.SelectedClusterIds()
        self.RenderTable()
        self.SelectItems(selected)
        return True

    def OnFilterToggled(self, key, checked):
        if key not in self.filter_conditions:
            return
        self.filter_conditions[key] = bool(checked)
        self.ApplyFilters()

    def OnFilterKeywordChanged(self, index):
        if self.filter_keyword_combo is None:
            return
        value = self.filter_keyword_combo.itemData(index)
        self.filter_keyword = value if isinstance(value, str) else ""
        self.ApplyFilters()

    def OnFilterSearchChanged(self, text):
        self.filter_search_text = text or ""
        self.ApplyFilters()

    def ClearFilters(self):
        """清空所有筛选条件并重画表格（筛选栏的「清除筛选」按钮）。"""
        self.filter_conditions = {key: False for key, _, _ in FILTER_BUTTONS}
        self.filter_keyword = ""
        self.filter_search_text = ""
        for button in self.filter_buttons.values():
            button.blockSignals(True)
            button.setChecked(False)
            button.blockSignals(False)
        if self.filter_keyword_combo is not None:
            self.filter_keyword_combo.blockSignals(True)
            self.filter_keyword_combo.setCurrentIndex(0)
            self.filter_keyword_combo.blockSignals(False)
        if self.filter_search is not None:
            self.filter_search.blockSignals(True)
            self.filter_search.clear()
            self.filter_search.blockSignals(False)
        self.ApplyFilters()

    def ToggleFilterBar(self):
        """展开 / 收起筛选栏（条件本身不因收起而清空）。"""
        self.SetFilterExpanded(not self.filter_expanded)

    def SetFilterExpanded(self, expanded: bool):
        self.filter_expanded = bool(expanded)
        if self.filter_bar_widget is not None:
            self.filter_bar_widget.setVisible(self.filter_expanded)
        self.UpdateFilterToggleLabel()

    def UpdateFilterToggleLabel(self):
        """按钮文案：收起时说「展开筛选」，有筛选生效时多一句「筛选中」。"""
        if self.btn_toggle_filter is None:
            return
        if self.filter_expanded:
            text = FILTER_COLLAPSE_TEXT
        elif self.FiltersActive():
            text = FILTER_EXPAND_ACTIVE_TEXT
        else:
            text = FILTER_EXPAND_TEXT
        self.btn_toggle_filter.setText(text)
        self.btn_toggle_filter.setIcon(self.FilterArrowIcon(
            self.filter_expanded, self.dark
        ))
        self.btn_toggle_filter.setIconSize(
            QSize(FILTER_ARROW_SIZE, FILTER_ARROW_SIZE)
        )

    @staticmethod
    def FilterArrowIcon(expanded: bool, dark: bool):
        """画一颗方向随状态变的三角形：收起朝右、展开朝下。

        不用字符（▶ / ▼）：它们依赖字体有没有那颗字形，缺字时界面上会变成一个
        方框；自绘成 QIcon 就跟 QSS 的文字色一起走，深浅主题都稳。
        """
        pixmap = QPixmap(FILTER_ARROW_SIZE, FILTER_ARROW_SIZE)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(theme.button_text_color(dark)))
        points = (
            ((1, 2), (9, 2), (5, 9)) if expanded
            else ((2, 1), (9, 5), (2, 9))
        )
        painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))
        painter.end()
        return QIcon(pixmap)

    def FilterPresets(self):
        """配置里的关键词预设：只收非空字符串，配置校验已经清洗过一遍。"""
        raw = self.config.get("filter_keywords") or []
        if not isinstance(raw, (list, tuple)):
            return []
        return [item for item in raw if isinstance(item, str) and item.strip()]

    def UpdateFilterPresets(self):
        """按配置重建关键词下拉框；原来选的那个还在就接着选中，没了就清掉。"""
        combo = self.filter_keyword_combo
        if combo is None:
            return
        keywords = self.FilterPresets()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(FILTER_KEYWORD_ALL_TEXT, "")
        for keyword in keywords:
            combo.addItem(f"关键词：{keyword}", keyword)
        index = combo.findData(self.filter_keyword)
        if index < 0:
            self.filter_keyword = ""
            index = 0
        combo.setCurrentIndex(index)
        combo.blockSignals(False)

    def UpdateFilterCountLabel(self):
        """筛选栏右边那句「共 N 件」/「筛选出 X / N 件」。"""
        if self.filter_count_label is None:
            return
        total = len(self.rows)
        if self.FiltersActive():
            shown = len(self.VisibleItemIndices())
            text = FILTER_COUNT_ACTIVE_TEXT.format(shown=shown, total=total)
        else:
            text = FILTER_COUNT_TEXT.format(total=total)
        self.filter_count_label.setText(text)
        self.UpdateFilterToggleLabel()

    def ScrollToTop(self):
        self.table.scrollToTop()

    def ScrollToCategory(self, category):
        """把某一类的表头滚到表格顶部；分类未开启时什么也不做。"""
        if not self.config["categories_enabled"]:
            return
        row = self.section_rows.get(category)
        if row is None:
            return
        cell = self.table.item(row, 0)
        if cell is not None:
            self.table.scrollToItem(cell, QAbstractItemView.PositionAtTop)

    def OnNewCategory(self):
        """新建一个空分类：插在「未归类」之前，并立即写回清单。"""
        if self.IsPolling():
            return
        text, ok = QInputDialog.getText(
            self, "新建分类", "分类名（会写成 watchlist 里的「- 分类名」）："
        )
        if not ok:
            return
        name = links.parse_section(f"- {text}")
        if not name:
            QMessageBox.warning(
                self, "分类名不可用",
                f"分类名不能为空，也不能用保留名「{links.ALL_CATEGORY}」。",
            )
            return
        if name in self.categories:
            self.ScrollToCategory(name)
            self.progress_label.setText(f"分类「{name}」已经存在")
            return
        self._AddCategoryName(name)
        self.RenderTable()
        self.ScrollToCategory(name)
        if self.SaveWatchlist():
            self.progress_label.setText(
                f"已新建分类「{name}」，可以把商品右键移进去" + self.last_note
            )
        else:
            # 写文件失败就别留一个只在内存里的空分类，免得用户接着往里放商品，
            # 下次刷新时这些归属全没了
            self.categories.remove(name)
            self.RenderTable()

    def OnTableContextMenu(self, pos):
        """右键商品行：移动到某个分类（追加到该类末尾）。"""
        if self.IsPolling():
            return
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        row = index.row()
        item_index = self.ItemIndexAt(row)
        if item_index is None:
            return  # 表头行不弹菜单
        if row not in {i.row() for i in self.table.selectedIndexes()}:
            self.table.clearSelection()
            self.table.selectRow(row)
        menu = QMenu(self)
        trend_action = menu.addAction("查看价格走势…")
        trend_action.triggered.connect(self.OnShowTrend)
        menu.addSeparator()
        move_menu = menu.addMenu("移动到分类")
        for category in self.categories:
            action = move_menu.addAction(f"{category}（末尾）")
            action.triggered.connect(
                lambda _checked=False, name=category: self.MoveSelectedToCategory(name)
            )
        menu.addSeparator()
        delete_action = menu.addAction("删除选中商品…")
        delete_action.triggered.connect(self.OnDeleteSelected)
        menu.exec_(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def OnShowTrend(self):
        """右键「查看价格走势」：只读窗口，不触发抓取、不改清单。"""
        item_index = None
        for index in self.table.selectedIndexes():
            item_index = self.ItemIndexAt(index.row())
            if item_index is not None:
                break
        if item_index is None:
            QMessageBox.information(self, "提示", "请先选中要查看的商品。")
            return
        item = self.rows[item_index]
        cluster_id = item["entry"].cluster_id
        name = (
            item["entry"].name
            or (item["record"] or {}).get("name")
            or cluster_id
        )
        if self.trend_dialog is not None:
            self.trend_dialog.close()

        def provider(days):
            rows = self.history.series(cluster_id, days)
            record = self.store.get_item(cluster_id) or item["record"] or {}
            lowest_fen = parser.price_fen(record.get("lowest_price"))
            note = self.Note(self.history.notes, self.store.notes)
            return rows, lowest_fen, note

        dialog = trend_dialog.TrendDialog(
            name, cluster_id, provider, self.dark,
            self,
        )
        dialog.clear_item_requested.connect(
            lambda _checked=False: self.ClearTrendHistory(dialog, cluster_id, name)
        )
        dialog.clear_all_requested.connect(
            lambda _checked=False: self.ClearTrendHistory(dialog, None, "")
        )
        dialog.finished.connect(lambda: self._TrendClosed(dialog))
        self.trend_dialog = dialog
        dialog.show()

    def ClearTrendHistory(self, dialog, cluster_id, name):
        """清除历史要确认：删掉就攒不回来了，但缓存和清单一点不动。"""
        if cluster_id is None:
            title, text = "清除全部历史", (
                "清空整个历史库？\n\n"
                "本机最低价、官方日线和本机整理的成交走势都会删掉，且无法恢复。\n"
                "监视清单、预期价、缓存里的当前价格和通知设置不受影响。"
            )
        else:
            title, text = "清除历史", (
                f"清除「{name}」的全部历史？\n\n"
                "删除后只能从下一次抓取重新积累，旧数据无法恢复。\n"
                "清单和缓存不受影响。"
            )
        answer = QMessageBox.question(
            self, title, text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if answer != QMessageBox.Yes:
            return
        ok = (
            self.history.clear_all() if cluster_id is None
            else self.history.clear_item(cluster_id)
        )
        note = self.Note(self.history.notes)
        if ok:
            dialog.reload()
            self.progress_label.setText("历史数据已清除" + note)
        else:
            self.progress_label.setText("历史数据清除失败" + note)

    def _TrendClosed(self, dialog):
        if self.trend_dialog is dialog:
            self.trend_dialog = None
        dialog.deleteLater()

    def MoveSelectedToCategory(self, category):
        """把选中的商品移到目标分类末尾，写回清单；失败则整批回滚。"""
        if self.IsPolling():
            return False
        if category not in self.categories:
            return False
        picked = sorted({
            item_index
            for index in self.table.selectedIndexes()
            if (item_index := self.ItemIndexAt(index.row())) is not None
        })
        if not picked:
            return False

        before = [(item, item["entry"].category) for item in self.rows]
        moving = [self.rows[i] for i in picked]
        moving_ids = {item["entry"].cluster_id for item in moving}
        rest = [item for i, item in enumerate(self.rows) if i not in set(picked)]
        for item in moving:
            item["entry"].category = category
        at = self._CategoryEndIndex(category, rest)
        self.rows = rest[:at] + moving + rest[at:]
        self.watch_entries = [item["entry"] for item in self.rows]
        self.RenderTable()
        self.SelectItems(moving_ids)
        if not self.SaveWatchlist():
            self.rows = [item for item, _category in before]
            for item, old_category in before:
                item["entry"].category = old_category
            self.watch_entries = [item["entry"] for item in self.rows]
            self.RenderTable()
            self.SelectItems(moving_ids)
            return False
        self.progress_label.setText(
            f"已把 {len(moving)} 件商品移到「{category}」末尾，已写回 watchlist.txt"
            + self.last_note
        )
        # 目标分类可能在屏幕外：把第一件被移动的商品滚到视野里，省得用户以为没动
        moved_rows = [
            row
            for item_index, item in enumerate(self.rows)
            if item["entry"].cluster_id in moving_ids
            for row in (self.TableRowOfItem(item_index),)
            if row is not None
        ]
        if moved_rows:
            self.table.scrollToItem(
                self.table.item(min(moved_rows), 0),
                QAbstractItemView.PositionAtCenter,
            )
        return True

    def UpdateUpdatedLabel(self):
        """刷新顶部那行「上次更新时间」。

        扫的是各行缓存记录里的 price_updated_at，取最新那个——它跟那行的价格是一起
        写的，所以"中途停止""只抓新商品"这些都自然算得对，不用另外记一次本轮时间。
        跟表格描述的是同一屏数据，所以删掉唯一抓过的那行之后也该回到「尚未抓取过」：
        屏幕上确实一件数据都没有了。
        """
        newest = None
        for item in self.rows:
            stamp = _parse_stamp((item["record"] or {}).get("price_updated_at"))
            if stamp is not None and (newest is None or stamp > newest):
                newest = stamp
        self.updated_label.setText(
            f"{LAST_UPDATE_PREFIX}{_format_stamp(newest)}" if newest else NO_UPDATE_TEXT
        )

    def UpdateAckLabel(self):
        """刷新顶部那句累积确认状态，四种情况见 ACK_* 那几个常量。

        「未确认 N 项变化」里的 N 是**件数**（一件商品算一项，跟总结窗口头一句话
        同一个口径，见 summary_headline）：光数条数的话，一件商品新增三条成交
        会报成三件，对着明细看就总是对不上。

        "确认过没有"看的是缓存里那个全局时刻（见 store.ACK_AT_SETTING），不是
        各行的 ack_at——按「添加」新加进来的商品会自己记一份首次观察的基线
        （见 OnResultReady），那不是用户确认过的意思。

        攒着的变化为 0 时不说「未确认 0 项变化」：没变化就没什么未确认的，
        只报"上次确认是多久以前"。
        """
        summary = self.BuildAckSummary()
        count = summary["count"] if summary else 0
        if count:
            self.ack_label.setText(ACK_COUNT_TEXT.format(count=count))
            return
        at = self.AckAt()
        if at is None:
            self.ack_label.setText(ACK_NONE_TEXT)
            return
        elapsed = max(0.0, (datetime.now() - at).total_seconds())
        self.ack_label.setText(f"{ACK_DONE_PREFIX} · {format_duration(elapsed)}前")

    def AckAt(self):
        """缓存里记着的「上次确认时刻」（datetime）；没确认过、认不出、缓存已关都是 None。

        末一种不是防御性代码：抓取线程的最后一句回包可能在窗口关掉、缓存连接也关了
        之后才送到（conftest 收尾那一段说的就是这件事）。那时还去读设置会当场抛
        「缓存已关闭」，而槽里抛异常在 PyQt 下是直接 abort 进程——连测试报告都留不下。
        """
        if self.store.conn is None:
            return None
        return _parse_stamp(self.store.get_setting(store.ACK_AT_SETTING))

    def ThumbPixmap(self, data):
        """缩略图字节 -> 贴表格用的 QPixmap（解不出来返回 None）。

        盘里那份和刚下回来那份走同一条路：CDN 已按 1:1 裁剪，这里兜底缩放
        保证不超出单元格。
        """
        pixmap = QPixmap()
        pixmap.loadFromData(data)
        if pixmap.isNull():
            return None
        return pixmap.scaled(
            IMAGE_SIZE, IMAGE_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation
        )

    def SetThumbnail(self, row, image_url):
        """给某行配缩略图：内存里有就贴，其次磁盘，都没有才后台下载。

        拖拽排序、增删、刷新清单都会整表重画，走到这里；没有这几层缓存的话，
        每重画一次就要把所有缩略图重下一遍——图标闪一下，还白发一堆请求。

        磁盘那层是为了**重启**（见 thumbs.py）：网络抖的时候，下过的图照样
        立刻能看见。同一张图只让一个行号去请求，其余行在 pending_images 里排着，
        回来时一起贴上。
        """
        if not image_url:
            return
        self.row_images[row] = image_url
        pixmap = self.icons.get(image_url)
        if pixmap is None:
            # 缓存地址带裁剪后缀：改了 IMAGE_SIZE 就是另一个地址，旧盘上那份自动作废
            pixmap = self.ThumbPixmap(thumbs.load(image_url + IMAGE_SUFFIX))
        if pixmap is not None:
            self.icons[image_url] = pixmap  # 存下来，重画表格时直接贴
            self.PutThumbnail(row, pixmap)
            return
        waiting = self.pending_images.setdefault(image_url, set())
        first = not waiting
        waiting.add(row)
        if first:  # 已经在排队 / 在飞的别再排一次（重画表格会把每张图再要一遍）
            self.image_fetcher.fetch(image_url, image_url + IMAGE_SUFFIX)

    def PutThumbnail(self, row, pixmap):
        item = self.table.item(row, COL_IMG)
        if item is not None:
            item.setIcon(QIcon(pixmap))

    def OnCellDoubleClick(self, row, col):
        """双击缩略图看大图，双击「预期价格」改预期价。

        双击别的格子不管：那儿的双击另有用途（改列宽等）。
        """
        if col == COL_IMG:
            self.PreviewRow(row)
        elif col == COL_EXPECT:
            self.EditExpectedPrice(row)

    def ExpectedPriceDialog(self, row):
        """构造「设置预期价格」对话框（只造不弹）。

        跟 exec_ 拆开是为了让测试和截图工具能直接拿到它：模态弹窗得有人点，
        而这两个地方都不该被卡住。row 是表格行号，表头行返回 None。
        """
        item_index = self.ItemIndexAt(row)
        if item_index is None:
            return None
        entry = self.rows[item_index]["entry"]
        dialog = QInputDialog(self)
        dialog.setWindowTitle(EXPECTED_DIALOG_TITLE)
        dialog.setInputMode(QInputDialog.TextInput)
        dialog.setLabelText(f"{entry.name or entry.cluster_id} 的预期价格\n"
                            f"{EXPECTED_DIALOG_LABEL}")
        dialog.setTextValue(expected_number(entry.expected_price))
        # 按钮文字跟着项目里其他对话框走，别冒出一对英文
        dialog.setOkButtonText("确定")
        dialog.setCancelButtonText("取消")
        return dialog

    def EditExpectedPrice(self, row):
        """双击「预期价格」格：弹输入框改这一行的预期价，确定后立刻写回清单。"""
        if self.ItemIndexAt(row) is None:
            return
        dialog = self.ExpectedPriceDialog(row)
        if dialog is None or dialog.exec_() != QDialog.Accepted:
            return

        # 输入框里要的是数字，但手快连着符号一起粘进来也认（price_number 会脱掉它）
        text = expected_number(dialog.textValue())
        if text:
            value = parser.price_number(text)
            # 认不出或不是正数就拦下来：存进去也永远不会到价，不如当场说清楚
            if value is None or value <= 0:
                QMessageBox.warning(self, EXPECTED_BAD_TITLE, EXPECTED_BAD_INPUT)
                return
        self.SetExpectedPrice(row, text)

    def SetExpectedPrice(self, row, text):
        """把预期价写进行模型并落盘；写文件失败就回滚。

        不回滚的话会出现"表格里绿着、清单里其实没写"这种对不上的状态，
        下次刷新清单一开，用户设的价就凭空没了。row 是表格行号。
        """
        item_index = self.ItemIndexAt(row)
        if item_index is None:
            return False
        entry = self.rows[item_index]["entry"]
        before = entry.expected_price
        entry.expected_price = text
        self.SetPriceCells(row, self.rows[item_index])  # 只这一行要重画

        if not self.SaveWatchlist():
            entry.expected_price = before
            self.SetPriceCells(row, self.rows[item_index])
            return False

        what = f"预期价 {expected_display(text)}" if text else "预期价（已清除）"
        self.progress_label.setText(
            f"已设置「{entry.name or entry.cluster_id}」的{what}，已写回 watchlist.txt"
            + self.last_note
        )
        self.RefreshFilteredView()
        return True

    def ToggleFavorite(self, row):
        """单击收藏格：切换这一行的收藏标记，写缓存、写清单；写文件失败就回滚。

        抓取中也允许点（SetBusy 不动）：收藏只是 entry 上的一个 bool，
        PollerThread 手里的任务排的是"第几件商品"，跟它没有关系；
        写清单又是原子的（见 links.save_watchlist），不会写出一行半截的清单。

        回滚的路子跟 SetExpectedPrice 一样，两边都退回去：缓存先写了一笔，
        文件没写成的话也一并撤掉，免得留一份"缓存说收藏、清单说没有"的分叉
        ——清单才是收藏的家，下次 sync 本来也会把缓存掰回来，但那之前显示的是
        哪一份就得靠人去猜了。row 是表格行号。
        """
        item_index = self.ItemIndexAt(row)
        if item_index is None:
            return False
        entry = self.rows[item_index]["entry"]
        before = entry.favorite
        entry.favorite = not before
        self.SetFavoriteCell(row, self.rows[item_index])

        self.store.set_favorite(entry.cluster_id, entry.favorite)
        if not self.SaveWatchlist():
            entry.favorite = before
            self.store.set_favorite(entry.cluster_id, before)
            self.SetFavoriteCell(row, self.rows[item_index])
            return False

        what = "已加入收藏" if entry.favorite else "已取消收藏"
        self.progress_label.setText(
            f"「{entry.name or entry.cluster_id}」{what}，已写回 watchlist.txt"
            + self.last_note
        )
        self.RefreshFilteredView()
        return True

    def PreviewRow(self, row):
        """打开某行的商品大图。这一行还没有缩略图时只在状态栏说一声。"""
        item_index = self.ItemIndexAt(row)
        if item_index is None:
            return None
        url = self.row_images.get(row)
        if not url:
            self.progress_label.setText(NO_THUMBNAIL_TEXT + self.last_note)
            return None
        name = self.rows[item_index]["entry"].name
        return self.OpenPreview(url, name or f"第 {item_index + 1} 件")

    def PreviewPixmap(self, data):
        """大图字节 -> QPixmap（盘里那份和刚下回来那份都按同一标准判好坏）。"""
        pixmap = QPixmap()
        pixmap.loadFromData(data)
        return None if pixmap.isNull() else pixmap

    def OpenPreview(self, image_url, title=""):
        """开一个预览窗口显示大图：内存、磁盘有现成的就贴，没有才后台去下。

        大图不并进 icons 那个缓存：那里存的是缩略图，混进 720 的大图之后，
        同一个地址下次渲染缩略图时就会拿到大图（96 的格子塞 720 的图）。
        磁盘那层也在 thumbs.py，key 带上 PREVIEW_SUFFIX 就跟缩略图分开了。
        """
        dialog = ImagePreviewDialog(title, self)
        dialog.show()

        pixmap = self.preview_images.get(image_url)
        if pixmap is None:
            # 坏文件（解不出图）当没有，走网络重下，那份字节也会被覆盖掉
            pixmap = self.PreviewPixmap(thumbs.load(image_url + PREVIEW_SUFFIX))
        if pixmap is not None:
            self.preview_images[image_url] = pixmap
            dialog.SetImage(pixmap)
            return dialog

        self.preview_seq += 1
        request = self.preview_seq
        self.previews[request] = (dialog, image_url)
        # 关窗就把请求号摘掉：回包时人已经走了，别往一个已销毁的窗口上贴图
        dialog.finished.connect(lambda _code, req=request: self.previews.pop(req, None))
        self.preview_fetcher.fetch(request, image_url + PREVIEW_SUFFIX)
        return dialog

    def OnPreviewFetched(self, request, pixmap):
        """大图到手：还在等的窗口才贴，已经关掉的就当没下过。"""
        pending = self.previews.pop(request, None)
        if pending is None:
            return
        dialog, image_url = pending
        self.preview_images[image_url] = pixmap
        dialog.SetImage(pixmap)

    def OnPreviewFailed(self, request):
        pending = self.previews.pop(request, None)
        if pending is not None:
            pending[0].SetFailed()  # 窗口还开着才提示，关掉了就当没这回事

    def MakeCell(self, text, tooltip=None, align=None, color=None):
        """建单元格。tooltip 默认为该格的完整文本——列宽不够被截断时也能看全。

        文本为空或只是占位符（—/…）时不挂，免得弹出来一句没信息量的提示。
        color 给「原价」这类次要信息用；颜色随主题走，换主题时由调用方重画。
        """
        item = QTableWidgetItem(text)
        if tooltip is None and text not in ("", NO_DATA_TEXT, PENDING_TEXT):
            tooltip = text
        if tooltip:
            item.setToolTip(tooltip)
        if align is not None:
            item.setTextAlignment(align)
        if color is not None:
            item.setForeground(QBrush(color))
        return item

    def FavoriteCell(self, favorite):
        """「收藏」格：一颗实心（收藏）/ 空心（没收藏）的星，单击切换。

        星是当文本画的，不是图标：一个字符跟着字体走，深浅两套主题也不必各备
        一张图。颜色分两档（见 theme.favorite_color）——实心那颗是黄星，空心
        那颗用弱化色，免得一屏的空心星比商品名还抢眼。

        提示跟着状态走：这一格能点，得让人知道点下去是加还是删。
        """
        return self.MakeCell(
            FAVORITE_ON_TEXT if favorite else FAVORITE_OFF_TEXT,
            tooltip=FAVORITE_ON_TIP if favorite else FAVORITE_OFF_TIP,
            align=Qt.AlignCenter,
            color=theme.favorite_color(self.dark, bool(favorite)),
        )

    def SetFavoriteCell(self, row, item):
        """只重画这一行的收藏格（点了星、或写文件失败回滚时用）。"""
        self.table.setItem(
            row, COL_FAVORITE, self.FavoriteCell(item["entry"].favorite)
        )

    def PriceText(self, price, sold_out) -> str:
        """「现价」格的文本。

        售罄时接口给的 firstPrice 其实是原价（测过：同款在售时它等于划线价），
        直接摆进现价列会让人以为还能按这个价买到，所以前面盖一句「已售罄」。
        """
        if price and sold_out:
            return f"{SOLD_OUT_TEXT} {price}"
        return str(price) if price else NO_DATA_TEXT

    def PriceTooltip(self, sold_out):
        """售罄行的现价格要解释一句：那个数不是市集现价。"""
        return "该商品已售罄，这里的价格是原价而非市集现价" if sold_out else ""

    def StockTooltip(self, stock):
        """剩余件数那句完整的话：格子窄到画不下这一截时，还能从提示里看到。

        格子里那截是「 · 3件」（间隔号是排版用的，见 stock_text），提示里把它脱掉
        再补成一句话：「当前价格还3件」。
        """
        return f"当前价格还{stock.lstrip(' ·')}" if stock else ""

    def ReferenceCell(self, reference_price):
        """「原价」格：弱化色显示，跟现价拉开层次。"""
        return self.MakeCell(
            str(reference_price) if reference_price else NO_DATA_TEXT,
            color=theme.muted_color(self.dark),
        )

    def AvgCell(self, avg, price, sold_out):
        """「30日均价」格：现价比它低时绿色加粗，其余照常显示。

        低于均价意味着这会儿买比最近一个月都划算，这是这一格唯一值得扫一眼的
        信息；没到那个份上它只是个参照值，跟原价一样"有就行、别抢眼"，所以不给
        弱化色、也不加粗，就是平常的字色。

        加粗跟「预期价格」到价、近期成交高亮同一个路子：单靠颜色，色觉障碍的人
        看不出差别，截图里也容易糊成一片。
        """
        if not avg:
            return self.MakeCell(NO_DATA_TEXT)
        cheaper = below_average(price, avg, sold_out)
        cell = self.MakeCell(
            str(avg),
            # 不变绿时给 None，让 MakeCell 照旧把整格文本当提示
            tooltip=f"现价 {price} 低于30日均价 {avg}" if cheaper else None,
            color=theme.below_average_color(self.dark) if cheaper else None,
        )
        if cheaper:
            font = cell.font()
            font.setBold(True)
            cell.setFont(font)
        return cell

    def LowestCell(self, lowest, price, sold_out):
        """「史低价」格：历次抓到的最低价，现价正落在这个档位上时绿色加粗。

        跟「30日均价」一个路子：它是拿现价跟一条参照值比出来的"这会儿买划不划算"，
        命中说明从记到过的最低价看，现在就是最便宜的一档。没命中的时候它只是个参照
        值（"有就行、别抢眼"），平常字色显示，跟均价那格一致。

        没记过史低价的行（新添加、一直失败、以及这一版之前就抓到的）显示占位符——
        宁可空着，也不要拿现价凑一个"史低价"出来，那个数没有历史可言。
        """
        if not lowest:
            return self.MakeCell(NO_DATA_TEXT)
        at_low = at_lowest(price, lowest, sold_out)
        cell = self.MakeCell(
            str(lowest),
            # 没命中时给 None，让 MakeCell 照旧把整格文本当提示
            tooltip=f"现价 {price} 就是史低价，从没记到过比这更低的价格"
            if at_low
            else None,
            color=theme.lowest_color(self.dark) if at_low else None,
        )
        if at_low:
            font = cell.font()
            font.setBold(True)
            cell.setFont(font)
        return cell

    def ClearedCell(self):
        """待抓取中的占位格：一个「--」，不挂提示（提示里只有「--」等于没说）。"""
        return self.MakeCell(CLEARED_TEXT, tooltip="")

    def PriceCell(self, price, sold_out, note="", delta=None, stock=""):
        """「现价」格：现价（售罄时带前缀）+ 涨跌 + 剩余件数，后两截各自上色。

        对齐固定成 PRICE_ALIGN：涨跌和剩余件数两截的落点都是按"现价从文本区
        左边起"算的（见 segment_rect），居中或右对齐就会几截叠在一起。

        delta 是 (文本, 涨跌数值)，stock 是 stock_text() 拼好的件数文本（自带
        「 · 」间隔号，所以中间不再插分隔）。两者都排在末尾，顺序定了就别改——
        拆几截是靠从右往左按长度切的（见 split_price_text）。

        note 是「这价格是什么时候抓的」那类补充说明，有它就不再退回"提示即全文"。
        """
        text = self.PriceText(price, sold_out)
        if delta:
            text += DELTA_GAP + delta[0]
        if stock:
            text += stock
        cell = self.MakeCell(
            text,
            tooltip=_tips(
                self.PriceTooltip(sold_out), self.StockTooltip(stock), note
            ) or None,
            align=PRICE_ALIGN,
        )
        if delta:
            cell.setData(DELTA_ROLE, delta[0])
            cell.setData(DELTA_COLOR_ROLE, theme.price_delta_color(delta[1], self.dark))
        if stock:
            cell.setData(STOCK_ROLE, stock)
            cell.setData(STOCK_COLOR_ROLE, theme.muted_color(self.dark))
        return cell

    def ExpectedCell(self, expected_price, price, sold_out):
        """「预期价格」格：到价了才变色，没到价就弱化显示。

        没设 → 占位符 + 弱化色；设了没到价 → 「¥数字」+ 弱化色（它是用户设的
        参照值，跟「原价」一样属于"有就行、别抢眼"）；到价 → 同样加「¥」再加粗 +
        到价色，扫一眼就看得见。这里不用判"值是不是个价格"：能进到 expected_price
        的值要么是输入框校验过的，要么是 links 解析时认过数字的（认不出的那段会被
        当成名字的一部分，见 _split_fields）。

        展示统一走 expected_display：清单里存的是数字，符号只在格子里补，手写的
        「¥50」也不会叠出两个符号来。

        加粗跟近期成交那个高亮同一个路子：单靠颜色，色觉障碍的人看不出差别，
        截图里也容易糊成一片。
        """
        text = expected_display(expected_price)
        if not text:
            return self.MakeCell(
                NO_DATA_TEXT, tooltip=SET_EXPECTED_TIP,
                color=theme.muted_color(self.dark),
            )

        reached = expected_reached(expected_price, price, sold_out)  # 比的是存着的值，不是展示文本
        cell = self.MakeCell(
            text,
            tooltip=_tips(
                f"现价 {price} 已低于预期价 {text}" if reached else "",
                EDIT_EXPECTED_TIP,
            ),
            color=(theme.expected_reached_color(self.dark) if reached
                   else theme.muted_color(self.dark)),
        )
        if reached:
            font = cell.font()
            font.setBold(True)
            cell.setFont(font)
        return cell

    def SetPriceCells(self, row, item):
        """填「现价 / 史低价 / 原价 / 30日均价」四格，外加跟着它们走的「预期价格」格。

        取值优先级：这次抓到的 > 缓存里上次抓到的 > 占位符。抓失败时退回缓存，
        而不是把已经看到过的价格清掉——一次网络抖动不该让人白记一遍；代价是
        得在提示里说清这个数是什么时候抓的（_cached_note）。

        史低价只从缓存里取：它不是"这次抓到的"，而是历次抓下来攒在库里的一条记录
        （写入口见 OnResultReady），upsert 之后的那份 record 里就是最新值。

        预期价是用户设的不是抓来的，但它变不变色要看现价，所以跟着一起重画：
        不然抓完一轮，到价的行还挂着上一轮的旧颜色。

        首屏渲染（FillRow）和抓取回填（OnResultReady）都走这里，
        免得同一段渲染逻辑写两遍，哪天真改出不一致来。
        """
        record = item["record"] or {}
        lowest = record.get("lowest_price")
        if item.get("price_cleared"):  # 本次抓取还没轮到它，先留个空
            self.table.setItem(row, COL_PRICE, self.ClearedCell())
            self.table.setItem(row, COL_REF, self.ClearedCell())
            self.table.setItem(row, COL_AVG, self.ClearedCell())
            # 预期价不跟着清：它不是抓来的，没有"还没轮到"这回事，
            # 只是暂时没得比，按没到价的样子摆着。史低价同理：它是以前抓到过的事，
            # 这轮刷到它只是可能更低，清成「--」等于把已经知道的事盖掉了
            price, sold_out, stock = None, None, ""
        else:
            values = item["values"] or {}
            if values.get("ok"):
                price, sold_out = values.get("price"), values.get("sold_out")
                reference, avg = values.get("reference_price"), values.get("avg_price")
                stock = stock_text(values.get("stock_count"))
                note = ""
            else:
                price, sold_out = record.get("price_text"), record.get("sold_out")
                reference, avg = record.get("reference_price"), record.get("avg_text")
                stock = stock_text(record.get("stock_count"))
                note = _cached_note(record.get("price_updated_at"))

            if not reference:
                # 接口没给参考价的，原价列照抄现价：不然同一行「现价」顶着个数字、
                # 「原价」空着，看着像这格没抓到。两种情形都落在这儿——
                # 售罄时接口整组不返回 price/priceSymbol，现价格里那个数就是原价
                # （见 PriceText）；在售但没打折时 priceTag 里压根没有 price 字段
                # （实测：只有 firstPrice/firstPriceType），那时划线价也就等于现价。
                reference = price

            self.table.setItem(
                row, COL_PRICE,
                self.PriceCell(price, sold_out, note, item.get("delta"), stock),
            )
            self.table.setItem(row, COL_REF, self.ReferenceCell(reference))
            self.table.setItem(row, COL_AVG, self.AvgCell(avg, price, sold_out))

        self.table.setItem(row, COL_LOW, self.LowestCell(lowest, price, sold_out))
        self.table.setItem(
            row, COL_EXPECT,
            self.ExpectedCell(item["entry"].expected_price, price, sold_out),
        )

    def ClearPrices(self, rows=None):
        """抓取开始前把各行的价格清成「--」：从空开始涨，才看得出刷到哪一行了。

        清的是现价/原价/均价三格——它们由同一次请求一起回来，只清一个反而怪。
        「预期价格」不在此列：那是用户设的，跟这次抓没抓到没关系（见 SetPriceCells）。
        标记记在行模型上（price_cleared），这样抓取中途换主题重画表格时，
        已经抓到的行照常显示新价，没轮到的还是「--」。

        rows 给一组行号时只清那几行（「仅抓取新添加商品」只抓其中一部分，
        其余行的价格不该跟着空一整轮），不传就是所有行都清一遍。
        """
        for item_index in range(len(self.rows)) if rows is None else rows:
            item = self.rows[item_index]
            item["price_cleared"] = True
            row = self.TableRowOfItem(item_index)
            if row is not None:
                self.SetPriceCells(row, item)

    def RestorePendingPrices(self):
        """收尾：这一轮没轮到的行把价格还回来。

        那些价格只是被"清空待抓"，数据还在缓存里（或者这次抓了个失败）；
        跑完还留着一片「--」，看起来就像价格被弄丢了。
        """
        for item_index, item in enumerate(self.rows):
            if item.get("price_cleared"):
                item["price_cleared"] = False
                row = self.TableRowOfItem(item_index)
                if row is not None:
                    self.SetPriceCells(row, item)

    def FillRow(self, row, item):
        """填充一行：优先显示本次抓到的值，其次缓存，最后留待抓取。"""
        record = item["record"] or {}
        cluster_id = item["entry"].cluster_id

        self.table.setRowHeight(row, IMAGE_SIZE + 8)

        self.ApplyNameCell(row, item)

        self.SetFavoriteCell(row, item)
        self.SetPriceCells(row, item)
        self.SetDealCells(row, item)

        self.table.setItem(
            row, COL_IMG, self.MakeCell("", tooltip="双击查看大图", align=Qt.AlignCenter)
        )
        self.SetThumbnail(row, record.get("image_url"))

        url = links.build_detail_url(cluster_id, self.config["detail_url_template"])
        self.row_urls[row] = url
        link_item = self.MakeCell(
            "打开",
            tooltip=url,
            align=Qt.AlignCenter,
            color=theme.link_color(self.dark),
        )
        link_item.setData(Qt.UserRole, url)
        self.table.setItem(row, COL_LINK, link_item)
        trend_item = self.MakeCell(
            "查看",
            tooltip="打开历史价格与成交走势（本机最低价 / 官方均价 / 成交量）",
            align=Qt.AlignCenter,
            color=theme.link_color(self.dark),
        )
        self.table.setItem(row, COL_TREND, trend_item)

    def ApplyNameCell(self, row, item):
        """重画商品名那一格：名字、自营徽标、第二行店名、悬停提示，四处一起改。

        首屏渲染（FillRow）和抓取回填（OnResultReady）都走这里：徽标和店名是同一份
        数据的两种画法，分头写早晚会留下"名字换了、徽标没换"这种半截状态。
        """
        values = item["values"] or {}
        record = item["record"] or {}
        cluster_id = item["entry"].cluster_id

        name_text = (
            values.get("name")
            or record.get("name")
            or item["entry"].name
            or (FAILED_TEXT if values and not values.get("ok") else PENDING_TEXT)
        )
        # 抓失败时，提示里报的是失败原因（比重复一遍名称有用），名称仍留在格子里
        tip_head = (
            (values.get("error") or "未知错误")
            if values and not values.get("ok")
            else name_text
        )
        shop, self_sold, checked = self.ShopOf(values, record)

        # 第二行写什么：有店名就是店名；自营只有徽标；查过却认不出（商品已删）
        # 写个占位，免得那一行空着让人以为漏抓了
        shop_line = shop or (
            UNKNOWN_SHOP_LINE if checked and self_sold is not True else None
        )

        cell = self.table.item(row, COL_NAME)
        if cell is None:
            cell = self.MakeCell("")
            self.table.setItem(row, COL_NAME, cell)
        cell.setText(name_text)
        cell.setData(NAME_SELF_ROLE, self_sold is True)
        cell.setData(NAME_SHOP_ROLE, shop_line)
        # 店名的颜色按主题选，跟「原价」那格同一个弱化色；换主题时 RenderTable
        # 会重走这里，所以只有这一处定义
        cell.setData(NAME_SHOP_COLOR_ROLE, theme.muted_color(self.dark))
        cell.setToolTip(name_tooltip(tip_head, cluster_id, shop, self_sold, checked))

    @staticmethod
    def ShopOf(values, record):
        """这一行该显示的 (店名, 是否自营, 查没查过)。

        本次抓到的优先（values["shop"]），其次缓存里的三列。缓存中 shop_self 为
        None 有两种意思：还没查过（shop_item_id 也空），和查过了但认不出（商品已被
        删除）——后者要在悬停提示里说明，所以"查没查过"单独返回一项。

        自营商品没有店名：那件商品是会员购自己卖的，名字前面有徽标就够了。
        """
        shop = (values or {}).get("shop")
        if isinstance(shop, dict):
            name = shop.get("name")
            self_sold = shop.get("self")
            return (
                name if isinstance(name, str) and name else None,
                self_sold if isinstance(self_sold, bool) else None,
                True,
            )
        record = record or {}
        self_sold = record.get("shop_self")
        if self_sold is not None and not isinstance(self_sold, bool):
            self_sold = bool(self_sold)  # 缓存里存的是 0 / 1
        name = record.get("shop_name")
        return (
            name if isinstance(name, str) and name else None,
            self_sold,
            bool(record.get("shop_item_id")),
        )

    def SetDealCells(self, row, item):
        """填「成交①/②/③」三格，够新鲜的那几条加粗 + 高亮色。

        取值跟 SetPriceCells 一个口径：本次抓到的优先，抓失败就退回缓存里上一轮
        那组，年龄按它的抓取时刻重算（见 _reaged_deals）。刚打开程序时三格都不空
        着——缓存里有上一轮抓到的成交，没道理等到再抓一轮才显示；抓失败时也留着
        上次那几条，那是真抓到过的成交，不会因为这次没抓到就变成不存在。

        首屏渲染（FillRow）和抓取回填（OnResultReady）都走这里，
        免得同一段渲染逻辑写两遍，哪天真改出不一致来。
        """
        values = item["values"] or {}
        if values.get("ok"):
            deals = values.get("deals") or []
        else:
            cached, anchor = store.cached_deals_of(item["record"] or {})
            deals = _reaged_deals(cached, _elapsed_since(anchor))
        for i in range(3):
            if i < len(deals):
                deal = deals[i]
                item = self.MakeCell(_deal_text(deal))
                if self.IsFreshDeal(deal):
                    font = item.font()
                    font.setBold(True)  # 只改粗细，字号字族照旧
                    item.setFont(font)
                    item.setForeground(self.deal_highlight_brush)
            else:
                item = self.MakeCell(NO_DATA_TEXT)  # 成交不足 3 条，多的格子留占位符
            self.table.setItem(row, COL_DEAL_BASE + i, item)

    def IsFreshDeal(self, deal) -> bool:
        """这条成交是否「够新鲜」——够新鲜才加粗上色。

        阈值为 0 表示关闭高亮；时间认不出来（age_seconds 为 None）的一律不算，
        宁可少高亮一处，也不要拿猜出来的新旧去误导人。
        """
        if self.deal_highlight_seconds <= 0 or not isinstance(deal, dict):
            return False
        age = deal.get("age_seconds")
        if isinstance(age, bool) or not isinstance(age, int):
            return False
        return age <= self.deal_highlight_seconds

    def IsPolling(self) -> bool:
        return self.poller is not None and self.poller.isRunning()

    def SetBusy(self, busy: bool):
        """抓取中：清单管理类按钮置灰、暂停/停止放开；空闲时反过来。"""
        for btn in (self.btn_add, self.btn_delete, self.btn_refresh_list,
                    self.btn_fetch, self.btn_fetch_new):
            btn.setEnabled(not busy)
        # 快捷键跟着「开始抓取」按钮一起开关：F5 的语义就是点那个按钮，
        # 按钮灰着的时候它也该照样没反应
        self.shortcut_fetch.setEnabled(not busy)
        self.btn_pause.setEnabled(busy)
        self.btn_stop.setEnabled(busy)
        self.btn_pause.setText(PAUSE_TEXT)  # 每次进出都复位成「暂停抓取」
        # 抓取中也不许确认：这一轮正一件件往缓存里写，此刻把基线刷成"当前值"，
        # 等于把还没跑完的那一半也算作已读（见 OnAcknowledge 开头那道同样的闸）。
        # 窗口没开着就没什么可灰的——那个按钮只长在总结窗口上
        if self.summary_dialog is not None:
            self.summary_dialog.btn_ack.setEnabled(not busy)
        # 抓取中也不许拖拽排序：轮询任务记的是"第几行"，
        # 中途插队会让已经发出的结果填到别的商品上
        self.table.setDragDropMode(
            QAbstractItemView.NoDragDrop if busy else QAbstractItemView.InternalMove
        )
        # 分类跳转按钮可以继续用（只是滚动），但抓取中不许新建分类
        if self.btn_new_category is not None:
            self.btn_new_category.setEnabled(not busy)

    # ---------------- 清单写入 ----------------

    def SaveWatchlist(self):
        """按规范格式回写清单（名称取自抓取结果或缓存）。

        只有文件本来就有分类表头、或用户开了分类，才带分类写；老的无分类清单
        在开关关闭时仍旧写成平铺格式，不会因为点一次收藏就多出一堆表头。
        """
        sectioned = self.file_has_sections or self.config["categories_enabled"]
        items = []
        for item in self.rows:
            values = item["values"] or {}
            record = item["record"] or {}
            name = (values.get("name") or record.get("name") or item["entry"].name or "")
            # 预期价和收藏跟着行走：清单是它们的家（见 links 模块的说明），
            # 这两段都只在用户设过时才写出去（见 links.save_watchlist）
            row = (
                item["entry"].cluster_id,
                name,
                item["entry"].expected_price,
                item["entry"].favorite,
            )
            if sectioned:
                row += (item["entry"].category,)
            items.append(row)
        notes = []
        try:
            links.save_watchlist(
                self.watchlist_path,
                items,
                notes,
                self.categories if sectioned else None,
            )
        except OSError as err:
            QMessageBox.warning(self, "写入失败", f"写入 watchlist 出错：\n{err}")
            return False
        if sectioned:
            self.file_has_sections = True
        self.last_note = self.Note(notes)
        return True

    def OnAdd(self):
        """添加商品：弹窗输入 ID/链接（一行一个），追加到 watchlist.txt 末尾并立即显示为新行。"""
        if self.IsPolling():
            return
        dialog = AddDialog(self.dark, self)
        if dialog.exec_() != QDialog.Accepted:
            return

        entries, seen, invalid = [], set(), 0
        current = links.UNCLASSIFIED
        pasted_sections = []
        for line in dialog.text().splitlines():
            if not line.strip() or line.strip().startswith("#"):
                continue  # 空行 / 注释行
            section = links.parse_section(line)
            if section is not None:
                if not section:
                    invalid += 1
                    continue
                current = section
                pasted_sections.append(section)
                continue
            cluster_id, name, expected_price, favorite = links.parse_line(line)
            if cluster_id is None:
                invalid += 1
                continue
            if cluster_id in seen:  # 同一批里重复的只留第一条
                continue
            seen.add(cluster_id)
            # 粘进来的行里带了后两段（预期价、收藏）就一并收下，跟清单里是同一套格式
            entries.append(
                links.LinkEntry(
                    cluster_id, name, expected_price, line.strip(), favorite, current
                )
            )

        if not entries:
            QMessageBox.warning(
                self, "没有可添加的商品",
                "没识别到商品 ID 或链接。\n"
                "支持纯数字 ID，以及含 clusterId=… 的分享链接。",
            )
            return

        existing = {item["entry"].cluster_id for item in self.rows}
        new_entries = [e for e in entries if e.cluster_id not in existing]
        if not new_entries:
            self.progress_label.setText(
                f"没有新商品（输入的 {len(entries)} 条已全部在清单中）"
            )
            return

        self.watch_entries.extend(new_entries)
        for section in pasted_sections:
            self._AddCategoryName(section)
        self.store.sync(
            [(e.cluster_id, e.name, e.favorite) for e in self.watch_entries]
        )
        # 走 RebuildRows 而不是直接 append：粘进来的分类可能是新的一类，
        # 得按分类顺序重新分组，不能只接在表格末尾
        self.RebuildRows()
        self.SaveWatchlist()
        self.progress_label.setText(
            f"已添加 {len(new_entries)} 件商品到 watchlist，待抓取价格"
            + _skipped_note(len(entries) - len(new_entries), invalid)
            + self.last_note
        )

    def OnDeleteSelected(self):
        """删除选中行：同时移出 watchlist.txt 和缓存（缓存以清单为准）。"""
        if self.IsPolling():
            return
        rows = sorted({
            item_index
            for index in self.table.selectedIndexes()
            if (item_index := self.ItemIndexAt(index.row())) is not None
        })
        if not rows:
            QMessageBox.information(self, "提示", "请先在表格里选中要删除的商品。")
            return
        cluster_ids = [self.rows[r]["entry"].cluster_id for r in rows]
        answer = QMessageBox.question(
            self, "确认删除",
            f"将从 watchlist.txt 和本地缓存中删除这 {len(cluster_ids)} 件商品：\n"
            + "、".join(cluster_ids[:8])
            + ("…" if len(cluster_ids) > 8 else ""),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        keep = set(cluster_ids)
        self.rows = [item for item in self.rows if item["entry"].cluster_id not in keep]
        self.watch_entries = [e for e in self.watch_entries if e.cluster_id not in keep]
        for cluster_id in cluster_ids:
            self.store.delete_item(cluster_id)
        self.RenderTable()
        if self.SaveWatchlist():
            self.progress_label.setText(
                f"已删除 {len(cluster_ids)} 件商品" + self.last_note
            )

    def OnRefreshList(self):
        """重新读取 watchlist.txt：新增的补成新行，删掉的移除，已抓数据保留。

        读进来顺手按规范格式写回一遍——手工编辑（粘链接、剪切粘贴换顺序）之后就
        靠这一步把文件理顺，不然得等下一次添加/删除/拖动才被顺手整理到。

        但必须先重读、且只认得出全部行时才写：重写是按解析结果重排的，
        但凡有一行认不出，那一行就会被写没——宁可这次不整理，也不删人家手写的行。
        """
        if self.IsPolling():
            return
        if not self.LoadWatchlist(self.watchlist_path):
            return
        # SaveWatchlist 会覆盖 last_note，先把这次读入的降级提示留一份
        load_note = self.last_note
        status = f"清单已同步，共 {len(self.rows)} 件商品"
        if self.last_unparsed:
            self.progress_label.setText(
                status + "，清单未重写（先修好认不出的行）" + load_note
            )
            return
        if self.SaveWatchlist():
            self.progress_label.setText(
                status + "，已按规范格式重写" + load_note + self.last_note
            )

    def SelectItems(self, cluster_ids):
        """把选中态落到这几件商品此刻所在的行上。

        拖拽重排后必须重新落一次：Qt 的选中态只记得行号，重排后老行号上已经
        是别的商品了，不搬一下的话选中的仍是"那一行"，而不是"那件商品"。
        """
        self.table.clearSelection()
        if not cluster_ids:
            return
        last_col = self.table.columnCount() - 1
        for item_index, item in enumerate(self.rows):
            if item["entry"].cluster_id in cluster_ids:
                row = self.TableRowOfItem(item_index)
                if row is None:
                    continue
                # 逐行 setRangeSelected：它不像 selectRow 那样顶掉上一次的选择
                self.table.setRangeSelected(
                    QTableWidgetSelectionRange(row, 0, row, last_col), True
                )

    def SelectedClusterIds(self):
        """当前选中的商品（按 clusterId 记，重画表格后行号会变）。"""
        ids = set()
        for index in self.table.selectedIndexes():
            item_index = self.ItemIndexAt(index.row())
            if item_index is not None:
                ids.add(self.rows[item_index]["entry"].cluster_id)
        return ids

    def _DropTargetItemIndex(self, target, category):
        """把表格落点换成该分类内的商品插入下标；跨类/表头不合法时返回 None。"""
        if not isinstance(target, int) or isinstance(target, bool) or target < 0:
            return None
        if category not in self.categories:
            return None
        start, end = self.section_ranges.get(category, (0, len(self.rows)))
        if target >= len(self.table_items):
            return end
        item_index = self.table_items[target]
        if item_index is None:
            target_category = self.table_categories[target]
            if target_category == category:
                return start
            at = self.categories.index(category)
            if (
                at + 1 < len(self.categories)
                and target_category == self.categories[at + 1]
            ):
                return end
            return None
        target_category = self.table_categories[target]
        if target_category == category:
            return max(start, min(item_index, end))
        # 落在下一类的第一件商品上，等价于落在上一类的末尾
        at = self.categories.index(category)
        if (
            at + 1 < len(self.categories)
            and target_category == self.categories[at + 1]
            and item_index == end
        ):
            return end
        return None

    def OnRowsDropped(self, rows, target):
        """拖拽排序：只在本分类内重排，顺序即清单顺序，直接写回文件。

        换分类不走拖拽（表头/跨类落点容易误伤），统一用右键「移动到分类」。
        关掉分类开关时清单里的分类边界仍然存在，所以也一样按类限制。
        """
        if self.IsPolling():
            return  # 抓取中不许重排，理由见 SetBusy
        picked = sorted({
            item_index
            for row in rows
            if (item_index := self.ItemIndexAt(row)) is not None
        })
        if not picked:
            return
        categories = {self.rows[i]["entry"].category for i in picked}
        if len(categories) != 1:
            self.progress_label.setText("一次只能在同一分类内调整顺序；换分类请右键移动")
            return
        category = categories.pop()
        target_item = self._DropTargetItemIndex(target, category)
        if target_item is None:
            self.progress_label.setText(
                "拖动只能在本分类内调整顺序；换分类请右键 →「移动到分类」"
            )
            return

        before = [item["entry"].cluster_id for item in self.rows]
        # 先记下被挪的是哪几件商品：重排后行号全变了，只有 clusterId 还认得出人
        moved = {self.rows[i]["entry"].cluster_id for i in picked}
        self.rows = move_rows(self.rows, picked, target_item)
        if [item["entry"].cluster_id for item in self.rows] == before:
            return  # 原地放下（或又拖回了原位）：不重画也不写文件

        # 清单条目与行模型一一对应，直接从行模型里取，省得再对齐一次行号
        self.watch_entries = [item["entry"] for item in self.rows]
        self.RenderTable()
        self.SelectItems(moved)
        if self.SaveWatchlist():
            self.progress_label.setText(
                f"已调整顺序，共 {len(self.rows)} 件商品，已写回 watchlist.txt"
                + self.last_note
            )

    # ---------------- 抓取 ----------------

    def OnFetchPrices(self):
        """抓取已有商品的价格；新商品连名称、缩略图一起抓。"""
        if self.IsPolling():
            return  # 轮询中不允许重复启动
        tasks = [(i, item["entry"]) for i, item in enumerate(self.rows)]
        if not tasks:
            QMessageBox.information(self, "提示", "watchlist 中没有商品链接。")
            return
        self.StartFetch(tasks)

    @staticmethod
    def IsNewItem(item) -> bool:
        """这件商品还没被成功抓到过价格（新添加的，以及一直抓失败的）。

        判据取缓存里的 price_text：它跟 price_updated_at 是一起写的
        （见 store.upsert_item），所以"没有价格"就等于"从没抓到过价"，
        跟本次运行里加了什么无关，重启后依旧准确。
        """
        return not (item["record"] or {}).get("price_text")

    def OnFetchNew(self):
        """只抓还没有价格的商品，不动其他行。"""
        if self.IsPolling():
            return
        rows = [i for i, item in enumerate(self.rows) if self.IsNewItem(item)]
        if not rows:
            self.progress_label.setText("没有新添加的商品：每一件都已经抓到过价格")
            return
        self.StartFetch([(i, self.rows[i]["entry"]) for i in rows])

    # ---------------- 自动抓取 ----------------

    def UpdateAutoPollLabel(self):
        """刷新顶部那截自动抓取状态（关掉时只有「自动：关」）。"""
        if not self.config["auto_poll_enabled"]:
            self.auto_poll_label.setText(AUTO_POLL_OFF_TEXT)
            return
        minutes = self.config["auto_poll_interval_minutes"]
        scope = AUTO_SCOPE_LABELS.get(self.config["auto_poll_scope"], "全部")
        self.auto_poll_label.setText(f"自动：{minutes:g} 分钟 / {scope}")

    def ScheduleAutoPoll(self):
        """挂下一拍；没开自动抓取就什么都不做（定时器就此空着）。

        单次触发 + 每轮收尾重挂，所以间隔指的是「上一轮结束到下一轮开始」，
        某轮抓得慢只会让下一轮顺延，不会叠上来。

        到期时刻另记下来（见 AutoPollDue），定时器只负责隔 auto_poll_wake_seconds
        醒来看一眼到没到：这样系统休眠再唤醒时，睡过去的那段也算进间隔里，
        到点的这一拍立刻补上，而不是从头再等一个完整间隔。
        """
        if not self.config["auto_poll_enabled"]:
            self.auto_poll_due = None
            self.auto_poll_due_wall = None
            self.auto_poll_timer.stop()
            return
        seconds = self.config["auto_poll_interval_minutes"] * 60
        self.auto_poll_due = time.monotonic() + seconds
        self.auto_poll_due_wall = time.time() + seconds
        self.ArmAutoPollTimer()

    def AutoPollDue(self) -> bool:
        """到点没有：两个钟里任一走过间隔都算。

        - monotonic 是主口径：不受改系统时间影响，间隔按真实流逝算。
        - 墙钟兜底：系统休眠时 monotonic 未必走表（各机器/各版本不一样），
          而墙钟一定把睡过去的那段算在内。只往「更早」的方向放宽，所以
          把系统时间往回调不会把这一拍拖后，往前调最多多抓一轮。
        """
        if self.auto_poll_due is None or self.auto_poll_due_wall is None:
            return False
        return (
            time.monotonic() >= self.auto_poll_due
            or time.time() >= self.auto_poll_due_wall
        )

    def AutoPollWakeMs(self) -> int:
        """一次等待的上限（毫秒）：配置里的 auto_poll_wake_seconds。

        它同时是「电脑休眠唤醒后最晚多久补抓」的上限——定时器在休眠时不走表，
        只能靠醒来后的那一次核对发现已经到点。config 把它限在 1 秒～1 小时，
        所以毫秒数不会大过 Qt 定时器的 int 范围；这里再兜一个下限，Qt 里
        0 毫秒的意思是「尽快触发」，会空转。
        """
        return max(1, int(self.config["auto_poll_wake_seconds"] * 1000))

    def ArmAutoPollTimer(self):
        """按距到期还剩多久挂一次定时器，单次等待不超过 AutoPollWakeMs()。

        两个钟取早的那个：已经到点（休眠回来、或者被别的事耽搁过）就挂 1 毫秒
        ——Qt 里 0 毫秒是「尽快触发」，会空转，所以下限取 1。
        """
        if self.auto_poll_due is None or self.auto_poll_due_wall is None:
            return
        remaining = min(
            self.auto_poll_due - time.monotonic(),
            self.auto_poll_due_wall - time.time(),
        )
        milliseconds = int(remaining * 1000) + 1 if remaining > 0 else 1
        self.auto_poll_timer.start(min(max(1, milliseconds), self.AutoPollWakeMs()))

    def OnAutoPoll(self):
        """自动抓取的那一拍：还没到点就接着等，到点了才动手。"""
        if self.auto_poll_due is None:
            return  # 定时器已经摘掉了（设置里关掉、关窗口），没什么可做的
        if not self.AutoPollDue():
            # 定时器只是按 auto_poll_wake_seconds 醒来看一眼，真正的到期时刻在 due 上
            self.ArmAutoPollTimer()
            return
        if self.IsPolling():
            # 手动在抓，这一拍跳过。不在这儿重挂——正在跑的那轮收尾时会挂，
            # 两边都挂的话定时器上会挂出两拍来
            return
        self.auto_poll_due = None
        self.auto_poll_due_wall = None
        scope_rows = self.AutoPollScopeRows()
        tasks = self.AutoPollTasks(scope_rows)
        if not tasks:
            # 范围里本来就没商品，和商品都在降档间隔内被跳过，是两回事
            self.progress_label.setText(
                AUTO_POLL_DOWNGRADED_TEXT if scope_rows else AUTO_POLL_EMPTY_TEXT
            )
            self.ScheduleAutoPoll()
            return
        self.StartFetch(tasks, source="auto")

    def AutoPollScopeRows(self):
        """按 auto_poll_scope 从清单里筛出候选商品下标（还没做降档过滤）。

        售罄的判据取自缓存里上一轮的结果，刚加进来还没抓过的商品不算售罄，
        所以「仅售罄」的范围要等抓过至少一轮才铺得开。
        """
        scope = self.config["auto_poll_scope"]
        rows = []
        for i, item in enumerate(self.rows):
            if scope == "favorite" and not item["entry"].favorite:
                continue
            if scope == "sold_out" and not (item["record"] or {}).get("sold_out"):
                continue
            rows.append(i)
        return rows

    @staticmethod
    def LastFetchAt(record):
        """缓存记录里最近一次成功抓取的时刻（datetime）；认不出返回 None。

        updated_at 每次成功抓取都会刷新（哪怕这轮没给价格），所以拿它当主口径；
        price_updated_at 是同一份数据里的价格时刻，老缓存万一少了 updated_at
        还能拿它兜底。deals_updated_at 不参与：新插入的行即使没有成交也会被
        store 写上这个时刻，拿它比会把「从没成交过」误当成刚抓过。
        """
        record = record or {}
        stamps = [
            _parse_stamp(record.get(key))
            for key in ("updated_at", "price_updated_at")
        ]
        stamps = [stamp for stamp in stamps if stamp is not None]
        return max(stamps) if stamps else None

    def HasRecentDeal(self, item) -> bool:
        """缓存里有没有「近期成交」（判据见 auto_poll_downgrade_no_deal_days）。

        缓存只存成交原文（「9小时前」）和快照抓取时刻，所以按「原文年龄 + 快照
        放到现在过了多久」现算。三种认不出的情况按「有近期成交」算，宁可不降档
        也不要漏掉补货/新成交：一条成交都没有才是确定的「近期没成交」。
        """
        record = item["record"] or {}
        deals, anchor = store.cached_deals_of(record)
        if not deals:
            return False
        elapsed = _elapsed_since(anchor)
        if elapsed is None:
            return True
        limit = self.config["auto_poll_downgrade_no_deal_days"] * 86400
        for deal in deals:
            age = parser.parse_relative_time(deal.get("time"))
            if age is None:
                return True
            if age + elapsed <= limit:
                return True
        return False

    def IsDowngradedItem(self, item) -> bool:
        """这件商品该不该降档：缓存里记着售罄，而且近期没有成交。"""
        record = item["record"] or {}
        if not record.get("sold_out"):
            return False
        return not self.HasRecentDeal(item)

    def DowngradeDue(self, item, now=None) -> bool:
        """降档商品这一拍该不该抓。

        距上次成功抓取还不到降档间隔就跳过；从没抓过、时刻认不出或时钟倒挂
        （抓取时间在未来）都按「该抓」处理——宁可多抓一次，也别把一件商品
        因为一条坏时间戳永远晾着。
        """
        last = self.LastFetchAt((item["record"] or {}))
        if last is None:
            return True
        now = now or datetime.now()
        elapsed = (now - last).total_seconds()
        if elapsed < 0:
            return True
        return elapsed >= self.config["auto_poll_downgrade_interval_minutes"] * 60

    def AutoPollTasks(self, scope_rows=None):
        """本次自动抓取真正要抓的商品 [(下标, LinkEntry)]。

        先按 auto_poll_scope 取候选，再把降档商品里还没到降档间隔的剔掉；
        其余（在售的、挂降档开关的、降档已到点的）照抓。降档只影响自动抓取，
        手动「开始抓取」永远抓全部。
        """
        if scope_rows is None:
            scope_rows = self.AutoPollScopeRows()
        rows = list(scope_rows)
        if self.config["auto_poll_downgrade_enabled"]:
            now = datetime.now()
            rows = [
                i for i in rows
                if not self.IsDowngradedItem(self.rows[i])
                or self.DowngradeDue(self.rows[i], now)
            ]
        return [(i, self.rows[i]["entry"]) for i in rows]

    def FetchProgressPrefix(self) -> str:
        """状态栏那行字的开头：手动是「查询中」，自动则点明是自动、抓的是哪个范围。

        补抓那一轮另说一句（见 StartRetryPass）：件数少、又是重来一遍，
        跟第一轮用同一个前缀会让人以为前面那轮没跑完。
        """
        if self.run_retry_pass:
            return RETRY_PROGRESS_PREFIX
        if self.fetch_source != "auto":
            return "查询中"
        scope = self.config["auto_poll_scope"]
        if scope == "all":
            return "自动抓取"
        return f"自动抓取（{AUTO_SCOPE_LABELS.get(scope, scope)}）"

    def CachedShopItemIds(self, tasks):
        """这批任务里，店铺已经问清楚、这轮不必再问的行（clusterId -> itemsId）。

        轮询线程拿它判断"这件的店铺还用不用再问"：对上了就跳过。两种算问清楚：
        - 问出了结果（有店名，或确认是自营/商家）：店铺挂在主商品上，基本不变；
        - 问过但认不出（商品已删）：留着，但隔 SHOP_RECHECK_DAYS 天再问一次
          （见 shop_recheck_due）——一次误报的"已删"不该把这一行永久钉死。

        没查过的行压根不出现在字典里，线程自然会去问。只算这次要抓的那几行，
        部分抓取时不必把所有商品的店铺都扫一遍。
        """
        now = datetime.now()
        ids = {}
        for row, entry in tasks:
            if not 0 <= row < len(self.rows):
                continue
            record = self.rows[row]["record"] or {}
            item_id = record.get("shop_item_id")
            if item_id is None or shop_recheck_due(record, now):
                continue
            ids[entry.cluster_id] = item_id
        return ids

    def _RetirePoller(self):
        """换新抓取线程之前，先把上一个送走。

        finished_all 是排队投递到主线程的：信号送到的时候，那个线程的 run() 刚
        返回，OS 线程还在做最后的收尾。这一刻把 self.poller 指向新线程，旧 QThread
        的最后一个引用就没了——PyQt 会当场销毁一个还在跑的线程，Qt 随即 qFatal
        （进程一声不响地退出）。补抓那条路必然走到这里（上一轮刚跑完就换线程），
        所以等它几毫秒。等不到就先留着引用，别去销毁还在跑的东西。
        """
        old = self.poller
        if old is None:
            return
        if old.wait(2000):
            return  # 已经收干净了，引用可以放手
        self._orphan_pollers.append(old)
        old.finished.connect(lambda o=old: self._orphan_pollers.remove(o))

    def _ClosePollers(self):
        """关窗前把抓取线程掐断：先断信号，再喊停。

        线程的 finished_all 是排队投递到主线程的，窗口关掉之后它才到：那会儿
        store 已经关了、窗口也正在销毁，槽里接着开一轮补抓，就留下一个还在跑的
        QThread；窗口一死，它的最后一个引用也没了，PyQt 当场销毁一个还在跑的
        线程，Qt 直接 qFatal（进程一声不响地退出，测试里表现为 worker 突然消失）。
        """
        for poller in [self.poller, *self._orphan_pollers]:
            if poller is None:
                continue
            try:
                poller.result_ready.disconnect(self.OnResultReady)
                poller.progress_changed.disconnect(self.OnProgress)
                poller.finished_all.disconnect(self.OnPollFinished)
                poller.stop()
            except (TypeError, RuntimeError):
                pass  # 已经断过 / 对象已经销毁，都不用再收拾

    def StartFetch(self, tasks, source="manual"):
        """两个抓取入口共用的起跑：复位本轮状态、清价、建轮询线程。

        tasks 为 [(行号, LinkEntry)]，可以只覆盖清单里的一部分（见 OnFetchNew）。
        source 记下这轮是谁发起的（manual / auto），只影响状态栏文案与要不要弹总结。
        """
        self.last_note = ""  # 开始新的一轮抓取，不带着之前的降级提示
        self.fetch_source = source
        self.names_learned = False
        self.poller_stopped = False
        self.run_changes = []  # 上一轮的变动和失败数不带到这一轮的总结里
        self.run_failed_rows = set()  # 这一批失败的行号，收尾时照它补抓
        self.run_retried = False      # 补抓还没跑
        self.run_retry_pass = False   # 正在跑的是第一轮
        self.run_deals = []
        self.run_targets = []
        self.run_failures = 0
        self.run_total = len(tasks)
        self.run_started_at = time.monotonic()  # 计时起点；暂停另记，见 RunElapsed
        self.run_paused_seconds = 0.0
        self.run_paused_at = None
        self.run_elapsed = 0.0
        # 只清这次要抓的那几行，好一眼看出刷到哪一行；部分抓取时其余行的
        # 价格不该跟着空一整轮
        self.ClearPrices([row for row, _ in tasks])
        self.SetBusy(True)
        self._RetirePoller()
        self.poller = PollerThread(
            tasks,
            self.config["poll_interval_seconds"],
            self.config["retry_interval_seconds"],
            self.config["request_timeout_seconds"],
            shop_item_ids=self.CachedShopItemIds(tasks),
        )
        self.poller.result_ready.connect(self.OnResultReady)
        self.poller.progress_changed.connect(self.OnProgress)
        self.poller.finished_all.connect(self.OnPollFinished)
        self.poller.start()

    def OnProgress(self, current, total):
        prefix = self.FetchProgressPrefix()
        # 开头带范围时后面不空格：「自动抓取（收藏）3/12」连着写更像一句话，
        # 空一格会让人以为括号里那截是独立的一句
        gap = "" if prefix.endswith("）") else " "
        self.progress_label.setText(f"{prefix}{gap}{current}/{total}")

    @staticmethod
    def DealsElapsed(anchor) -> float:
        """缓存里那组成交抓到之后过了多少秒（判「有没有新成交」要用，见 new_deals）。

        认不出这个时刻（老缓存没这列、文本坏了）就按 0 算：判定退化成"年龄区间
        一格没挪"，认得出同一条的照样认得出，只是更容易把老的算成新的。
        """
        elapsed = _elapsed_since(anchor)
        return 0.0 if elapsed is None else elapsed

    def OnResultReady(self, item_index, result):
        if not 0 <= item_index < len(self.rows):
            return
        item = self.rows[item_index]
        table_row = self.TableRowOfItem(item_index)
        # table_row 可能是 None：这件商品被筛选藏起来了。数据照样要写进缓存、
        # 算进总结和通知，只是没有可回填的表格行；筛掉后不再命中的行也走这里
        cluster_id = item["entry"].cluster_id
        item["price_cleared"] = False  # 这一条有结果了（成没成另说），不再算「待抓取」

        if result["ok"]:
            # 涨跌要拿"这次抓取之前"的那个价比，所以先算再写缓存——upsert 之后
            # item["record"] 就成了新值，再比只能比出 0 来
            previous = item["record"] or {}
            item["delta"] = price_delta(
                previous.get("price_text"),
                previous.get("sold_out"),
                result["price"],
                result["sold_out"],
            )
            name = result["name"] or item["entry"].name or cluster_id  # 总结里好认人
            change = price_change(previous, result)
            if change is not None:
                change["name"] = name
                change["cluster_id"] = cluster_id  # 总结里点名要靠它跳回表格
                self.run_changes.append(change)
            # 成交的基准取自缓存里上一轮那组（带着它的抓取时刻），重启也还在；
            # 同样要在 upsert 之前取，不然拿到的是刚写进去的这一轮
            seen_deals, seen_anchor = self.store.cached_deals(cluster_id)
            if seen_deals:
                fresh = new_deals(
                    result["deals"], seen_deals, self.DealsElapsed(seen_anchor)
                )
                if fresh:
                    self.run_deals.append(
                        {"name": name, "cluster_id": cluster_id, "deals": fresh}
                    )
            # 到价每轮都报：漏看一轮也不会错过（口径见 expected_reached）。
            # 判「设没设」用展示文本那个口径：光有符号的「¥」不算设了价
            if expected_display(item["entry"].expected_price) and expected_reached(
                item["entry"].expected_price, result["price"], result["sold_out"]
            ):
                self.run_targets.append(
                    {
                        "name": name,
                        "cluster_id": cluster_id,
                        "price": result["price"],
                        "expected_price": item["entry"].expected_price,
                    }
                )
            # 史低价要跟"这次抓取之前"那份比（跟涨跌同理），所以也在 upsert 之前算：
            # 不刷新时递 None 进去，存储层按 COALESCE 保留旧值。通知那边也要看
            # 「这一轮刷没刷新记录」，算一次两处用
            new_lowest = updated_lowest(
                previous.get("lowest_price"), result["price"], result["sold_out"]
            )
            # 命中了通知条件就记进队列，等这一轮收尾时合成一条发出去——一件商品
            # 命中几条也只占一行（见 NotifyTags），多件商品共用一条消息
            tags = self.NotifyTags(item["entry"], previous, result, change, new_lowest)
            if tags:
                self.notify_queue.append(
                    {
                        "name": name,
                        "price": result["price"],
                        "tags": " · ".join(tags),
                        "url": links.build_detail_url(
                            cluster_id, self.config["detail_url_template"]
                        ),
                    }
                )
            # 第一次抓到的新商品写入缓存；已缓存的也顺手刷新名称、缩略图和价格。
            # 返回的时刻就是这轮成交快照的抓取时刻，下面初始化基线时要拿它当锚点
            shop = result.get("shop")
            if shop is None and result.get("self_hint") and previous.get("shop_item_id"):
                # 早先查过、当时没认出店铺（商品已删）的行：现在 cluster 的标签说
                # 自营，把这条补进缓存，重启后不必等一轮抓取就能显示徽标。
                # 没查过的行不补——那会把 item_id 记成"查过了"，反而不再去问
                shop = {"item_id": previous["shop_item_id"], "name": None, "self": True}
            fetched_at = self.store.upsert_item(
                cluster_id,
                result["name"],
                result["image_url"],
                price_text=result["price"],
                reference_price=result["reference_price"],
                avg_text=result["avg_price"],
                sold_out=result["sold_out"],
                stock_count=result["stock_count"],
                lowest_price=new_lowest,
                deals=result["deals"],
                shop=shop,
            )
            # 历史走势：同一份响应里已经带回官方日线和完整近期成交，
            # 不需要再发请求。写失败只记一句，不影响价格、到价和通知。
            self.history.record_fetch(cluster_id, result, time.time())
            if self.history.notes:
                self.last_note += self.Note(self.history.notes)
            # 这件商品还没有确认基线（新加进来的，或者库里从没确认过）：把这次抓到的
            # 样子记成基线，往后累积才有"相对什么"可比。这一笔不算确认——全局那个
            # 确认时刻不动，顶部该停在「尚未确认」（见 store.init_ack_if_empty）。
            # 判据取 previous（抓取前那份）：它就是"这次抓之前有没有基线"
            if not (previous or {}).get("ack_at"):
                self.store.init_ack_if_empty(
                    cluster_id,
                    result["price"],
                    parser.price_number(result["price"]),
                    result["sold_out"],
                    # 史低价的口径跟 upsert_item 一致：这轮刷了新记录就用新的，
                    # 没刷（售罄、认不出数字、不比现存的低）就用上一个记录里的
                    new_lowest if new_lowest is not None else previous.get("lowest_price"),
                    result["deals"],
                    fetched_at,  # 成交快照的锚点，不是"现在"（见 app.ack_new_deals）
                )
            # 写完再回读一遍：既拿到刚写进去的价格，也把可能刚记下的基线一起带回来。
            # 累积判定看的是内存里这份 record（见 BuildAckSummary），不回读的话，
            # 这一轮就会以为"还没有基线"——首次观察那轮看不出区别，第二轮照样报空
            item["record"] = self.store.get_item(cluster_id)
            if result["name"] and result["name"] != item["entry"].name:
                self.names_learned = True
            # 补抓把这一件捞回来了：从失败名单里划掉，它也就不再算失败
            self.run_failed_rows.discard(item_index)
        else:
            # 这次没抓到，还显示缓存里的价格，涨跌自然也就无从谈起；
            # 但得记一笔，总结里"没有变动"才不至于连失败一起含糊过去
            item["delta"] = None
            # 失败数不在这儿累加：收尾时要按这份名单现算（补抓捞回来的不算，
            # 见 StartRetryPass），中途加加减减容易和名单对不上
            self.run_failed_rows.add(item_index)
        item["values"] = result  # 失败的也记下来，重建表格时不会退回"待抓取"

        if table_row is not None:
            self.SetPriceCells(table_row, item)
            self.SetDealCells(table_row, item)
        # 这一行的价格刚写进缓存，顶部那个时间得跟着往前走；累积那件也是同一回事
        # ——它比的就是"这行的现价相对确认那一刻"，每来一条结果它就该跟着变
        self.UpdateUpdatedLabel()
        self.UpdateAckLabel()

        # 名称/自营徽标/店名/提示一起重画：抓取回填和首屏走同一段（见 ApplyNameCell），
        # 失败时如果原本没有名字，那里也会标出失败而不是留个"…"
        if table_row is not None:
            self.ApplyNameCell(table_row, item)
        if result["ok"] and result["name"]:
            item["entry"].name = result["name"]
        if result["ok"] and result["image_url"] and table_row is not None:
            img_item = self.table.item(table_row, COL_IMG)
            if img_item is not None and img_item.icon().isNull():
                self.SetThumbnail(table_row, result["image_url"])
        # 筛选开着时，这一条结果可能让商品刚好进入/离开筛选结果（比如刚跌破预期价）
        if self.FiltersActive():
            shown = self.TableRowOfItem(item_index) is not None
            if self.ItemMatchesFilters(item) != shown:
                self.RefreshFilteredView()

    def OnImageFetched(self, image_url, pixmap):
        """缩略图到手：key 是图片地址，等着它的行一起贴上。

        等它的那几行记的是行号，而下载期间表格可能重排过（拖拽、增删、刷新清单），
        所以贴之前拿 row_images 核对一遍这张图现在还是不是这一行的——不核对就会
        把甲商品的图贴到乙商品上（还会被 icons 按错的地址记住，连带落盘）。
        """
        # CDN 已按 1:1 裁剪，这里兜底缩放保证不超出单元格（跟磁盘那条路同一个口径）
        pixmap = pixmap.scaled(
            IMAGE_SIZE, IMAGE_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        self.icons[image_url] = pixmap  # 存下来，重画表格时不必再下这一张
        for row in self.pending_images.pop(image_url, ()):
            if self.row_images.get(row) == image_url and row < self.table.rowCount():
                self.PutThumbnail(row, pixmap)

    def OnImageFailed(self, image_url):
        """下载失败：把等待表清掉（仍然不对用户吭声）。

        不清的话这张图会一直挂着「有人在等」，往后重画表格也不会再请求它——
        网络闪断一次就永远留白了。
        """
        self.pending_images.pop(image_url, None)

    def OnTogglePause(self):
        """暂停 / 继续本次抓取。"""
        if not self.IsPolling():
            return
        if self.poller.is_paused():
            self.poller.resume()
            # 攒下这一段暂停的时长：总结里的「用时」要把它刨掉（见 RunElapsed）
            if self.run_paused_at is not None:
                self.run_paused_seconds += time.monotonic() - self.run_paused_at
                self.run_paused_at = None
            self.progress_label.setText("继续抓取…")
        else:
            self.poller.pause()
            self.run_paused_at = time.monotonic()
            self.progress_label.setText("已暂停（当前这条请求返回后生效）")
        # 文案跟着状态走，用户一眼能看出现在点它是「暂停」还是「继续」
        self.btn_pause.setText(RESUME_TEXT if self.poller.is_paused() else PAUSE_TEXT)

    def OnStopFetch(self):
        """中止本次抓取：已经抓到的结果留在表格和缓存里，不写回清单。"""
        if not self.IsPolling():
            return
        self.poller_stopped = True
        self.poller.stop()
        self.btn_pause.setEnabled(False)  # 已停止，暂停没意义了
        self.btn_stop.setEnabled(False)
        self.progress_label.setText("正在停止…")

    def RunElapsed(self) -> float:
        """本轮从起跑到收尾实际花掉的秒数：墙钟时间刨掉暂停的那段。

        暂停是用户自己按的，算进「用时」会让人以为抓取本身就那么慢。暂停时长在
        OnTogglePause 里攒；要是收尾时还暂停着（正常不会，暂停中跑不完），那段也
        一并刨掉。起点在 StartFetch 里定，没起过一轮就用建窗那一刻（见 __init__）。
        """
        idle = self.run_paused_seconds
        if self.run_paused_at is not None:
            idle += time.monotonic() - self.run_paused_at
        return max(0.0, time.monotonic() - self.run_started_at - idle)

    def StartRetryPass(self) -> bool:
        """这一轮失败的那几件再抓一遍。返回 True 表示补抓已经起跑。

        单条请求自带的那次重试（见 PollerThread）是背靠背发出去的：网络抖一下、
        接口偶发 500，两次一起撞上就整轮挂着失败。跑完一轮再从头补一次，中间隔着
        几十秒（甚至几分钟），捞回来的概率大得多；失败数只按补抓之后的结果算，
        总结里那句「其中 N 件查询失败」才对得上。

        只补一轮：补完还失败就是真抓不到（商品下架、接口一直 500），再来一轮
        只是拖着不让收尾。中断的那一轮也不补——用户按的是「停止抓取」，
        补抓等于把他刚停的那轮又跑起来。
        """
        if self.poller_stopped or self.run_retried or not self.run_failed_rows:
            return False
        # 行号有序：补抓的进度跟第一轮一样从前往后走，好跟表格对上
        # （行号越界的丢掉，跟 OnResultReady 开头那道闸一个道理）
        tasks = [
            (row, self.rows[row]["entry"])
            for row in sorted(self.run_failed_rows)
            if 0 <= row < len(self.rows)
        ]
        if not tasks:  # 名单里的行一个都不在了，没什么可补的，照常收尾
            return False
        self.run_retried = True
        self.run_retry_pass = True
        self._RetirePoller()
        self.poller = PollerThread(
            tasks,
            self.config["poll_interval_seconds"],
            self.config["retry_interval_seconds"],
            self.config["request_timeout_seconds"],
            shop_item_ids=self.CachedShopItemIds(tasks),
        )
        self.poller.result_ready.connect(self.OnResultReady)
        self.poller.progress_changed.connect(self.OnProgress)
        self.poller.finished_all.connect(self.OnPollFinished)
        self.poller.start()
        # 补抓的行不清价：它们本来显示的就是缓存里那个数（失败的退回缓存），
        # 清成「--」反而像这轮抓丢了
        self.progress_label.setText(f"{RETRY_PROGRESS_PREFIX} {len(tasks)} 件…")
        return True

    def OnPollFinished(self):
        # 收尾之前先补抓：失败的那几件再抓一遍，能捞回来就别挂在总结里。补抓这一轮
        # 也走 OnResultReady/OnPollFinished，所以这儿直接返回——收尾、挂下一拍自动
        # 抓取、发通知、弹总结都留给补抓跑完的那一次做（busy 也一直开着，补抓期间
        # 暂停/停止照样管用）
        if self.StartRetryPass():
            return
        self.run_failures = len(self.run_failed_rows)  # 补抓之后剩下的才算失败
        self.SetBusy(False)
        self.RestorePendingPrices()  # 没轮到的行别一直空着（停止抓取的也一样）
        # 下一拍在这儿挂，三条收尾路径都要经过它：定时器是单次触发的，这一拍用完
        # 就空了，漏挂一次自动抓取就悄悄停了——尤其是用户中途「停止抓取」那次，
        # 他只是不想要这一轮，不是要把自动抓取关掉
        self.ScheduleAutoPoll()
        # 通知也在这儿发：它的内容来自这一轮真抓到的结果，跟「总结」不是一回事——
        # 中途「停止抓取」那一轮不弹总结，但已经观察到的补货、到价都是真的，
        # 该推的还是推
        self.FlushNotifications()
        # 顶部那句累积状态也该跟着这一轮往前挪了。搁在这儿（三条收尾路径都过）而不是
        # 弹总结那两处：中途「停止抓取」那一轮也算数——它抓到的变化照旧留在 ack_*
        # 之外，下一轮正常跑完时会一起报上来（见 dev_notes 边界情况 5），
        # 这儿那句「未确认 N 项」得先说得出这件事
        self.UpdateAckLabel()
        if self.poller_stopped:
            self.progress_label.setText("已停止抓取，已抓到的结果保留")
            return
        # 先定格用时：总结窗口换主题重渲染时要从这儿取，不能再算一遍
        self.run_elapsed = self.RunElapsed()
        if self.names_learned:
            # 抓到了新名称，顺手把清单刷新一次，方便用户直接在文件里管理
            if self.SaveWatchlist():
                self.progress_label.setText(
                    "完成，已把商品名写回 watchlist.txt" + self.last_note
                )
            self.MaybeShowSummary()
            return
        self.progress_label.setText("完成" + self.last_note)
        self.MaybeShowSummary()

    def MaybeShowSummary(self):
        """这一轮该不该弹总结：手动抓取照旧弹，自动抓取按配置（默认不弹）。

        自动抓取是没人看着的时候跑的，每半小时弹一个窗口只会把桌面糊满；
        想看结果随时看表格就行，所以默认只有手动抓取才弹。

        不弹窗口不等于这一轮没有总结：快照照样录下来，「查看上次总结」按钮
        跟着点亮，用户回头点它还能看到这一轮的内容（见 RecordSummary）。
        """
        if self.fetch_source == "auto" and not self.config["auto_poll_show_summary"]:
            self.RecordSummary()
            return
        self.ShowSummary()

    def RecordSummary(self):
        """把这一轮的结果录成「上次总结」快照，并点亮查看按钮。

        跟弹不弹窗口分开：自动抓取默认不弹窗口，但这一轮同样跑完了，
        「查看上次总结」该能看回来；「停止抓取」那轮不调用这里，半份数据不当总结。
        """
        # 录一份快照：用户关了窗口之后还能按「查看上次总结」看回来。
        # 引用整份列表而不是逐项拷贝：StartFetch() 重新赋值 run_changes 等
        # 字段时，这一份指向的旧列表依然在（见 __init__ 里那组字段的说明）
        self.last_summary = {
            "changes": self.run_changes,
            "deals": self.run_deals,
            "targets": self.run_targets,
            "total": self.run_total,
            "failures": self.run_failures,
            "elapsed": self.run_elapsed,
        }
        self.btn_last_summary.setEnabled(True)

    def ShowSummary(self):
        """弹总结窗口，说清这一轮的涨跌、新成交和到价（见 SummaryDialog）。

        只在正常跑完时弹：中途「停止抓取」那一轮只抓了一半，拿半份数据当
        "总结"很容易让人以为其余商品没变化——那种情况该看的是表格里的「--」。
        """
        self.RecordSummary()
        self._OpenSummaryDialog(self.last_summary)

    def OnShowLastSummary(self):
        """按下「查看上次总结」：拿最近一份快照再弹一次。"""
        if self.last_summary is None:
            return  # 按钮本来是灰的，这条是防御性的一行
        self._OpenSummaryDialog(self.last_summary)

    def _OpenSummaryDialog(self, snapshot):
        """按一份总结快照弹窗口；已经在看的先关掉。

        只造窗口，不录快照——录快照是 ShowSummary 的事。两件事拆开是为了让
        「查看上次总结」不顺手把自己又写成一份新快照：内容虽然一样，但那样
        「最近一份」就有了两个来源，往后谁覆盖谁就得靠人去推。

        累积那块（ack）却是每次现算，不跟着快照走：它说的是"此刻攒了多少"，
        不是"那轮报告长什么样"——快照里存一份的话，「查看上次总结」弹出来的就是
        一份过时的累积，而它下面还挂着个能按的「确认」按钮。
        """
        if self.summary_dialog is not None:
            self.summary_dialog.close()
            # 上一份还没关就换掉，顺手回收；留着引用会越堆越多
            self.summary_dialog.deleteLater()
        self.summary_dialog = SummaryDialog(
            snapshot["changes"],
            snapshot["deals"],
            snapshot["targets"],
            snapshot["total"],
            snapshot["failures"],
            snapshot["elapsed"],
            self.dark,
            ack=self.BuildAckSummary(),
            parent=self,
        )
        # 抓取中开的窗口（上一轮那份还开着）也照 SetBusy 的规矩灰上
        self.summary_dialog.btn_ack.setEnabled(not self.IsPolling())
        # 确认按钮的动作归主窗口：窗口只发信号，谁该变什么由这边统一做
        self.summary_dialog.acknowledged.connect(self.OnAcknowledge)
        # 点商品名也归主窗口：窗口不知道表格里那件商品在第几行
        self.summary_dialog.name_clicked.connect(self.OnSummaryItemClicked)
        self.summary_dialog.show()

    def RestoreMainWindow(self):
        """把主窗口从最小化里还原并提到前面。

        最小化时 raise_() / activateWindow() 都是空操作——窗口还贴在任务栏上，
        得先改窗口状态。用 windowState() 而不是 showNormal()：最大化之后再最小化
        的那种，showNormal() 会把最大化一并抹掉，还原出来是个小窗。

        自动抓取弹报告时主窗口常常还最小化着（见 OnSummaryItemClicked），
        用户点了报告里的商品名却看不见跳过去的行，就是少了这一步。
        """
        state = self.windowState()
        if state & Qt.WindowMinimized:
            self.setWindowState((state & ~Qt.WindowMinimized) | Qt.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()

    def OnSummaryItemClicked(self, cluster_id):
        """总结里点了商品名：保留报告，把表格滚到那一件并选中。

        报告不关：用户可能还要接着看别的条目，关掉就得重新点「查看上次总结」。
        主窗口最小化着的时候先还原它（见 RestoreMainWindow），否则选中了也看不见；
        报告是独立窗口，挡着了可以自己挪开。

        报告里的商品可能已经被删了（先开着报告、再去删清单里那一行），那种情况
        只留一句状态栏提示，不猜也不乱跳。
        """
        cluster_id = str(cluster_id)
        for item_index, item in enumerate(self.rows):
            if item["entry"].cluster_id != cluster_id:
                continue
            row = self.TableRowOfItem(item_index)
            cleared_filters = False
            if row is None and self.FiltersActive():
                # 被筛选藏起来了：先清掉筛选再定位，否则点了商品名什么也看不见
                self.ClearFilters()
                cleared_filters = True
                row = self.TableRowOfItem(item_index)
            if row is None:
                break
            self.RestoreMainWindow()
            # 整行选中，并把"当前格"落在商品名上（光标键、复制都从这儿起）
            self.SelectItems([cluster_id])
            self.table.selectionModel().setCurrentIndex(
                self.table.model().index(row, COL_NAME), QItemSelectionModel.NoUpdate
            )
            self.table.scrollToItem(
                self.table.item(row, COL_NAME), QAbstractItemView.PositionAtCenter
            )
            self.table.setFocus()
            name = item["entry"].name or cluster_id
            self.progress_label.setText(
                f"已定位到「{name}」（第 {item_index + 1} 件）"
                + ("，已清除筛选" if cleared_filters else "")
            )
            return True
        self.progress_label.setText(SUMMARY_ITEM_MISSING_TEXT)
        return False

    def BuildAckSummary(self):
        """自上次确认以来的全部变化；一件都没有时返回 None。

        跟本轮那份报告（run_changes 那组）是两份东西：那份只记这一轮，这份从上次
        确认起一直攒着。累积不需要任何合并逻辑——基线不动，下一轮自然是拿同一份
        基线比出来的，上一轮的内容就自动带上了（见 dev_notes 的方案概要）。

        逐行跑那三个判定（ack_change / ack_new_deals / ack_reached），拼出来的
        changes / deals / targets 跟本轮那三份同结构，总结窗口那边一套渲染两处用。
        """
        changes, deals, targets = [], [], []
        for item in self.rows:
            record = item["record"] or {}
            cluster_id = item["entry"].cluster_id
            name = record.get("name") or item["entry"].name or cluster_id
            change = ack_change(record)
            if change is not None:
                change["name"] = name
                change["cluster_id"] = cluster_id  # 总结里点名要靠它跳回表格
                changes.append(change)
            fresh = ack_new_deals(record)
            if fresh:
                deals.append({"name": name, "cluster_id": cluster_id, "deals": fresh})
            if ack_reached(item["entry"], record):
                targets.append(
                    {
                        "name": name,
                        "cluster_id": cluster_id,
                        "price": record.get("price_text"),
                        "expected_price": item["entry"].expected_price,
                    }
                )
        if not (changes or deals or targets):
            return None
        # 上次确认是什么时候：没确认过就留空（那块只报基线之后攒的，不假装有个起点）
        at = self.AckAt()
        return {
            "changes": changes,
            "deals": deals,
            "targets": targets,
            "since": _format_stamp(at) if at else None,
            "count": len(changes) + len(deals) + len(targets),
        }

    def OnAcknowledge(self):
        """把所有商品的确认基线刷成当前值，并记下确认时刻（见 SummaryDialog 那个按钮）。

        一次刷全部，不做逐件确认：按钮叫「确认」，语义就是"这一屏我都看过了"。

        没抓到的行也照样记一笔（基线是空的）：它们的 ack_at 跟着往前走，下一轮
        才抓到时不会因为"这行的基线还是三天前那个"而把中间的空档报成变化。
        """
        if self.IsPolling():
            return  # 抓取中不给确认，理由见 SetBusy
        at = _now_iso()
        entries = []
        for item in self.rows:
            record = item["record"] or {}
            entries.append(
                (
                    item["entry"].cluster_id,
                    record.get("price_text"),
                    parser.price_number(record.get("price_text")),
                    bool(record.get("sold_out")),
                    record.get("lowest_price"),
                    record.get("deals_json"),
                    # 成交快照的锚点是它抓回来的时刻，不是下面这个确认时刻
                    record.get("deals_updated_at"),
                )
            )
        self.store.acknowledge(entries, at)
        # 内存里的 record 还带着旧 ack，重读一遍；选中态按商品搬回去。
        # 顶部那句跟着 RebuildRows 一起刷新（见 RenderTable）
        selected = self.SelectedClusterIds()
        self.RebuildRows()
        self.SelectItems(selected)
        # 开着的总结窗口里那块累积也得跟着清掉——按钮就在那个窗口上，
        # 按完还挂着满满一块"未确认的变化"就成了自相矛盾的画面
        if self.summary_dialog is not None and self.summary_dialog.isVisible():
            self.summary_dialog.SetAck(self.BuildAckSummary())

    def OnCellClick(self, row, col):
        """单击：收藏格切换收藏，「链接」格开浏览器，其余格子（选中、拖拽）不理会。"""
        if self.ItemIndexAt(row) is None:
            return  # 分类表头行
        if col == COL_LINK:
            url = self.row_urls.get(row)
            if url:
                webbrowser.open(url)
        elif col == COL_TREND:
            self.table.selectRow(row)  # 走势窗口按选中行取商品，先选中再打开
            self.OnShowTrend()
        elif col == COL_FAVORITE:
            self.ToggleFavorite(row)

    # ---------------- 通知 ----------------

    def NotifyTags(self, entry, previous, result, change, new_lowest):
        """这一条抓取结果命中了哪几类通知，返回要写进消息的标签。

        五个开关（`notify_on_*`）互相独立，一件商品同一轮可能同时踩中几条，
        所以返回的是列表，最后拼成一行。

        两类情况一个标签都不给：

        - **推送总开关关着**：开关只在启动时读一次，这儿直接问一句，省得攒了
          一整轮再在收尾时被扔掉；
        - **首次观察**：缓存里没有上一轮的价格（`price_text` 为空——刚加进清单的商品，
          或者上一轮售罄到没报出价格）。这时候「到价」「创史低」全都凭空成立：
          拿一个刚认识的商品跟你昨天设的预期价比，比出来的不是变动；「恢复在售」
          「降价」本来也判不出来（`price_change` 没有基准就返回 None，
          而史低价那条记录是这一轮才写进去的）。
        """
        if not self.config["notify_enabled"] or not previous.get("price_text"):
            return []

        favorite = entry.favorite
        tags = []
        if change is not None:
            if change["kind"] == CHANGE_ON_SALE and self.config["notify_on_restock"]:
                tags.append(NOTIFY_TAG_RESTOCK)
            if (
                change["kind"] == CHANGE_DOWN
                and favorite
                and self.config["notify_on_favorite_drop"]
            ):
                tags.append(f"降价 {change['delta']}")

        # 到价是**状态**不是边沿：每轮都推「低于预期价」等于天天喊狼来了。
        # 判据取「上一次没到、这一次到了」，上一次的状态按缓存里那份价格现算——
        # 缓存里没存这个 bool，也不值得为它加一列。
        reached = expected_reached(
            entry.expected_price, result["price"], result["sold_out"]
        )
        if reached and not expected_reached(
            entry.expected_price, previous.get("price_text"), previous.get("sold_out")
        ):
            if favorite and self.config["notify_on_favorite_target"]:
                tags.append(NOTIFY_TAG_TARGET)
            elif not favorite and self.config["notify_on_any_target"]:
                tags.append(NOTIFY_TAG_TARGET)

        # 创史低判的是「这一轮刷新了记录」，不是「现价等于史低价」——后者每轮
        # 都成立（史低价本来就是历次抓到的现价里最低的那个），推起来没完
        if (
            new_lowest is not None
            and favorite
            and self.config["notify_on_favorite_lowest"]
        ):
            tags.append(NOTIFY_TAG_LOWEST)
        return tags

    def FlushNotifications(self):
        """把这一轮攒下的通知发出去。

        「要不要发、发什么」都在主线程判，只有那一次 HTTP POST 进子线程
        （见 notifier.Notifier）。三种情况直接不发：

        - 推送没开：顺手把队列清掉。配置只在启动时读一次，运行中不会中途打开，
          攒着的东西永远等不到发出去的那天，白占内存；
        - 队列空着：这一轮没什么可通知的；
        - 离上次推送还不够 notify_min_interval_seconds：限流只压「发得太密」，
          不算丢消息——队列不动，下一轮凑上再发。
        """
        if not self.config["notify_enabled"]:
            self.notify_queue.clear()
            return
        if not self.notify_queue:
            return
        now = time.monotonic()
        if now - self.last_notify_at < self.config["notify_min_interval_seconds"]:
            return
        content = self.BuildNotifyMarkdown(self.notify_queue)
        self.notify_queue.clear()
        self.last_notify_at = now
        self.notifier.send(self.config["notify_wecom_webhook"], content)

    def BuildNotifyMarkdown(self, items):
        """把待推送的商品拼成一条 markdown 消息。

        items 里每项是个 dict：name / price / tags 看着都给，url 可选。这几个键
        由触发判定那侧填。这一层的本分是「无论递进来什么都能拼出一条发得出去的
        消息」，所以缺键、空值都按占位文字走，绝不因为一个字段没填就把整条通知
        吞掉——通知发不出去比内容糙一点糟糕得多。
        """
        blocks = []
        for item in items:
            if not isinstance(item, dict):
                continue
            # 只带「冒号后面那截非空」的段，免得出现「名字 | ¥44 | 」这种空尾巴
            parts = [
                str(item.get("name") or "未命名商品"),
                self.NotifyPriceText(item.get("price")),
            ]
            if item.get("tags"):
                parts.append(str(item["tags"]))
            lines = ["> " + " | ".join(parts)]
            if item.get("url"):
                lines.append(f"> [打开详情]({item['url']})")
            blocks.append("\n".join(lines))
        if not blocks:
            return ""
        return self.JoinNotifyBlocks(blocks)

    @staticmethod
    def NotifyPriceText(price) -> str:
        """价格那一截的写法：数字标上 ¥ 且整数不带小数点，字符串原样用。

        触发那侧递过来的是接口里的原始数字（44.0），照拼出去就是「44.0」；字符串
        则可能是「已售罄」这类现成的文案，不动它。字段缺了写「价格未知」——
        比留个空格强，至少看得出是没取到数而不是价格为零。
        """
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            return str(price) if price else "价格未知"
        return f"¥{price:g}"

    @staticmethod
    def JoinNotifyBlocks(blocks):
        """把一条条商品拼接成消息体，超了企业微信的字节上限就截断。

        上限按**字节**算：中文一个字三字节，按字数截（text[:4000]）能截出
        一万多字节，照样被接口拒收。整块整块地留，宁可少发两件商品，
        也不要把最后一条截成半句话——半条链接点不开，还看不出是坏的。
        """
        head = "**B站市集提醒**"
        tail = "\n\n…还有更多商品"
        room = notifier.WECOM_MAX_BYTES - len(tail.encode("utf-8"))
        kept = []
        used = len(head.encode("utf-8"))
        for block in blocks:
            cost = len(block.encode("utf-8")) + 2  # 块与块之间空一行
            if used + cost > room:
                break
            kept.append(block)
            used += cost
        if not kept:  # 一件都放不下（正常不会），至少把标题发出去
            return head
        text = "\n\n".join([head, *kept])
        if len(kept) < len(blocks):
            text += tail
        return text

    def OnNotifySent(self, summary):
        """推送成功：状态栏那一行报一声，跟抓取进度共用（这一行本来就是滚动提示）。"""
        self.progress_label.setText(summary + self.last_note)

    def OnNotifyFailed(self, reason):
        """推送失败：降级到状态栏并打印留痕，不弹窗打断（跟子模块降级一个待遇）。

        重试在「通知」这一层没有意义——推送晚到一分钟就白推了，用户看到这行字
        自己决定是改配置还是不管。原因照原样写进去：状态栏太长了会自己收成省略号
        （见 StatusLabel），完整的那份在悬停和控制台里。
        """
        self.last_note = NOTIFY_FAIL_PREFIX + str(reason)
        print(f"[notify] {reason}")
        self.progress_label.setText(self.progress_label.text() + "；" + self.last_note)

    # ---------------- 测试 webhook（设置窗口里那颗按钮） ----------------

    def OnTestWebhook(self, url):
        """设置窗口里按下「测试 Webhook」：真往群里发一条测试消息。

        地址是窗口那边校验过的（含空串），这里只管道出去。发的是 notifier 里写好的
        那条测试文案——设置窗口改的是地址，不是消息格式，测试要是自拟一段内容，
        就变成了在测另一条消息。

        发送中途窗口被关掉也没关系：结果回来时 self.settings_dialog 已经是 None，
        下面那三个方法什么都不做（失败的还会在控制台留一份）。
        """
        self.test_notifier.send(url, notifier.TEST_MESSAGE)

    def OnWebhookTestSent(self, summary):
        self.FinishWebhookTest(summary, True)

    def OnWebhookTestFailed(self, reason):
        """测试失败：报回设置窗口，控制台也留一份（窗口可能已经关了）。

        跟正经推送失败一个考虑：不弹窗，原因原样写出来——多半是地址抄错或者机器人
        被停用，用户得看到原话才知道该改哪儿。
        """
        print(f"[notify] webhook 测试失败：{reason}")
        self.FinishWebhookTest(f"发不出去：{reason}", False)

    def FinishWebhookTest(self, text, ok):
        """一次测试收尾：结果写回开着的设置窗口（没开着就算了）。"""
        if self.settings_dialog is not None:
            self.settings_dialog.ShowWebhookTestResult(text, ok)

    # ---------------- 主题 ----------------

    def InitialDark(self) -> bool:
        """启动时的主题：优先用上次手动选择的，没有则跟随系统。"""
        saved = self.store.get_setting("theme")
        if saved == "dark":
            return True
        if saved == "light":
            return False
        return theme.system_uses_dark()

    def ApplyTheme(self, dark: bool):
        self.dark = dark
        app = QApplication.instance()
        theme.apply_theme(app, dark)
        # 悬停提示的延时是全局样式提示（样式表管不到），跟主题一起装。
        # 表格里格子密，默认 0.7 秒太容易顺着光标一路弹出来。
        theme.install_tooltip_delay(app)
        # 次要信息跟着主题弱化（跟「原价」那格同一个色），别跟按钮抢眼
        self.updated_label.setStyleSheet(f"color: {theme.muted_color(dark).name()};")
        self.auto_poll_label.setStyleSheet(f"color: {theme.muted_color(dark).name()};")
        self.ack_label.setStyleSheet(f"color: {theme.muted_color(dark).name()};")
        if self.filter_keyword_combo is not None:
            self.filter_keyword_combo.SetDark(dark)
        if self.filter_search is not None:
            theme.style_placeholder(self.filter_search, dark)
        if self.btn_toggle_filter is not None:
            self.UpdateFilterToggleLabel()  # 三角形图标要跟着主题换色

    def SwitchTheme(self, dark: bool):
        """换主题：记进设置表（下次启动沿用）、装样式、重画表格。"""
        self.store.set_setting("theme", "dark" if dark else "light")
        self.ApplyTheme(dark)
        # 单元格里的颜色（原价的弱化色、涨跌的红绿）都是按主题选的，换主题得
        # 重画一遍才换得掉；选中态按商品搬回去，免得切个主题就把选中的行丢了
        selected = self.SelectedClusterIds()
        self.RenderTable()
        self.SelectItems(selected)
        # 总结窗口还没关的话，涨跌那几格的颜色也得跟着换（它不在表格的重画范围内）
        if self.summary_dialog is not None and self.summary_dialog.isVisible():
            self.summary_dialog.SetDark(self.dark)
        if self.trend_dialog is not None and self.trend_dialog.isVisible():
            self.trend_dialog.set_dark(self.dark)

    # ---------------- 设置 ----------------

    def SettingsDialog(self):
        """构造设置窗口（只造不弹），当前值现从 self.config 取。

        跟 exec_ 拆开是为了让测试和截图工具能直接拿到它（同 ExpectedPriceDialog）：
        模态窗口得有人点，那两个地方都不该被卡住。
        """
        values = dict(self.config)
        values[settings.THEME_KEY] = self.dark  # 主题在缓存库里，不在 config 里
        # 窗口只摆不生效：改什么、勾什么都在窗口里待着，按下「确定」才由这里动手
        return settings.SettingsDialog(values, self.dark, self)

    def OnOpenSettings(self):
        """按下「设置」：弹出设置窗口，按确定后写回 config.toml 并立刻生效。

        生效靠两条腿：多数配置项是用到的时候现读 self.config，重读一遍就是新值；
        剩下几处是启动时算好存下来的（成交高亮的秒数与画刷、两处写在提示里的
        参数、自动抓取的定时器），由 ApplyConfig 重算。

        窗口在的时候什么都没动过，「取消」直接原地返回即可。
        """
        dialog = self.SettingsDialog()
        # 那颗「测试 Webhook」按钮的活儿归主窗口：窗口不碰网络，只管把地址交出来，
        # 结果再写回它上面。记下引用，结果回来时才知道往哪儿写
        dialog.test_webhook_requested.connect(self.OnTestWebhook)
        self.settings_dialog = dialog
        accepted = dialog.exec_() == QDialog.Accepted
        # 窗口这会儿已经关了：测试要是还在路上，结果就别再往它上面写了
        # （清掉在 exec_ 之后而不是 finally 里，是因为下面还有一大段保存逻辑）
        self.settings_dialog = None
        if not accepted:
            return  # 取消：文件没动、界面没动，等于没打开过

        values = dialog.Values()
        # self.config 和 self.dark 都还是弹窗前的值（窗口不预览）
        changes = settings.changed_values(values, self.config)
        try:
            written = config.save_config(changes)
        except OSError as error:
            # 一份都写不进去就一样都别生效，并说明白：只改内存会让表格和文件对不上
            QMessageBox.warning(self, SETTINGS_FAIL_TITLE,
                                SETTINGS_FAIL_TEXT.format(error=error))
            return

        if written:
            # 重新读一遍而不是把窗口里的值直接塞进去：写回文件是经过校验的，
            # 而校验可能把值调成"它认可的写法"（数字归一、字符串去空白），
            # 读回来才能保证内存里生效的和文件里存的是同一个东西
            before_warnings = self.config_warnings
            self.config, self.config_warnings = config.load_config()
            for warning in self.config_warnings:
                # 正常情况下跟启动时报过的一样，不会重复刷屏；文件被别的编辑器
                # 改出问题的话，这里能把新冒出来的那条留在控制台上
                if warning not in before_warnings:
                    print(f"[config] {warning}")
            self.ApplyConfig()
        # 主题记在缓存库的设置表里，跟 config.toml 不是一处，走 SwitchTheme 单独记
        theme_changed = values[settings.THEME_KEY] != self.dark
        if theme_changed:
            # 窗口不预览，这里是这次改动的第一次生效：换样式、重画表格，写回设置表
            self.SwitchTheme(values[settings.THEME_KEY])

        parts = []
        if written:
            parts.append(f"{len(written)} 项已写入 config.toml")
        if theme_changed:
            parts.append("主题已记下")
        note = "、".join(parts) if parts else SETTINGS_NO_CHANGE_TEXT
        self.progress_label.setText(f"设置已保存：{note}")

    def ApplyConfig(self):
        """把重读进来的配置摊到界面上——改完设置不用重启。

        只管启动时算好存下来的那几处：成交高亮的秒数与画刷、两处提示里的参数、
        自动抓取的定时器与状态字。其余项（间隔、超时、模板、notify_* 那一串）
        本来就是用到时现读 self.config，重读一遍就生效了。
        正在跑的那一轮仍用它启动时的参数：PollerThread 手里的任务在开跑时就定下了。
        """
        self.deal_highlight_seconds = self.config["deal_highlight_within_hours"] * 3600
        self.deal_highlight_brush = QBrush(
            theme.deal_highlight_color(self.config["deal_highlight_color"])
        )
        self.btn_fetch.setToolTip(self.FetchTip())
        self.table.horizontalHeaderItem(COL_LINK).setToolTip(self.LinkHeaderTip())
        # 关键词预设可能刚改过；下拉框要跟着重列（选中的那个没了就回到「全部」）
        self.UpdateFilterPresets()
        # 定时器上挂着的那一拍是按旧间隔排的，摘掉重挂；关掉了就空着
        self.auto_poll_timer.stop()
        self.UpdateAutoPollLabel()
        self.ScheduleAutoPoll()
        # 高亮的那几格要重画才看得出来（阈值、颜色都可能刚变过）
        selected = self.SelectedClusterIds()
        self.RenderTable()
        self.SelectItems(selected)

    # ---------------- 收尾 ----------------

    def ReportStartupNotes(self):
        """把启动阶段的问题（缓存重建、配置被忽略）挂到状态栏上，并打印留档。"""
        for warning in self.config_warnings:
            print(f"[config] {warning}")
        for warning in self.store_warnings:
            print(f"[cache] {warning}")
        for warning in self.history_warnings:
            print(f"[history] {warning}")
        if self.store_warnings:
            self.progress_label.setText(
                self.progress_label.text() + "；" + "；".join(self.store_warnings)
            )
        if self.history_warnings:
            self.progress_label.setText(
                self.progress_label.text() + "；" + "；".join(self.history_warnings)
            )

    def closeEvent(self, event):
        """退出前把自动抓取停掉、缓存连接关掉：SQLite 的写入要落盘，文件句柄也别留着。"""
        self.auto_poll_timer.stop()
        self.auto_poll_due = None
        self.auto_poll_due_wall = None
        self._ClosePollers()
        self.store.close()
        self.history.close()
        # 拉图的线程也停一停：它们收尾后还会往这个窗口发信号，而槽里抛异常在
        # PyQt 下是直接 abort 进程的（同 AckAt）；排着队的那几百张也就此丢掉
        self.image_fetcher.stop()
        self.preview_fetcher.stop()
        # 那份总结窗口的父窗口就是它，主窗口一关就跟着走。引用留着只会指着一个
        # 迟早被销毁的对象，而收尾之后才送到的那句回包（见 conftest 收尾那段）
        # 还会去摸它——槽里抛异常在 PyQt 下是直接 abort 进程的（同 AckAt）
        self.summary_dialog = None
        # 设置窗口同理：测试 webhook 的那趟请求还在路上时关窗退出，它回来还要
        # 往设置窗口里写一行字（见 FinishWebhookTest），得先把引用摘掉
        self.settings_dialog = None
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()

    # 程序启动时：读取清单、同步缓存、显示已有数据；抓取由「开始抓取」按钮触发
    default_path = links.default_watchlist_path()
    if os.path.exists(default_path):
        window.LoadWatchlist(default_path)
    else:
        window.progress_label.setText("未找到 data/watchlist.txt")

    # 启动阶段的降级提示也得让人看见：缓存坏了重建、清单被跳过几行之类
    window.ReportStartupNotes()

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
