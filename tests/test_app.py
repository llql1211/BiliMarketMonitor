"""界面与调度层测试：MainWindow 渲染/清单操作、PollerThread 轮询、缩略图线程。

所有用例都在 Qt offscreen 平台上跑；数据走 conftest 的临时目录，
网络请求与浏览器一律被替换，见 tests/conftest.py。
"""

import json
import threading
import time
from datetime import datetime, timedelta

import pytest
from PyQt5.QtCore import (
    QEvent,
    QMimeData,
    QModelIndex,
    QObject,
    QPoint,
    QRect,
    Qt,
    QUrl,
    pyqtSignal,
)
from PyQt5.QtGui import (
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFontMetrics,
    QKeySequence,
    QMouseEvent,
    QPixmap,
)
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QLabel,
    QMessageBox,
    QStyleOptionViewItem,
    QTableWidgetSelectionRange,
)

import app as app_module
import client
import config
import links
import net
import notifier
import parser
import settings
import store
import theme
import thumbs


# ---------------- 工具 ----------------


def _raw_response(
    name="测试商品", price="¥44", avg=205, deals=3, img="//i0.hdslb.com/bfs/x.jpg",
    deal_times=None, reference=None, sold_out=False, stock=None,
):
    """构造一份 cluster_info 原始响应（走真实 parser，避免手搓结果 dict）。

    deal_times 给成交时间（用于高亮相关用例）；不给就按 deals 条数全填「8天前」——
    8 天在默认 24 小时阈值之外，不会被误判成「近期成交」。
    reference 给划线原价；sold_out=True 时带上「已售罄」的购买按钮（真实形状：
    售罄响应里 priceTag 没有 price，firstPrice 装的是原价）。
    stock 给剩余件数，按实测的按钮文案拼成「最低价仅N件」。
    """
    price_tag = {"firstPrice": price}
    if reference is not None:
        price_tag["price"] = reference
        price_tag["priceSymbol"] = "¥"
    data = {
        "clusterBasicInfoFloorVO": {"clusterName": name},
        "clusterPriceFloorVO": {"priceTag": price_tag},
    }
    if sold_out:
        data["clusterPurchaseButton"] = {"buttonState": 2, "buttonText": "已售罄"}
    elif stock is not None:
        data["clusterPurchaseButton"] = {
            "buttonState": 1, "buttonText": f"最低价仅{stock}件",
        }
    if avg is not None:
        times = ["8天前"] * deals if deal_times is None else list(deal_times)
        data["clusterRecentBuyFloorVO"] = {
            "avgPrice": avg,
            "recentDeals": [{"dealPrice": "¥205", "dealTime": t} for t in times],
        }
    if img:
        data["clusterHeaderFloorVO"] = {"clusterImgList": [img]}
    return {"success": True, "data": data}


def raw_ok(**kwargs):
    """解析成功的原始响应——给假的 fetch_cluster 用（线程里还会再 parse 一次）。"""
    return _raw_response(**kwargs)


def result_ok(**kwargs):
    """解析成功的结果结构——给直接调 OnResultReady 的用例用。"""
    return parser.parse_cluster(_raw_response(**kwargs))


def result_fail(message="HTTP 500"):
    """解析失败的统一结果结构。"""
    return parser.parse_error(client.ApiError(message))


def item_payload(merchant_id=0, shop_name=None, code=0):
    """items/info 的响应（店铺那条）：口径见 dev_notes/261101_市集店铺信息调查.md。"""
    data = {
        "shopVO": {"shopId": 2233, "shopName": "会员购 ", "purchaseSaleMode": 4},
        "merchantId": merchant_id,
        "selfSold": True,  # 实测恒为 true，不能用来判自营
    }
    if shop_name is not None:
        data["shopInfoVO"] = {"shopName": shop_name}
    return {
        "success": code == 0,
        "data": data if code == 0 else None,
        "code": code,
        "message": "商品不存在或被删除" if code else "0",
    }


def _assert_subtitle(text, total, failures=0):
    """断言总结副标题里的件数（和失败数）。

    用时那一截是真跑出来的，钉死成「用时 2 秒」在慢机器上就会飘，所以这里只钉
    件数；用时的写法另有确定性用例（见 抓取总结 里的用时几条）。
    """
    assert text.startswith(f"本次共抓取 {total} 件商品，用时 ")
    if failures:
        assert text.endswith(f"，其中 {failures} 件查询失败（这几件看不出变化）")
    else:
        assert "查询失败" not in text


def _tasks(ids):
    """PollerThread 要的 [(行号, LinkEntry)]。"""
    return [(i, links.LinkEntry(cid, f"名{cid}", "")) for i, cid in enumerate(ids)]


def _fetch_by_id(mapping, log=None):
    """按 clusterId 返回结果的假 fetch_cluster；mapping 里放异常即表示该条失败。"""

    def _fetch(cluster_id, timeout=None):
        if log is not None:
            log.append(str(cluster_id))
        value = mapping.get(str(cluster_id), client.ApiError("测试未提供响应"))
        if isinstance(value, Exception):
            raise value
        return value

    return _fetch


class FakePoller(QObject):
    """只实现界面用到的那几个方法，用来在不起真线程的情况下测按钮逻辑。

    信号是真的（Qt 的信号必须真接得上），start() 是空的：线程不跑，
    结果由用例自己喂给 OnResultReady。构造参数照单全收，
    这样它也能顶替 PollerThread 交给 OnFetchPrices 去建。
    """

    result_ready = pyqtSignal(int, dict)
    progress_changed = pyqtSignal(int, int)
    finished_all = pyqtSignal()

    def __init__(self, *args, running=True, paused=False, **kwargs):
        super().__init__()
        self._running = running
        self._paused = paused
        self.stopped = False
        # 建线程时收到的 [(行号, LinkEntry)]：用例靠它断言这一轮到底抓了哪几件
        self.tasks = args[0] if args else None

    def start(self):
        pass

    def isRunning(self):
        return self._running

    def is_paused(self):
        return self._paused

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False

    def stop(self):
        self.stopped = True
        self._paused = False
        self._running = False

    def wait(self, timeout=0):
        return True


def _fake_add_dialog(monkeypatch, text, accepted=True):
    """把「添加」弹窗换成直接给文本的假弹窗。"""

    class _Dialog:
        def __init__(self, *args, **kwargs):
            pass

        def exec_(self):
            return QDialog.Accepted if accepted else QDialog.Rejected

        def text(self):
            return text

    monkeypatch.setattr(app_module, "AddDialog", _Dialog)


# ---------------- 初始界面 ----------------


def test_initial_layout(window):
    """表头、列数与按钮初始状态：抓取相关按钮在空闲时应当是灰的。"""
    w = window()
    assert w.windowTitle() == "市集商品价格监视器"
    assert w.table.columnCount() == len(app_module.HEADERS)
    headers = [
        w.table.horizontalHeaderItem(i).text() for i in range(w.table.columnCount())
    ]
    assert headers == app_module.HEADERS
    assert w.table.rowCount() == 0
    assert w.progress_label.text() == "就绪"
    assert w.btn_fetch.isEnabled()
    assert not w.btn_pause.isEnabled()
    assert not w.btn_stop.isEnabled()


def test_link_header_tooltip_explains_template(window):
    """「链接」列表头挂的是配置里的模板说明，别又挂回主窗口上。"""
    w = window()
    tip = w.table.horizontalHeaderItem(app_module.COL_LINK).toolTip()
    assert w.config["detail_url_template"] in tip


def test_idle_buttons_enabled(window):
    """空闲态下清单管理类按钮都应可点。"""
    w = window()
    for btn in (w.btn_add, w.btn_delete, w.btn_refresh_list, w.btn_fetch_new):
        assert btn.isEnabled()


# ---------------- 清单载入 -----------------


def test_load_watchlist_builds_rows_and_syncs_cache(window, data_files):
    """载入清单：建行、缓存跟随、状态栏给出计数。"""
    w = window("10000008780 | 甲\n# 注释行\n10000000002\n")
    assert w.LoadWatchlist(str(data_files / "watchlist.txt")) is True
    assert [item["entry"].cluster_id for item in w.rows] == ["10000008780", "10000000002"]
    assert w.table.rowCount() == 2
    assert sorted(row["cluster_id"] for row in w.store.get_all()) == [
        "10000000002",
        "10000008780",
    ]
    assert "共 2 件商品" in w.progress_label.text()


def test_load_watchlist_reports_read_error(window, data_files, msgboxes):
    """读不到文件要弹提示并返回 False；show_errors=False 时不打扰用户。"""
    w = window()
    missing = str(data_files / "missing.txt")
    assert w.LoadWatchlist(missing) is False
    assert msgboxes[-1]["kind"] == "warning"

    before = len(msgboxes)
    assert w.LoadWatchlist(missing, show_errors=False) is False
    assert len(msgboxes) == before


def test_pending_row_renders_placeholders(window):
    """还没抓取的行：名字是「…」，价格/成交是「—」，链接列可点。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    assert w.table.item(0, app_module.COL_NAME).text() == app_module.PENDING_TEXT
    for col in (
        app_module.COL_PRICE,
        app_module.COL_LOW,
        app_module.COL_REF,
        app_module.COL_AVG,
        app_module.COL_DEAL_BASE,
        app_module.COL_DEAL_BASE + 2,
    ):
        assert w.table.item(0, col).text() == app_module.NO_DATA_TEXT
    link = w.table.item(0, app_module.COL_LINK)
    assert link.text() == "打开"
    assert link.toolTip() == "https://example.test/detail?clusterId=10000008780"
    assert link.foreground().color().name() == theme.link_color(w.dark).name()
    assert w.row_urls[0] == link.toolTip()


def test_row_prefers_cached_name_and_requests_thumbnail(window, monkeypatch):
    """缓存里有名字和缩略图时直接显示，并按 CDN 裁剪后缀去取图。"""
    w = window("10000008780\n")
    w.store.upsert_item("10000008780", "缓存里的名字", "https://img.test/a.jpg")
    fetched = []
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: fetched.append((row, url)))

    w.LoadWatchlist(w.watchlist_path)
    assert w.table.item(0, app_module.COL_NAME).text() == "缓存里的名字"
    # key 是图片地址（不再是行号）：同一张图可能有好几行在等，回来时一起贴
    assert fetched == [("https://img.test/a.jpg", "https://img.test/a.jpg" + app_module.IMAGE_SUFFIX)]


def test_make_cell_tooltip_rules(window):
    """tooltip 默认是该格全文，但占位符和空文本不挂。"""
    w = window()
    assert w.MakeCell("¥44").toolTip() == "¥44"
    assert w.MakeCell(app_module.NO_DATA_TEXT).toolTip() == ""
    assert w.MakeCell(app_module.PENDING_TEXT).toolTip() == ""
    assert w.MakeCell("").toolTip() == ""
    assert w.MakeCell("x", tooltip="自定义").toolTip() == "自定义"
    assert w.MakeCell("x", align=Qt.AlignCenter).textAlignment() & Qt.AlignHCenter


# ---------------- 抓取结果回填 -----------------


def test_result_ready_updates_row_cache_and_name(window, monkeypatch):
    """抓到结果：表格刷新、缓存写入、学到的名字记进清单条目、顺带取缩略图。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    picked = []
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: picked.append((row, url)))
    w.names_learned = False

    w.OnResultReady(0, result_ok(name="抓到的新名字"))

    assert w.table.item(0, app_module.COL_NAME).text() == "抓到的新名字"
    assert w.table.item(0, app_module.COL_NAME).toolTip() == "抓到的新名字\n10000008780"
    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44"
    assert w.table.item(0, app_module.COL_AVG).text() == "¥205"
    assert w.table.item(0, app_module.COL_DEAL_BASE).text() == "¥205 · 8天前"
    assert w.rows[0]["entry"].name == "抓到的新名字"
    assert w.names_learned is True
    assert w.store.get_item("10000008780")["name"] == "抓到的新名字"
    assert picked == [
        ("https://i0.hdslb.com/bfs/x.jpg", "https://i0.hdslb.com/bfs/x.jpg" + app_module.IMAGE_SUFFIX)
    ]


def test_result_ready_leaves_missing_deals_blank(window):
    """成交不足 3 条时，多出来的格子留「—」。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(deals=1))
    assert w.table.item(0, app_module.COL_DEAL_BASE).text() == "¥205 · 8天前"
    assert w.table.item(0, app_module.COL_DEAL_BASE + 1).text() == app_module.NO_DATA_TEXT


def test_result_ready_failure_marks_name_cell(window):
    """查询失败：名字格标「（查询失败）」并把原因放进 tooltip。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_fail("HTTP 500"))

    cell = w.table.item(0, app_module.COL_NAME)
    assert cell.text() == app_module.FAILED_TEXT
    assert cell.toolTip() == "HTTP 500\n10000008780"
    assert w.table.item(0, app_module.COL_PRICE).text() == app_module.NO_DATA_TEXT
    assert w.rows[0]["values"]["ok"] is False


def test_failure_keeps_known_name(window):
    """失败时若本来就有名字，保留名字，只把原因放进 tooltip。"""
    w = window("10000008780 | 已知名字\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_fail("读取超时"))

    cell = w.table.item(0, app_module.COL_NAME)
    assert cell.text() == "已知名字"
    assert cell.toolTip() == "读取超时\n10000008780"


def test_result_for_unknown_row_is_ignored(window):
    """行号越界的结果直接丢掉（线程与表格重建可能有竞态）。"""
    w = window()
    w.OnResultReady(7, result_ok())  # 不抛异常即通过
    assert w.table.rowCount() == 0


def test_rebuild_rows_keeps_or_drops_values(window):
    """重建表格：keep_values 默认保留本次抓到的数据（连涨跌），False 时退回缓存那一份。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥99"))

    w.RebuildRows()
    assert w.table.item(0, app_module.COL_PRICE).text() == "¥99 ↑49"

    w.RebuildRows(keep_values=False)

    assert w.rows[0]["values"] is None  # 模型里确实丢掉本次那份了
    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == "¥99"  # 但缓存里存着刚抓到的价，所以数字还在
    assert "上次更新时间" in cell.toolTip()  # 只是标明这是缓存里的
    assert _delta(w) is None  # 没有"本次 vs 上次"可比，涨跌就没了


def test_progress_updates_label(window):
    """进度信号直接落到状态栏。"""
    w = window()
    w.OnProgress(3, 12)
    assert w.progress_label.text() == "查询中 3/12"


# ---------------- 原价 / 售罄 ----------------


def test_reference_price_gets_its_own_column(window):
    """现价和原价分列显示：售罄时两个数含义不同，混在一格早晚出事。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(reference="110"))

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44"
    assert w.table.item(0, app_module.COL_REF).text() == "¥110"


def test_sold_out_row_marks_its_price_and_fills_the_reference_column(window):
    """售罄行的现价格必须标出来（那格装的是原价，不是还能买到的价），原价列照抄一份。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="138", sold_out=True))

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == f"{app_module.SOLD_OUT_TEXT} ¥138"
    assert "原价" in cell.toolTip()  # 悬停要能看懂这个数为什么在现价列
    assert w.table.item(0, app_module.COL_REF).text() == "¥138"


def test_sold_out_row_keeps_a_reference_the_interface_actually_sent(window):
    """售罄行自带 price/priceSymbol 时不拿现价顶掉它——原价照接口给的来。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="138", reference="199", sold_out=True))

    assert w.table.item(0, app_module.COL_PRICE).text() == f"{app_module.SOLD_OUT_TEXT} ¥138"
    assert w.table.item(0, app_module.COL_REF).text() == "¥199"


def test_on_sale_row_without_a_reference_copies_the_current_price(window):
    """在售但接口没给划线价（没打折时 priceTag 里压根没有 price 字段）：
    原价列照抄现价，不留一格空白让人以为没抓到。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="138"))

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥138"
    assert w.table.item(0, app_module.COL_REF).text() == "¥138"


def test_sold_out_row_without_any_price_leaves_both_columns_empty(window):
    """售罄又没抓到价：两列都留占位符，别把「—」当原价抄过去。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price=None, sold_out=True))

    assert w.table.item(0, app_module.COL_PRICE).text() == app_module.NO_DATA_TEXT
    assert w.table.item(0, app_module.COL_REF).text() == app_module.NO_DATA_TEXT


def test_reference_column_follows_the_theme(window):
    """原价列用弱化色，且颜色跟主题走——不重画的话会停在旧主题的色上。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(reference="110"))

    before = w.table.item(0, app_module.COL_REF).foreground().color().name()
    w.SwitchTheme(not w.dark)
    after = w.table.item(0, app_module.COL_REF).foreground().color().name()

    assert after == theme.muted_color(w.dark).name()
    assert after != before


def test_theme_toggle_keeps_rows_and_selection(window):
    """切主题要重画表格，但行和选中态不能跟着丢。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    last_col = w.table.columnCount() - 1
    w.table.setRangeSelected(QTableWidgetSelectionRange(1, 0, 1, last_col), True)

    w.SwitchTheme(not w.dark)

    assert [item["entry"].cluster_id for item in w.rows] == [
        "10000008780", "10000000002",
    ]
    assert w.SelectedClusterIds() == {"10000000002"}


# ---------------- 预期价格 ----------------


@pytest.mark.parametrize(
    "expected, price, sold_out, reached",
    [
        ("50", "¥44", False, True),      # 现价低于预期 → 到价
        ("50", "¥50", False, False),     # 持平不算到价，用户要的是"低于"
        ("50", "¥55", False, False),     # 还没跌到
        ("50", "¥44", True, False),      # 售罄行不比：那格的"现价"其实是原价
        ("五十", "¥44", False, False),   # 预期价认不出数字
        ("50", "面议", False, False),    # 现价认不出数字
        ("", "¥44", False, False),       # 没设预期价
        (None, "¥44", False, False),
    ],
)
def test_expected_reached(expected, price, sold_out, reached):
    """到价判断：口径与 price_delta 一致，售罄和认不出数字都不比。"""
    assert app_module.expected_reached(expected, price, sold_out) is reached


@pytest.mark.parametrize(
    "value, shown, in_box",
    [
        ("50", "¥50", "50"),                     # 常规：清单里存的就是数字
        ("¥50", "¥50", "50"),                    # 手写的旧符号：脱掉再补，不叠成「¥¥50」
        (" ￥ 1,299.50 ", "¥1,299.50", "1,299.50"),
        ("50 左右", "¥50 左右", "50 左右"),      # 数字之外的字照旧留着
        ("", "", ""),
        (None, "", ""),
    ],
)
def test_expected_text_helpers(value, shown, in_box):
    """展示文本补半角「¥」，输入框回填的只有数字——两处都从存着的值算出来。"""
    assert app_module.expected_display(value) == shown
    assert app_module.expected_number(value) == in_box


def _expected_cell(w, row=0):
    return w.table.item(row, app_module.COL_EXPECT)


def test_expected_cell_states(window):
    """预期价格格三态：没设 / 设了没到价 / 到价。"""
    w = window("10000008780 | 甲 | 50\n10000008781 | 乙 | 60\n10000008782 | 丙\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))  # 44 < 50 → 到价
    w.OnResultReady(1, result_ok(price="¥66"))  # 66 > 60 → 没到

    reached = _expected_cell(w, 0)
    assert reached.text() == "¥50"
    assert reached.font().bold()
    assert reached.foreground().color().name() == theme.expected_reached_color(w.dark).name()
    assert "已低于预期价" in reached.toolTip()

    waiting = _expected_cell(w, 1)
    assert waiting.text() == "¥60"
    assert not waiting.font().bold()  # 只有到价才加粗
    assert waiting.foreground().color().name() == theme.muted_color(w.dark).name()

    unset = _expected_cell(w, 2)
    assert unset.text() == app_module.NO_DATA_TEXT
    assert unset.toolTip() == app_module.SET_EXPECTED_TIP


def test_expected_cell_follows_theme(window):
    """到价色跟主题走——不重画的话换完主题会停在旧主题的绿上。"""
    w = window("10000008780 | 甲 | 50\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))

    before = _expected_cell(w).foreground().color().name()
    w.SwitchTheme(not w.dark)
    after = _expected_cell(w).foreground().color().name()

    assert after == theme.expected_reached_color(w.dark).name()
    assert after != before


def test_expected_cell_ignores_sold_out_price(window):
    """售罄行的现价格装的是原价，不能拿它算到价——不然整屏假绿。"""
    w = window("10000008780 | 甲 | 50\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44", sold_out=True))

    assert not _expected_cell(w).font().bold()
    assert _expected_cell(w).foreground().color().name() == theme.muted_color(w.dark).name()


def test_expected_cell_ignores_unreadable_value_from_file(window):
    """清单里手写的末段不是个数字：不当预期价，整段留在名字里（不丢内容）。"""
    w = window("10000008780 | 甲 | 面议\n")
    w.LoadWatchlist(w.watchlist_path)

    assert w.rows[0]["entry"].expected_price == ""
    # 整段都留在名字里，没被当成两截丢掉
    assert w.table.item(0, app_module.COL_NAME).text() == "甲 面议"

    w.OnResultReady(0, result_ok(price="¥44"))
    assert _expected_cell(w).text() == app_module.NO_DATA_TEXT
    assert _expected_cell(w).toolTip() == app_module.SET_EXPECTED_TIP


def test_expected_cell_survives_price_clearing(window):
    """抓取开始前清价格时，预期价不清——它不是抓来的，只是暂时没得比。"""
    w = window("10000008780 | 甲 | 50\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))
    assert _expected_cell(w).font().bold()

    w.ClearPrices()

    assert _expected_cell(w).text() == "¥50"  # 还在
    assert not _expected_cell(w).font().bold()  # 现价没了，按没到价摆着
    assert w.table.item(0, app_module.COL_PRICE).text() == app_module.CLEARED_TEXT


def _fake_expected_dialog(monkeypatch, text, accepted=True):
    """把预期价输入框换成直接给文本的假弹窗（真弹窗会卡住测试）。"""

    class _Dialog:
        def exec_(self):
            return QDialog.Accepted if accepted else QDialog.Rejected

        def textValue(self):
            return text

    monkeypatch.setattr(
        app_module.MainWindow, "ExpectedPriceDialog", lambda self, row: _Dialog()
    )


def test_double_click_expected_cell_opens_editor(window, monkeypatch):
    """双击缩略图看大图，双击预期价格格才开编辑器，双击别的格子什么都不做。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    opened = []
    monkeypatch.setattr(w, "PreviewRow", lambda row: opened.append(("preview", row)))
    monkeypatch.setattr(
        w, "EditExpectedPrice", lambda row: opened.append(("expected", row))
    )

    w.OnCellDoubleClick(0, app_module.COL_IMG)
    w.OnCellDoubleClick(0, app_module.COL_EXPECT)
    w.OnCellDoubleClick(0, app_module.COL_PRICE)
    w.OnCellDoubleClick(0, app_module.COL_NAME)

    assert opened == [("preview", 0), ("expected", 0)]


def test_set_expected_price_writes_watchlist(window, monkeypatch):
    """设了预期价要立刻落盘，重新读清单还在（不然关掉程序就白设了）。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    _fake_expected_dialog(monkeypatch, "50")

    w.EditExpectedPrice(0)

    assert w.rows[0]["entry"].expected_price == "50"
    assert "预期价 ¥50" in w.progress_label.text()
    reloaded = links.load_links(w.watchlist_path)
    assert [(e.cluster_id, e.expected_price) for e in reloaded] == [("10000008780", "50")]
    # 落盘了就该按新价重画：现价 44 低于 50，这一格得绿起来
    w.OnResultReady(0, result_ok(price="¥44"))
    assert _expected_cell(w).font().bold()


def test_expected_price_dialog_prefills_the_number_only(window):
    """双击打开的输入框里只有数字：不用先删掉一个「¥」再打字（表格里再补符号）。"""
    w = window("10000008780 | 甲 | ¥50\n")
    w.LoadWatchlist(w.watchlist_path)

    dialog = w.ExpectedPriceDialog(0)

    assert dialog.textValue() == "50"
    assert _expected_cell(w).text() == "¥50"


def test_expected_price_with_symbol_is_stored_as_a_number(window, monkeypatch):
    """手快连着符号一起粘进来也收：清单里存的还是数字，符号只在展示时补。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    _fake_expected_dialog(monkeypatch, "  ¥50 ")

    w.EditExpectedPrice(0)

    assert w.rows[0]["entry"].expected_price == "50"
    assert _expected_cell(w).text() == "¥50"
    assert [e.expected_price for e in links.load_links(w.watchlist_path)] == ["50"]


def test_clear_expected_price(window, monkeypatch):
    """输入框留空 = 取消设置：清单里那段跟着消失，格子回到占位符。"""
    w = window("10000008780 | 甲 | 50\n")
    w.LoadWatchlist(w.watchlist_path)
    _fake_expected_dialog(monkeypatch, "   ")

    w.EditExpectedPrice(0)

    assert w.rows[0]["entry"].expected_price == ""
    assert _expected_cell(w).text() == app_module.NO_DATA_TEXT
    assert "已清除" in w.progress_label.text()
    assert [e.expected_price for e in links.load_links(w.watchlist_path)] == [""]


def test_cancel_expected_price_dialog_changes_nothing(window, monkeypatch):
    """点取消什么都不改，也不写文件。"""
    w = window("10000008780 | 甲 | 50\n")
    w.LoadWatchlist(w.watchlist_path)
    with open(w.watchlist_path, encoding="utf-8") as f:
        before = f.read()
    _fake_expected_dialog(monkeypatch, "80", accepted=False)

    w.EditExpectedPrice(0)

    assert w.rows[0]["entry"].expected_price == "50"
    with open(w.watchlist_path, encoding="utf-8") as f:
        assert f.read() == before


@pytest.mark.parametrize("text", ["面议", "0", "-5", "abc"])
def test_expected_price_rejects_unusable_input(window, monkeypatch, msgboxes, text):
    """认不出或不是正数的输入拦下来：存进去也永远不会到价。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    _fake_expected_dialog(monkeypatch, text)

    w.EditExpectedPrice(0)

    assert w.rows[0]["entry"].expected_price == ""
    assert msgboxes[-1]["kind"] == "warning"
    assert msgboxes[-1]["text"] == app_module.EXPECTED_BAD_INPUT


def test_expected_price_rolls_back_when_watchlist_write_fails(window, monkeypatch, msgboxes):
    """写清单失败时回滚：不留"表格里绿着、清单里其实没写"这种对不上的状态。"""
    w = window("10000008780 | 甲 | 50\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        links, "save_watchlist", lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘满"))
    )
    _fake_expected_dialog(monkeypatch, "80")

    w.EditExpectedPrice(0)

    assert w.rows[0]["entry"].expected_price == "50"  # 退回原值
    assert _expected_cell(w).text() == "¥50"


def test_refresh_keeps_expected_price(window):
    """刷新列表会重写整个文件，预期价不能在这一步丢掉。"""
    w = window("10000008780 | 甲 | 50\n10000008781 | 乙 | 88\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnRefreshList()

    assert [(e.cluster_id, e.expected_price) for e in links.load_links(w.watchlist_path)] == [
        ("10000008780", "50"),
        ("10000008781", "88"),
    ]


# ---------------- 收藏 ----------------


def _favorite_cell(w, row=0):
    return w.table.item(row, app_module.COL_FAVORITE)


def _file_favorite(path):
    """清单文件里第一行的收藏标记。"""
    return links.load_links(path)[0].favorite


def test_favorite_cell_states(window):
    """收藏格两态：收藏了实心黄星，没收藏空心灰星，提示语也跟着换。"""
    w = window("10000008780 | 甲 | *\n10000008781 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)

    on = _favorite_cell(w, 0)
    assert on.text() == app_module.FAVORITE_ON_TEXT
    assert on.toolTip() == app_module.FAVORITE_ON_TIP
    assert on.foreground().color().name() == theme.favorite_color(w.dark, True).name()

    off = _favorite_cell(w, 1)
    assert off.text() == app_module.FAVORITE_OFF_TEXT
    assert off.toolTip() == app_module.FAVORITE_OFF_TIP
    assert off.foreground().color().name() == theme.favorite_color(w.dark, False).name()


def test_favorite_off_star_is_the_muted_colour(window):
    """没收藏的空心星跟「原价」同色：一屏里它占大多数，不该比商品名还显眼。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    assert _favorite_cell(w).foreground().color().name() == theme.muted_color(w.dark).name()


def test_favorite_cell_follows_theme(window):
    """两套主题的星色不一样，换主题要重画，别停在旧主题那档上。"""
    w = window("10000008780 | 甲 | *\n10000008781 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)

    before = (_favorite_cell(w, 0).foreground().color().name(),
              _favorite_cell(w, 1).foreground().color().name())
    w.SwitchTheme(not w.dark)
    after = (_favorite_cell(w, 0).foreground().color().name(),
             _favorite_cell(w, 1).foreground().color().name())

    assert after == (theme.favorite_color(w.dark, True).name(),
                     theme.favorite_color(w.dark, False).name())
    assert after != before


def test_favorite_header_tooltip_explains_the_click(window):
    """表头说清楚这一格是能点的，也顺带告诉人文件里那一段长什么样。"""
    w = window()
    tip = w.table.horizontalHeaderItem(app_module.COL_FAVORITE).toolTip()
    assert "单击" in tip and "收藏" in tip


def test_click_favorite_cell_toggles_and_writes_back(window):
    """单击收藏格：星标、清单文件、进度条三者一起跟上。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnCellClick(0, app_module.COL_FAVORITE)

    assert w.rows[0]["entry"].favorite is True
    assert _favorite_cell(w).text() == app_module.FAVORITE_ON_TEXT
    assert _file_favorite(w.watchlist_path) is True
    assert "已加入收藏" in w.progress_label.text()

    w.OnCellClick(0, app_module.COL_FAVORITE)

    assert w.rows[0]["entry"].favorite is False
    assert _favorite_cell(w).text() == app_module.FAVORITE_OFF_TEXT
    assert _file_favorite(w.watchlist_path) is False
    assert "已取消收藏" in w.progress_label.text()


def test_click_favorite_cell_writes_cache(window):
    """缓存里那一列也跟着改：关掉程序再开时它要跟清单对得上。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnCellClick(0, app_module.COL_FAVORITE)
    assert w.store.get_item("10000008780")["favorite"] == 1

    w.OnCellClick(0, app_module.COL_FAVORITE)
    assert w.store.get_item("10000008780")["favorite"] == 0


def test_click_other_cells_does_not_toggle_favorite(window):
    """单击别的格子不该顺手收藏——第一列贴着图片列，误点很容易。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnCellClick(0, app_module.COL_IMG)
    w.OnCellClick(0, app_module.COL_NAME)

    assert w.rows[0]["entry"].favorite is False
    assert _file_favorite(w.watchlist_path) is False


def test_favorite_can_be_toggled_while_fetching(window):
    """抓取中也允许点：收藏只是 entry 上的一个 bool，跟轮询任务不搭界。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    w.SetBusy(True)

    w.OnCellClick(0, app_module.COL_FAVORITE)

    assert w.rows[0]["entry"].favorite is True
    assert _file_favorite(w.watchlist_path) is True
    assert not w.btn_add.isEnabled()  # 别的清单操作确实还灰着


def test_favorite_rolls_back_when_watchlist_write_fails(window, monkeypatch):
    """写清单失败就把表格和缓存一起退回去，不留「星亮着、文件里没有」的分叉。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        links, "save_watchlist", lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘满"))
    )

    w.OnCellClick(0, app_module.COL_FAVORITE)

    assert w.rows[0]["entry"].favorite is False  # 退回原值
    assert _favorite_cell(w).text() == app_module.FAVORITE_OFF_TEXT
    assert w.store.get_item("10000008780")["favorite"] == 0


def test_favorite_rolls_back_to_on_when_unfavoriting_fails(window, monkeypatch):
    """取消收藏时写盘失败也一样回滚：星还得亮着，跟文件里那份对上。"""
    w = window("10000008780 | 甲 | *\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        links, "save_watchlist", lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘满"))
    )

    w.OnCellClick(0, app_module.COL_FAVORITE)

    assert w.rows[0]["entry"].favorite is True
    assert _favorite_cell(w).text() == app_module.FAVORITE_ON_TEXT
    assert w.store.get_item("10000008780")["favorite"] == 1


def test_toggle_favorite_ignores_out_of_range_row(window):
    """行号越界（比如点空白处）直接返回 False，不抛异常。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    assert w.ToggleFavorite(5) is False


def test_load_watchlist_syncs_favorite_into_cache(window):
    """启动时清单里的收藏要写进缓存，界面上那份也是从清单读的。"""
    w = window("10000008780 | 甲 | *\n10000008781 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)

    assert w.store.get_item("10000008780")["favorite"] == 1
    assert w.store.get_item("10000008781")["favorite"] == 0


def test_refresh_keeps_favorite(window):
    """刷新列表会重写整个文件，收藏标记不能在这一步丢掉。"""
    w = window("10000008780 | 甲 | 50\n10000008781 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnCellClick(1, app_module.COL_FAVORITE)

    w.OnRefreshList()

    assert [(e.cluster_id, e.favorite) for e in links.load_links(w.watchlist_path)] == [
        ("10000008780", False),
        ("10000008781", True),
    ]


def test_favorite_survives_fetch_result(window):
    """抓完一轮重画整行，收藏是从 entry 拿的，不会被抓取结果冲掉。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnCellClick(0, app_module.COL_FAVORITE)

    w.OnResultReady(0, result_ok(price="¥44"))

    assert _favorite_cell(w).text() == app_module.FAVORITE_ON_TEXT
    assert w.rows[0]["entry"].favorite is True


# ---------------- 30日均价 ----------------


@pytest.mark.parametrize(
    "price, avg, sold_out, cheaper",
    [
        ("¥44", "¥205", False, True),    # 比均价便宜
        ("¥205", "¥205", False, False),  # 持平不算：那就是均价那个水平
        ("¥300", "¥205", False, False),  # 比均价贵
        ("¥44", "¥205", True, False),    # 售罄行不比：那格的"现价"其实是原价
        ("面议", "¥205", False, False),  # 现价认不出数字
        ("¥44", "面议", False, False),   # 均价认不出数字
        ("¥44", "", False, False),       # 接口没给均价
        ("¥44", None, False, False),
    ],
)
def test_below_average(price, avg, sold_out, cheaper):
    """低于均价的判断：口径与 expected_reached 一致，售罄和认不出数字都不比。"""
    assert app_module.below_average(price, avg, sold_out) is cheaper


def _avg_cell(w, row=0):
    return w.table.item(row, app_module.COL_AVG)


def test_avg_cell_highlights_when_cheaper_than_average(window):
    """现价低于均价时均价那格变绿加粗；没到那个份上就是平常的字色。"""
    w = window("10000008780 | 甲\n10000008781 | 乙\n10000008782 | 丙\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44", avg=205))   # 44 < 205 → 划算
    w.OnResultReady(1, result_ok(price="¥300", avg=205))  # 比均价贵 → 不变
    w.OnResultReady(2, result_ok(price="¥44", avg=None))  # 接口没给均价 → 占位符

    cheaper = _avg_cell(w, 0)
    assert cheaper.text() == "¥205"
    assert cheaper.font().bold()
    assert cheaper.foreground().color().name() == theme.below_average_color(w.dark).name()
    assert "低于30日均价" in cheaper.toolTip()

    normal = _avg_cell(w, 1)
    assert normal.text() == "¥205"
    assert not normal.font().bold()  # 只有更便宜才加粗
    assert normal.toolTip() == "¥205"  # 不变绿时提示还是整格文本

    assert _avg_cell(w, 2).text() == app_module.NO_DATA_TEXT


def test_avg_cell_ignores_sold_out_price(window):
    """售罄行的现价其实是原价，不能拿它算「比均价划算」——不然整屏假绿。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥88", avg=205, sold_out=True))

    assert _avg_cell(w).text() == "¥205"
    assert not _avg_cell(w).font().bold()


def test_avg_cell_follows_theme(window):
    """便宜色跟着主题走——不重画的话换完主题会停在旧主题的绿上。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44", avg=205))

    before = _avg_cell(w).foreground().color().name()
    w.SwitchTheme(not w.dark)
    after = _avg_cell(w).foreground().color().name()

    assert after == theme.below_average_color(w.dark).name()
    assert after != before


# ---------------- 史低价 ----------------


@pytest.mark.parametrize(
    "lowest, price, sold_out, expected",
    [
        (None, "¥44", False, "¥44"),    # 第一次抓到：这个价就是史低价
        ("", "¥44", False, "¥44"),      # 记过但空着（老库补出来的列）→ 按没有记录处理
        ("¥50", "¥44", False, "¥44"),   # 抓到更低的 → 刷新记录
        ("¥44", "¥50", False, None),    # 比史低价贵 → 不动
        ("¥44", "¥44", False, None),    # 持平 → 也没必要重写一遍
        ("¥50", "¥44", True, None),     # 售罄的不记：那格的"现价"其实是原价
        ("¥44", None, False, None),     # 这次没抓到价格
        ("¥44", "面议", False, None),   # 现价认不出数字 → 宁可不动
        ("面议", "¥44", False, "¥44"),  # 存着的那条读不出数字 → 让这次的顶上
    ],
)
def test_updated_lowest(lowest, price, sold_out, expected):
    """史低价只降不升：售罄不比、认不出数字不比、不比现存的更低就不写。"""
    assert app_module.updated_lowest(lowest, price, sold_out) == expected


@pytest.mark.parametrize(
    "price, lowest, sold_out, at_low",
    [
        ("¥44", "¥44", False, True),    # 现价就是史低价（这一档多半是刚刷出来的）
        ("¥44", "¥50", False, True),    # 比史低价还低只可能是手改过的库，一起认
        ("¥50", "¥44", False, False),   # 比史低价贵 → 不是最便宜的一档
        ("¥44", "¥44", True, False),    # 售罄行不比：那格的"现价"其实是原价
        ("面议", "¥44", False, False),  # 现价认不出数字
        ("¥44", None, False, False),    # 还没记过史低价
        ("¥44", "", False, False),
    ],
)
def test_at_lowest(price, lowest, sold_out, at_low):
    """命中史低价的判断：口径与到价、低于均价一致。"""
    assert app_module.at_lowest(price, lowest, sold_out) is at_low


def _low_cell(w, row=0):
    return w.table.item(row, app_module.COL_LOW)


def test_lowest_cell_highlights_a_new_low(window):
    """抓到新低时这一格变绿加粗；价格涨回去记录留着，但不再变色。"""
    w = window("10000008780 | 甲\n10000008781 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥44"))  # 第一次抓到 → 这个价就是史低价
    w.OnResultReady(1, result_ok(price="¥60"))
    w.OnResultReady(1, result_ok(price="¥70"))  # 涨回去 → 记录不动，也就不再命中

    fresh = _low_cell(w, 0)
    assert fresh.text() == "¥44"
    assert fresh.font().bold()
    assert fresh.foreground().color().name() == theme.lowest_color(w.dark).name()
    assert "就是史低价" in fresh.toolTip()

    back_up = _low_cell(w, 1)
    assert back_up.text() == "¥60"  # 史低价没跟着涨到 70
    assert not back_up.font().bold()
    assert back_up.toolTip() == "¥60"  # 没命中时提示还是整格文本


def test_lowest_cell_ignores_sold_out_price(window):
    """售罄那一下不记史低价：那格的"现价"其实是原价，记进去就是一条假记录。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥88", sold_out=True))

    assert _low_cell(w).text() == app_module.NO_DATA_TEXT


def test_cached_lowest_shows_on_startup(window):
    """重开程序时上一次攒下的史低价照常显示；没记过的行还是占位符。"""
    w = window("10000008780\n10000008781\n")
    _seed_cache(w, price="¥50", lowest="¥38")

    w.LoadWatchlist(w.watchlist_path)

    cell = _low_cell(w)
    assert cell.text() == "¥38"
    assert not cell.font().bold()  # 现价 50 比史低价贵 → 不是最便宜的一档
    assert _low_cell(w, 1).text() == app_module.NO_DATA_TEXT


def test_clearing_prices_keeps_the_lowest(window):
    """抓取开始清价时史低价不清：它是以前抓到过的事，不是这一轮的数据。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥50", lowest="¥38")
    w.LoadWatchlist(w.watchlist_path)

    w.ClearPrices()

    assert w.table.item(0, app_module.COL_PRICE).text() == app_module.CLEARED_TEXT
    assert _low_cell(w).text() == "¥38"
    assert not _low_cell(w).font().bold()  # 现价是空的，这轮没什么可比


def test_lowest_cell_follows_theme(window):
    """命中色跟着主题走——不重画的话换完主题会停在旧主题的绿上。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))

    before = _low_cell(w).foreground().color().name()
    w.SwitchTheme(not w.dark)
    after = _low_cell(w).foreground().color().name()

    assert after == theme.lowest_color(w.dark).name()
    assert after != before


# ---------------- 缓存价格 / 涨跌 ----------------


CACHED_AT = "2026-09-16T10:30:00"


def _seed_cache(
    w, price="¥50", reference=None, avg=None, sold_out=False, when=CACHED_AT,
    cluster_id="10000008780", deals=None, deals_when=None, stock=None, lowest=None,
    fetched_when=None, name="甲",
):
    """往缓存里塞一条「上次抓取」的价格（默认第一行那件商品）。

    时间是写回去的（upsert 自己记的是当前时间），这样提示语可以断言；
    when=None 模拟老库补列后留下的空时间戳。deals 给成交（判新增时的基准），
    deals_when 给它的抓取时刻——两个都省掉就是"还没抓到过成交"。
    stock 给上次抓到的剩余件数，lowest 给攒下来的史低价（不传就是没记过）。
    """
    w.store.upsert_item(
        cluster_id, name, None,
        price_text=price, reference_price=reference, avg_text=avg, sold_out=sold_out,
        stock_count=stock, lowest_price=lowest, deals=deals,
    )
    if fetched_when is None:
        fetched_when = when
    with w.store.conn:
        w.store.conn.execute(
            "UPDATE items SET price_updated_at = ? WHERE cluster_id = ?",
            (when, cluster_id),
        )
        if fetched_when is not None:
            w.store.conn.execute(
                "UPDATE items SET updated_at = ? WHERE cluster_id = ?",
                (fetched_when, cluster_id),
            )
        if deals is not None:
            w.store.conn.execute(
                "UPDATE items SET deals_updated_at = ? WHERE cluster_id = ?",
                (deals_when or when, cluster_id),
            )


def _delta(w, row=0):
    """「现价」格末尾那截涨跌的文本（没有就是 None）。"""
    return w.table.item(row, app_module.COL_PRICE).data(app_module.DELTA_ROLE)


def _stock(w, row=0):
    """「现价」格末尾那截剩余件数的文本（没有就是 None）。"""
    return w.table.item(row, app_module.COL_PRICE).data(app_module.STOCK_ROLE)


def test_cached_price_shows_on_startup_with_its_timestamp(window):
    """重开程序先显示上次抓到的价格，并说清是什么时候抓的。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥138", reference="¥199", avg="¥150")

    w.LoadWatchlist(w.watchlist_path)

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == "¥138"
    assert cell.toolTip() == "上次更新时间：2026-09-16 10:30:00"
    assert w.table.item(0, app_module.COL_REF).text() == "¥199"
    assert w.table.item(0, app_module.COL_AVG).text() == "¥150"


def test_cached_sold_out_row_says_so_on_startup(window):
    """缓存里记着售罄：价格前缀和「那是原价」的解释都要跟着回来，原价列也补上。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥138", sold_out=True)

    w.LoadWatchlist(w.watchlist_path)

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == f"{app_module.SOLD_OUT_TEXT} ¥138"
    assert "原价" in cell.toolTip()
    assert "上次更新时间" in cell.toolTip()
    assert w.table.item(0, app_module.COL_REF).text() == "¥138"


@pytest.mark.parametrize("when", [None, "", "   "])
def test_cached_price_without_timestamp_never_claims_a_time(window, when):
    """没有时间戳就只说价格，不要拿别的钟点凑一句「上次更新时间」。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥138", when=when)

    w.LoadWatchlist(w.watchlist_path)

    assert w.table.item(0, app_module.COL_PRICE).toolTip() == "¥138"


def test_no_cache_still_renders_placeholders(window):
    """缓存里没有价格就还是占位符。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == app_module.NO_DATA_TEXT
    assert cell.toolTip() == ""


@pytest.mark.parametrize(
    "cached, fetched, expected",
    [
        ("¥50", "¥44", "¥44 ↓6"),
        ("¥44", "¥50", "¥50 ↑6"),
        ("¥44", "¥44", "¥44"),  # 没变就不尾随「-」，格子里就一个价格
    ],
)
def test_price_delta_is_appended_to_the_current_price(window, cached, fetched, expected):
    """涨跌拼在现价后面，符号只有 ↑↓。"""
    w = window("10000008780\n")
    _seed_cache(w, price=cached)
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price=fetched))

    assert w.table.item(0, app_module.COL_PRICE).text() == expected


def test_first_fetch_has_no_delta(window):
    """第一次抓到，没有上一次可比，就不显示涨跌——而不是显示 0。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥44"))

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44"
    assert _delta(w) is None


def test_delta_is_skipped_when_previous_fetch_was_sold_out(window):
    """上次售罄时那一格装的是原价，跟市集现价比出来的「涨跌」没有意义。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥138", sold_out=True)
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥44"))

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44"
    assert _delta(w) is None


def test_delta_is_skipped_when_the_item_just_sold_out(window):
    """这次售罄：现价格已经标了「已售罄」，再跟上一比就是在比两个不同的东西。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥44")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="138", sold_out=True))

    assert w.table.item(0, app_module.COL_PRICE).text() == f"{app_module.SOLD_OUT_TEXT} ¥138"
    assert _delta(w) is None


def test_delta_color_follows_the_theme(window):
    """涨跌的颜色按主题选，换主题重画时要跟着换（不然会停在旧主题的色上）。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))

    def color():
        return w.table.item(0, app_module.COL_PRICE).data(app_module.DELTA_COLOR_ROLE)

    before = color().name()
    assert before == theme.price_delta_color(-6, w.dark).name()

    w.SwitchTheme(not w.dark)

    assert color().name() == theme.price_delta_color(-6, w.dark).name()
    assert color().name() != before


def test_delta_survives_a_table_rebuild(window):
    """重画表格（换主题、拖拽排序）不能把涨跌弄丢。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))

    w.RebuildRows()

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44 ↓6"
    assert _delta(w) == "↓6"


def test_stock_count_shows_after_the_price(window):
    """抓到「最低价仅1件」就在现价后面补一截「 · 1件」，用弱化色。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥44", stock=1))

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == "¥44 · 1件"
    assert _stock(w) == " · 1件"
    assert cell.data(app_module.STOCK_COLOR_ROLE).name() == (
        theme.muted_color(w.dark).name()
    )
    assert cell.toolTip() == "当前价格还1件"  # 列窄到画不下时还能从提示里看到


def test_stock_count_sits_after_the_delta(window):
    """价格同时变了就三截并排，顺序是现价 / 涨跌 / 剩余件数（拆的时候是从右往左切的）。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥44", stock=2))

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == "¥44 ↓6 · 2件"
    assert _delta(w) == "↓6"
    assert _stock(w) == " · 2件"


def test_stock_count_survives_a_table_rebuild(window):
    """重画表格（换主题、拖拽排序）时走的是缓存那条路，件数不能丢。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44", stock=3))

    w.RebuildRows()

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44 · 3件"
    assert _stock(w) == " · 3件"


def test_failed_fetch_falls_back_to_the_cached_stock_count(window):
    """抓失败退回缓存时件数跟着一起退，不能只剩个价格。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥44", stock=2)
    w.LoadWatchlist(w.watchlist_path)
    assert _stock(w) == " · 2件"

    w.OnResultReady(0, result_fail("读取超时"))

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44 · 2件"


def test_no_stock_count_leaves_the_price_cell_alone(window):
    """接口没报件数（「当前最低价」那种）就照旧只显示价格，不凭空补一截。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥44"))

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == "¥44"
    assert _stock(w) is None


def test_sold_out_has_no_stock_count(window):
    """售罄的按钮文案是「已售罄」，没有件数可报。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(price="¥138", sold_out=True))

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == f"{app_module.SOLD_OUT_TEXT} ¥138"
    assert _stock(w) is None


def test_failed_fetch_falls_back_to_the_cached_price(window):
    """抓失败不清空价格：还显示上次抓到的那个数，说清时间，涨跌撤掉。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))
    assert _delta(w) == "↓6"

    w.OnResultReady(0, result_fail("读取超时"))

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == "¥44"
    assert "上次更新时间" in cell.toolTip()
    assert _delta(w) is None


def test_failed_fetch_without_any_cache_stays_placeholder(window):
    """失败且本来就没有价格可退：还是占位符，提示里也别提什么更新时间。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_fail("HTTP 500"))

    cell = w.table.item(0, app_module.COL_PRICE)
    assert cell.text() == app_module.NO_DATA_TEXT
    assert cell.toolTip() == ""


def test_price_delegate_hands_only_the_price_to_the_base_style(window):
    """交给基类的文本要去掉涨跌那一截——位置由基类说了算，两截才不会叠在一起。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))

    index = w.table.model().index(0, app_module.COL_PRICE)
    option = QStyleOptionViewItem()
    w.table.itemDelegateForColumn(app_module.COL_PRICE).initStyleOption(option, index)

    assert index.data(Qt.DisplayRole) == "¥44 ↓6"
    assert option.text == "¥44 "  # 分隔的空格留着，基类按它把现价摆在该在的地方


def test_name_tooltip_carries_the_cluster_id(window):
    """ID 没有单独一列（那点宽度给了商品名），完整的 clusterID 挂在商品名的
    悬停提示里：名称 + ID 两行——腾走一列，就得钉住 ID 确实还在别处看得见。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)

    assert "ID" not in app_module.HEADERS
    assert w.table.item(0, app_module.COL_NAME).toolTip() == "甲\n10000008780"

    # 名称还是占位符时就只报 ID，别弹一句没信息量的「…」
    bare = window("10000000002\n")
    bare.LoadWatchlist(bare.watchlist_path)
    assert bare.table.item(0, app_module.COL_NAME).toolTip() == "10000000002"


# ---------------- 店铺（自营徽标 + 第二行店名） ----------------


def test_name_tooltip_carries_the_shop():
    """店铺那一行只在有话说时出现：商家给店名、自营给「会员购（自营）」、
    查过但认不出（商品已删）说明一下；没查过的干脆不提，免得像是查失败了。"""
    assert app_module.name_tooltip("甲", "1", "Vsinger官方旗舰店", False, True) == (
        "甲\n店铺：Vsinger官方旗舰店\n1"
    )
    assert app_module.name_tooltip("甲", "1", None, True, True) == (
        "甲\n店铺：会员购（自营）\n1"
    )
    assert app_module.name_tooltip("甲", "1", None, None, True) == (
        "甲\n店铺：未知（商品可能已下架）\n1"
    )
    assert app_module.name_tooltip("甲", "1") == "甲\n1"


def test_fill_row_shows_the_shop_from_cache(window):
    """首屏就用缓存里的店名：不必等抓一轮才看得见（缓存是上次查到的）。"""
    w = window("10000008780 | 甲\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": "Vsinger官方旗舰店", "self": False},
    )
    w.LoadWatchlist(w.watchlist_path)

    cell = w.table.item(0, app_module.COL_NAME)
    assert cell.text() == "甲"  # 格子里仍是名字，店名由 delegate 画在第二行
    assert cell.data(app_module.NAME_SHOP_ROLE) == "Vsinger官方旗舰店"
    assert cell.data(app_module.NAME_SELF_ROLE) is False
    assert cell.toolTip() == "甲\n店铺：Vsinger官方旗舰店\n10000008780"


def test_fill_row_marks_self_sold(window):
    """自营商品：名字前面挂徽标，没有第二行（不画一个空的店名）。"""
    w = window("10000008780 | 甲\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": None, "self": True},
    )
    w.LoadWatchlist(w.watchlist_path)

    cell = w.table.item(0, app_module.COL_NAME)
    assert cell.data(app_module.NAME_SELF_ROLE) is True
    assert cell.data(app_module.NAME_SHOP_ROLE) is None
    assert "会员购（自营）" in cell.toolTip()


def test_fill_row_marks_a_shop_that_could_not_be_checked(window):
    """查过了却认不出店铺（商品被删）：第二行写占位而不是空着，提示里说明原因。"""
    w = window("10000008780 | 甲\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": None, "self": None},
    )
    w.LoadWatchlist(w.watchlist_path)

    cell = w.table.item(0, app_module.COL_NAME)
    assert cell.data(app_module.NAME_SELF_ROLE) is False
    assert cell.data(app_module.NAME_SHOP_ROLE) == app_module.UNKNOWN_SHOP_LINE
    assert "商品可能已下架" in cell.toolTip()


def test_fill_row_prefers_the_badge_over_the_unknown_placeholder(window):
    """商品已删但服务标签说自营：给徽标，不要「店铺未知」那个占位。"""
    w = window("10000008780 | 甲\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": None, "self": True},
    )
    w.LoadWatchlist(w.watchlist_path)

    cell = w.table.item(0, app_module.COL_NAME)
    assert cell.data(app_module.NAME_SELF_ROLE) is True
    assert cell.data(app_module.NAME_SHOP_ROLE) is None


def test_result_ready_saves_the_shop(window):
    """抓取回填：店铺跟着结果一起写进缓存，格子和提示立刻跟着变。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    result = result_ok(name="甲")
    result["item_id"] = "13662015"
    result["shop"] = {"item_id": "13662015", "name": "幻梦模玩", "self": False}
    w.OnResultReady(0, result)

    cell = w.table.item(0, app_module.COL_NAME)
    assert cell.data(app_module.NAME_SHOP_ROLE) == "幻梦模玩"
    assert "店铺：幻梦模玩" in cell.toolTip()
    record = w.store.get_item("10000008780")
    assert record["shop_name"] == "幻梦模玩"
    assert record["shop_self"] == 0
    assert record["shop_item_id"] == "13662015"


def test_result_ready_without_a_shop_keeps_the_cached_one(window):
    """这次没查到店铺（网络抖了一下）：缓存里那份照旧显示，不能被清空。"""
    w = window("10000008780 | 甲\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": "幻梦模玩", "self": False},
    )
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(name="甲"))

    assert w.table.item(0, app_module.COL_NAME).data(app_module.NAME_SHOP_ROLE) == "幻梦模玩"
    assert w.store.get_item("10000008780")["shop_name"] == "幻梦模玩"


def test_painting_a_name_cell_with_shop_does_not_blow_up(window, qapp):
    """整条绘制路径真走一遍（离屏渲染看不到字，但崩了会立刻现形）。"""
    w = window("10000008780\n")
    w.store.upsert_item(
        "10000008780", "很长的商品名，长到需要省略号，免得画到格子外面去", None,
        shop={"item_id": "13662015", "name": "Vsinger官方旗舰店", "self": False},
    )
    w.LoadWatchlist(w.watchlist_path)
    w.show()
    qapp.processEvents()

    w.table.viewport().grab()

    assert w.table.item(0, app_module.COL_NAME).data(app_module.NAME_SHOP_ROLE)


def test_painting_a_name_cell_with_the_badge_does_not_blow_up(window, qapp):
    """自营徽标那条路也真画一遍：圆角矩形 + 白字，坐标算错会立刻现形。"""
    w = window("10000008780\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": None, "self": True},
    )
    w.LoadWatchlist(w.watchlist_path)
    w.show()
    qapp.processEvents()

    w.table.viewport().grab()

    assert w.table.item(0, app_module.COL_NAME).data(app_module.NAME_SELF_ROLE) is True


def test_segment_rect_sits_right_after_the_price(qapp):
    """涨跌的落点紧接在现价右边，且跟现价同一行——位置对不上两截就会叠住。"""
    metrics = QFontMetrics(qapp.font())
    text_rect = QRect(0, 0, 120, 20)
    left = text_rect.left() + metrics.horizontalAdvance("¥44 ")
    rect = app_module.segment_rect(metrics, text_rect, left, "↓6")

    assert rect.left() == metrics.horizontalAdvance("¥44 ")
    assert rect.top() == text_rect.top()
    assert rect.height() == text_rect.height()
    assert rect.right() == text_rect.right()


def test_segment_rect_gives_up_when_it_does_not_fit(qapp):
    """格子窄到放不下就干脆不画：宁可不显示这一截，也不要糊成一团。"""
    metrics = QFontMetrics(qapp.font())
    left = metrics.horizontalAdvance("¥44 ")
    assert app_module.segment_rect(metrics, QRect(0, 0, 8, 20), left, "↓6") is None


def test_painting_a_price_cell_with_a_delta_does_not_blow_up(window, qapp):
    """整条绘制路径真走一遍（离屏渲染看不到字，但崩了会立刻现形）。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥44"))
    w.show()
    qapp.processEvents()

    w.table.viewport().grab()

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44 ↓6"


# ---------------- 抓取前清空价格 ----------------


def _start_fetch(w, monkeypatch):
    """起一轮抓取，并把线程真跑起来这件事挡掉（这里只关心界面状态）。"""
    monkeypatch.setattr(app_module, "PollerThread", FakePoller)
    w.OnFetchPrices()


def test_fetch_clears_prices_so_progress_is_visible(window, monkeypatch):
    """点抓取先把价格清成「--」：不然新旧值混在一起，看不出刷到哪一行了。"""
    w = window("10000008780\n10000000002\n")
    _seed_cache(w, price="¥138")
    w.LoadWatchlist(w.watchlist_path)
    assert w.table.item(0, app_module.COL_PRICE).text() == "¥138"

    _start_fetch(w, monkeypatch)

    for row in (0, 1):
        for col in (app_module.COL_PRICE, app_module.COL_REF, app_module.COL_AVG):
            cell = w.table.item(row, col)
            assert cell.text() == app_module.CLEARED_TEXT
            assert cell.toolTip() == ""  # 「--」没什么好提示的


def test_cleared_row_gets_its_price_back_when_the_result_arrives(window, monkeypatch):
    """轮到哪一行，哪一行就先填上——这就是"刷到哪了"的进度。"""
    w = window("10000008780\n10000000002\n")
    w.LoadWatchlist(w.watchlist_path)
    _start_fetch(w, monkeypatch)

    w.OnResultReady(0, result_ok(price="¥44"))

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44"
    assert w.table.item(1, app_module.COL_PRICE).text() == app_module.CLEARED_TEXT


def test_cleared_prices_survive_a_redraw(window, monkeypatch):
    """抓取中途重画表格（换主题）不能让没抓到的行冒出旧价格。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥138")
    w.LoadWatchlist(w.watchlist_path)
    _start_fetch(w, monkeypatch)

    w.RebuildRows()

    assert w.table.item(0, app_module.COL_PRICE).text() == app_module.CLEARED_TEXT


def test_pending_prices_come_back_when_the_run_ends(window, monkeypatch):
    """收尾时把没轮到的行还回来：否则一片「--」看着像价格被弄丢了。"""
    w = window("10000008780\n10000000002\n")
    _seed_cache(w, price="¥138", cluster_id="10000000002")  # 只有第二行有缓存
    w.LoadWatchlist(w.watchlist_path)
    _start_fetch(w, monkeypatch)
    w.OnResultReady(0, result_ok(price="¥44"))

    w.OnPollFinished()

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44"  # 抓到的留着
    cell = w.table.item(1, app_module.COL_PRICE)
    assert cell.text() == "¥138"  # 没轮到的退回缓存
    assert "上次更新时间" in cell.toolTip()


def test_stopped_run_also_brings_pending_prices_back(window, monkeypatch):
    """中途停止也一样：停的是抓取，不是把已有价格抹掉。"""
    w = window("10000008780\n10000000002\n")
    _seed_cache(w, price="¥138", cluster_id="10000000002")
    w.LoadWatchlist(w.watchlist_path)
    _start_fetch(w, monkeypatch)

    w.OnStopFetch()
    w.OnPollFinished()

    assert w.table.item(1, app_module.COL_PRICE).text() == "¥138"
    assert "已停止" in w.progress_label.text()


def test_failed_result_also_stops_being_pending(window, monkeypatch):
    """失败了也算"轮到过"：该退回缓存显示，而不是继续挂着「--」。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥138")
    w.LoadWatchlist(w.watchlist_path)
    _start_fetch(w, monkeypatch)

    w.OnResultReady(0, result_fail("HTTP 500"))

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥138"


# ---------------- 仅抓取新添加 ----------------


def _start_fetch_new(w, monkeypatch):
    """起一轮「仅抓取新添加商品」，同样把线程挡掉。"""
    monkeypatch.setattr(app_module, "PollerThread", FakePoller)
    w.OnFetchNew()


def test_fetch_new_only_asks_for_items_without_a_price(window, monkeypatch):
    """只请求还没抓到过价的那几件；已经有价的连问都不问。"""
    w = window("10000008780\n10000000002\n10000000003\n")
    _seed_cache(w, price="¥138")                           # 第一行有价
    _seed_cache(w, price="¥99", cluster_id="10000000003")  # 第三行也有
    w.LoadWatchlist(w.watchlist_path)

    _start_fetch_new(w, monkeypatch)

    assert [e.cluster_id for _, e in w.poller.tasks] == ["10000000002"]


def test_fetch_new_leaves_the_other_rows_prices_alone(window, monkeypatch):
    """只抓新商品时，已经有价的行不该跟着空一整轮。"""
    w = window("10000008780\n10000000002\n")
    _seed_cache(w, price="¥138")
    w.LoadWatchlist(w.watchlist_path)

    _start_fetch_new(w, monkeypatch)

    assert w.table.item(0, app_module.COL_PRICE).text() == "¥138"  # 没被清成「--」
    assert w.table.item(1, app_module.COL_PRICE).text() == app_module.CLEARED_TEXT


def test_fetch_new_counts_only_this_round_in_the_summary(window, monkeypatch):
    """总结里报的是这一轮抓的几件，不是清单总件数。"""
    w = window("10000008780\n10000000002\n10000000003\n")
    _seed_cache(w, price="¥138")
    _seed_cache(w, price="¥99", cluster_id="10000000003")
    w.LoadWatchlist(w.watchlist_path)

    _start_fetch_new(w, monkeypatch)
    w.OnResultReady(1, result_ok(price="¥44"))
    w.OnPollFinished()

    _assert_subtitle(w.summary_dialog.subtitle.text(), 1)


def test_fetch_new_with_nothing_new_does_not_start_a_run(window, monkeypatch):
    """每一件都抓到过价时不启动：状态栏说一句就够了，别开一轮什么都不干的抓取。"""
    w = window("10000008780\n")
    _seed_cache(w, price="¥138")
    w.LoadWatchlist(w.watchlist_path)

    _start_fetch_new(w, monkeypatch)

    assert w.poller is None
    assert "没有新添加的商品" in w.progress_label.text()
    assert w.table.item(0, app_module.COL_PRICE).text() == "¥138"  # 价格没动


# ---------------- 快捷键 ----------------


def _record_pollers(monkeypatch):
    """把 PollerThread 换成记账版假线程，返回建出来的实例列表。"""
    made = []

    class RecordingPoller(FakePoller):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(app_module, "PollerThread", RecordingPoller)
    return made


def _press_f5(w, qapp, on=None):
    """真按一下 F5（走 Qt 的快捷键分发，不是直接调槽）。"""
    w.show()
    if on is not None:
        on.setFocus()
    qapp.processEvents()
    QTest.keyClick(on or w, Qt.Key_F5)
    qapp.processEvents()


def test_f5_starts_a_fetch_even_when_the_table_has_focus(window, monkeypatch, qapp):
    """F5 等价于点「开始抓取」。光标平时就在表格里，按键先到表格，
    所以快捷键得挂在窗口上——挂在按钮上这一下根本收不到。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)

    _press_f5(w, qapp, on=w.table)

    assert len(made) == 1
    # 抓取真起来了：价格先被清成「--」，好一眼看出刷到哪一行
    assert w.table.item(0, app_module.COL_PRICE).text() == app_module.CLEARED_TEXT


def test_f5_does_not_start_a_second_run_while_polling(window, monkeypatch, qapp):
    """抓取中按 F5 不该起重入的第二轮：清单管理类按钮这时是灰的，
    快捷键照按钮的开关走，一样没反应。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)

    _press_f5(w, qapp)
    assert len(made) == 1

    _press_f5(w, qapp)  # 这一轮还在跑（假线程不会自己结束）
    assert len(made) == 1


def test_fetch_shortcut_matches_the_advertised_key(window):
    """提示里写的键和真正绑上的键是同一个：两边各写一份最容易改漏一边。"""
    w = window()
    assert w.shortcut_fetch.key() == QKeySequence(app_module.FETCH_SHORTCUT)
    assert w.shortcut_fetch.context() == Qt.WindowShortcut
    assert app_module.FETCH_SHORTCUT in w.btn_fetch.toolTip()


# ---------------- 按钮状态 ----------------


def test_set_busy_toggles_buttons(window):
    """抓取中清单管理类按钮置灰、暂停/停止放开；回到空闲时反过来并复位文案。"""
    w = window()
    w.SetBusy(True)
    assert not w.btn_add.isEnabled()
    assert not w.btn_delete.isEnabled()
    assert not w.btn_refresh_list.isEnabled()
    assert not w.btn_fetch.isEnabled()
    assert not w.btn_fetch_new.isEnabled()
    assert not w.shortcut_fetch.isEnabled()  # F5 跟着「开始抓取」一起开关
    assert w.btn_pause.isEnabled() and w.btn_stop.isEnabled()

    w.btn_pause.setText(app_module.RESUME_TEXT)
    w.SetBusy(False)
    assert w.btn_add.isEnabled() and w.btn_fetch.isEnabled()
    assert w.shortcut_fetch.isEnabled()
    assert not w.btn_pause.isEnabled() and not w.btn_stop.isEnabled()
    assert w.btn_pause.text() == app_module.PAUSE_TEXT


def test_toggle_pause_swaps_button_text(window):
    """暂停/继续：按钮文案与状态栏都要跟着状态走。"""
    w = window()
    w.poller = FakePoller()

    w.OnTogglePause()
    assert w.poller.is_paused() is True
    assert w.btn_pause.text() == app_module.RESUME_TEXT
    assert "已暂停" in w.progress_label.text()

    w.OnTogglePause()
    assert w.poller.is_paused() is False
    assert w.btn_pause.text() == app_module.PAUSE_TEXT
    assert w.progress_label.text() == "继续抓取…"


def test_toggle_pause_ignored_when_not_polling(window):
    """没在抓取时点暂停应当什么都不做。"""
    w = window()
    w.poller = FakePoller(running=False)
    w.OnTogglePause()
    assert w.btn_pause.text() == app_module.PAUSE_TEXT
    assert w.progress_label.text() == "就绪"


def test_stop_fetch_marks_state_and_disables_buttons(window):
    """停止抓取：置停止标记、停掉线程、暂停/停止按钮一起置灰。"""
    w = window()
    w.poller = FakePoller()
    w.SetBusy(True)

    w.OnStopFetch()
    assert w.poller_stopped is True
    assert w.poller.stopped is True
    assert not w.btn_pause.isEnabled()
    assert not w.btn_stop.isEnabled()
    assert w.progress_label.text() == "正在停止…"


def test_stop_fetch_ignored_when_not_polling(window):
    """空闲时点停止不应改动状态。"""
    w = window()
    w.poller = FakePoller(running=False)
    w.OnStopFetch()
    assert w.poller_stopped is False
    assert w.poller.stopped is False


def test_poll_finished_after_stop(window):
    """停止后的收尾：提示结果保留，按钮回到空闲态，且不写回清单。"""
    w = window()
    w.SetBusy(True)
    w.poller_stopped = True
    w.names_learned = True

    w.OnPollFinished()
    assert w.progress_label.text() == "已停止抓取，已抓到的结果保留"
    assert w.btn_fetch.isEnabled()


def test_poll_finished_writes_names_back(window, data_files):
    """正常收尾且学到新名字时，顺手把清单刷新一次。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(name="学到的新名字"))
    w.names_learned = True
    w.SetBusy(True)

    w.OnPollFinished()
    assert "写回" in w.progress_label.text()
    content = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    assert "10000008780 | 学到的新名字" in content


def test_poll_finished_without_new_names(window, data_files):
    """没学到新名字就不动清单，只报完成。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    before = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    w.names_learned = False
    w.poller_stopped = False
    w.SetBusy(True)

    w.OnPollFinished()
    assert w.progress_label.text() == "完成"
    assert (data_files / "watchlist.txt").read_text(encoding="utf-8") == before


# ---------------- 抓取总结 ----------------


def _wait_run(w, wait_until):
    """等这一轮抓取跑完，返回是否等到了。

    不能等 IsPolling()：OnFetchPrices 里线程要先 start()，那一下 isRunning()
    还是 False，等它等于白等（抓取根本还没跑起来）。「开始抓取」按钮放开才是
    收尾干完了（见 SetBusy），和另一个抓取用例同一个口径。
    """
    return wait_until(lambda: w.btn_fetch.isEnabled(), timeout=10)


def test_full_run_pops_a_summary_of_the_changes(window, monkeypatch, wait_until):
    """跑完弹总结：先说共几条变动，再逐条列出是谁、从多少变到多少。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    _seed_cache(w, price="¥50")  # 甲：50 -> 44
    _seed_cache(w, price="¥44", cluster_id="10000000002")  # 乙：44 -> 50
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client,
        "fetch_cluster",
        _fetch_by_id(
            {
                "10000008780": raw_ok(name="甲", price="¥44"),
                "10000000002": raw_ok(name="乙", price="¥50"),
            }
        ),
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    dialog = w.summary_dialog
    assert dialog is not None and dialog.isVisible()
    assert dialog.windowTitle() == app_module.SUMMARY_TITLE
    assert dialog.headline.text() == "本次 2 项：降价 1 · 涨价 1"
    _assert_subtitle(dialog.subtitle.text(), 2)
    # 明细按清单顺序：甲在前、乙在后，各自的涨跌对得上
    detail = dialog.detail.toPlainText()
    assert detail.index("甲") < detail.index("乙")
    assert "¥50 → ¥44" in detail and "↓6" in detail
    assert "¥44 → ¥50" in detail and "↑6" in detail


def test_summary_reports_new_deals(window, monkeypatch, wait_until):
    """上一轮那三条里没出现过的成交才算新增：新挤进来的报，旧的照旧不报。

    样品的三条成交价格一样、只有时间不同，所以第一轮抓完后各条的时间得能
    对得上号——不然"认不认得出来是同一条"这件事就没验到。
    """
    w = window("10000008780 | 甲\n")
    _seed_cache(w, price="¥44")  # 先把价缓存上，首轮才不是"第一次抓到"
    w.LoadWatchlist(w.watchlist_path)
    # 首轮三条都是「8天前」，次轮最前面挤进一条 2 小时前的（旧的往后退一格）
    first = raw_ok(name="甲", price="¥44")
    second = raw_ok(name="甲", price="¥44", deal_times=["2小时前", "8天前", "8天前"])
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"10000008780": first}))
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    # 本次运行头一回抓到这件商品，没有基准可比，三条都不报（缓存里没有成交记录）
    assert "新增成交" not in w.summary_dialog.headline.text()

    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"10000008780": second}))
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog.headline.text() == "本次 1 项：新增成交 1"
    detail = w.summary_dialog.detail.toPlainText()
    assert "¥205 · 2小时前" in detail
    assert "8天前" not in detail  # 上一轮就有的那两条不算新增


def test_new_deals_survive_a_restart(window, monkeypatch, wait_until):
    """成交基准存在缓存里，隔一次重启也还在，不会把上次那几条又报一遍。"""
    # 用「N秒前」写：格子只有 1 秒宽，抓取时刻又刚好是刚刚，判起来不差分毫
    cached = [{"price": "¥205", "time": "1000000秒前"}, {"price": "¥205", "time": "1000001秒前"}]
    w = window("10000008780 | 甲\n")
    _seed_cache(w, price="¥44", deals=cached,
                deals_when=datetime.now().isoformat(timespec="seconds"))
    w.close()  # 关掉这一轮，重新开的窗口只能从缓存里认人

    # 和缓存那两条一模一样：重启后不该再报一次
    seen = raw_ok(name="甲", price="¥44", deal_times=["1000000秒前", "1000001秒前"])
    # 挤进来一条新的（1000000-21600），老的那条跟着退到第二位
    fresh = raw_ok(name="甲", price="¥44", deal_times=["978400秒前", "1000000秒前"])

    # 换个窗口：内存里什么都没有，基准只可能来自缓存
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)
    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"10000008780": seen}))
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    assert "新增成交" not in w.summary_dialog.headline.text()  # 缓存里那两条都认得出

    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"10000008780": fresh}))
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog.headline.text() == "本次 1 项：新增成交 1"
    assert "978400秒前" in w.summary_dialog.detail.toPlainText()


def test_summary_reports_prices_below_the_expected_price(window, monkeypatch, wait_until):
    """到价每轮都报：设了预期价的商品，现价一旦低于它就列出来。"""
    w = window("10000008780 | 甲\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    for item in w.rows:
        if item["entry"].cluster_id == "10000008780":
            item["entry"].expected_price = "45"  # 现价 44 低于它
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog.headline.text() == "本次 2 项：降价 1 · 低于预期价格 1"
    detail = w.summary_dialog.detail.toPlainText()
    assert app_module.TARGET_HEADING in detail
    assert "¥44" in detail and "¥45" in detail  # 现价和预期价都在，好知道差多少


def test_summary_still_pops_when_nothing_changed(window, monkeypatch, wait_until):
    """价格没变也弹一次：每轮都有个明确收尾，此时没有明细可列。"""
    w = window("10000008780 | 甲\n")
    _seed_cache(w, price="¥44")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog.headline.text() == app_module.NO_CHANGE_TEXT
    _assert_subtitle(w.summary_dialog.subtitle.text(), 1)
    assert w.summary_dialog.detail.isVisible() is False  # 别摆个空框


def test_first_fetch_is_not_counted_as_a_change(window, monkeypatch, wait_until):
    """第一次抓到价格的商品不算"变动"：没有上一次可比，报了看着像在涨价。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog.headline.text() == app_module.NO_CHANGE_TEXT


def test_sold_out_transition_reaches_the_summary(window, monkeypatch, wait_until):
    """售罄状态变了也是变动：该报的报，但不拿售罄价跟之前的价格算涨跌。"""
    w = window("10000008780 | 甲\n")
    _seed_cache(w, price="¥44")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client,
        "fetch_cluster",
        # 售罄响应里 firstPrice 装的是原价（见 parser 的说明）
        _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥138", sold_out=True)}),
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog.headline.text() == "本次 1 项：新售罄 1"
    detail = w.summary_dialog.detail.toPlainText()
    assert "已售罄" in detail
    assert "¥44" in detail  # 此前现价留着，好知道它是从多少涨到售罄的
    assert "↓" not in detail and "↑" not in detail


def test_summary_mentions_failed_queries(window, monkeypatch, wait_until):
    """有条目没抓到时要说一声：那几件这次看不出变动，不然"没变动"像在撒谎。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    _seed_cache(w, price="¥50")  # 甲：50 -> 44
    _seed_cache(w, price="¥44", cluster_id="10000000002")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client,
        "fetch_cluster",
        _fetch_by_id(
            {
                "10000008780": raw_ok(name="甲", price="¥44"),
                "10000000002": client.ApiError("查询失败"),
            }
        ),
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog.headline.text() == "本次 1 项：降价 1"
    _assert_subtitle(w.summary_dialog.subtitle.text(), 2, failures=1)


def test_failed_items_get_one_more_pass_at_the_end_of_the_round(window, monkeypatch):
    """跑完一轮，失败的那几件自动补抓一遍——只抓它们，其余的重抓纯属白跑。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)

    w.OnFetchPrices()
    w.OnResultReady(0, result_ok(name="甲", price="¥44"))
    w.OnResultReady(1, result_fail("查询失败"))
    w.OnPollFinished()

    assert len(made) == 2  # 补抓起了一个新线程
    assert [row for row, _ in made[1].tasks] == [1]  # 只有失败那行
    assert "补抓失败的商品" in w.progress_label.text()
    # 补抓还没跑完，这一轮就没收尾：按钮还是灰的，暂停/停止对着新线程照样管用
    assert not w.btn_fetch.isEnabled()

    # 补抓把这件捞了回来：总结里不该再提"查询失败"
    w.OnResultReady(1, result_ok(name="乙", price="¥50"))
    w.OnPollFinished()

    assert len(made) == 2  # 只补一轮
    assert w.run_failures == 0
    assert w.btn_fetch.isEnabled()  # 这回落定了
    _assert_subtitle(w.summary_dialog.subtitle.text(), 2)


def test_items_still_failing_after_the_retry_are_counted(window, monkeypatch):
    """补抓仍失败的那几件才算失败：总结还是照实说「其中 N 件查询失败」。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)

    w.OnFetchPrices()
    w.OnResultReady(0, result_fail("查询失败"))
    w.OnPollFinished()          # 起补抓
    w.OnResultReady(0, result_fail("还是失败"))
    w.OnPollFinished()          # 补抓也跑完了

    assert len(made) == 2  # 补完还失败就是真抓不到，不再来第三轮
    assert w.run_failures == 1
    # 报的是最后一次的原因，第二行仍是 clusterID
    assert w.table.item(0, app_module.COL_NAME).toolTip() == "还是失败\n10000008780"
    _assert_subtitle(w.summary_dialog.subtitle.text(), 1, failures=1)


def test_a_stopped_round_does_not_retry_failed_items(window, monkeypatch):
    """中途「停止抓取」的那轮不补抓：用户要的就是停下，补抓等于把他刚停的那轮又跑起来。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)

    w.OnFetchPrices()
    w.OnResultReady(0, result_fail("查询失败"))
    w.OnStopFetch()
    w.OnPollFinished()

    assert len(made) == 1
    assert "已停止抓取" in w.progress_label.text()


def test_summary_reports_the_elapsed_time(window):
    """总结里报这一轮花了多久：起点摆在 21 秒前，就该说「用时 21 秒」。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.run_total = 1
    w.run_started_at = time.monotonic() - 21.4

    w.OnPollFinished()

    assert w.summary_dialog.subtitle.text() == "本次共抓取 1 件商品，用时 21 秒"


def test_paused_time_is_left_out_of_the_elapsed(window):
    """暂停的那段不算进用时：暂停是用户自己按的，算进去像是抓取慢。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.run_total = 1
    w.run_started_at = time.monotonic() - 100
    w.run_paused_seconds = 80  # 中间暂停过 80 秒

    w.OnPollFinished()

    assert w.summary_dialog.subtitle.text() == "本次共抓取 1 件商品，用时 20 秒"


def test_toggle_pause_accumulates_the_idle_time(window):
    """暂停/继续得把暂停时长攒下来，收尾时用时才刨得掉（见 RunElapsed）。"""
    w = window()
    w.poller = FakePoller()
    w.run_paused_seconds = 0.0
    w.run_paused_at = None

    w.OnTogglePause()
    assert w.run_paused_at is not None  # 暂停中：起点先记下
    time.sleep(0.05)
    w.OnTogglePause()

    assert w.run_paused_at is None  # 继续了，这段已经结账
    assert w.run_paused_seconds >= 0.05


def test_stopped_run_shows_no_summary(window):
    """中途「停止抓取」不弹总结：那轮只抓了一半，拿半份数据当总结会误导人。"""
    w = window("10000008780\n")
    w.poller_stopped = True
    w.SetBusy(True)

    w.OnPollFinished()

    assert w.summary_dialog is None


def test_next_summary_closes_the_previous_one(window):
    """连抓两轮：上一份总结还开着就先关掉，别一窗一窗地往上堆。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    w.ShowSummary()
    first = w.summary_dialog
    w.ShowSummary()

    assert w.summary_dialog is not first
    assert first.isVisible() is False


def test_summary_keeps_its_colors_when_the_theme_toggles(window):
    """总结窗口不在表格的重画范围内，切主题时得单独叫它重画一遍。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.ApplyTheme(False)
    w.run_changes = [
        {"kind": "down", "name": "甲", "old_price": "¥50", "new_price": "¥44",
         "delta": "↓6", "change": -6}
    ]
    w.ShowSummary()
    assert theme.PRICE_DOWN_COLOR_LIGHT in w.summary_dialog.detail.toHtml().lower()

    w.SwitchTheme(not w.dark)

    assert w.dark is True
    assert theme.PRICE_DOWN_COLOR_DARK in w.summary_dialog.detail.toHtml().lower()


# ---------------- 查看上次总结 ----------------


def test_last_summary_button_disabled_before_first_run(window):
    """还没跑过任何一轮时，按钮是灰的，点了也不弹。"""
    w = window("10000008780\n")

    assert not w.btn_last_summary.isEnabled()
    w.btn_last_summary.click()  # 不该弹、也不该崩

    assert w.summary_dialog is None


def test_closed_summary_can_be_opened_again(window, monkeypatch, wait_until):
    """跑完一轮 -> 按钮点亮 -> 关掉窗口 -> 按回来还是同一份内容。"""
    w = window("10000008780 | 甲\n")
    _seed_cache(w, price="¥50")  # 甲：50 -> 44
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.btn_last_summary.isEnabled()
    snapshot = w.last_summary
    w.summary_dialog.close()
    assert w.summary_dialog is not None  # 只是 close，不是 deleteLater

    w.btn_last_summary.click()  # 等价于 OnShowLastSummary

    assert w.last_summary is snapshot  # 快照没被这一按覆盖
    assert w.summary_dialog is not None
    assert w.summary_dialog.headline.text() == "本次 1 项：降价 1"


def test_stopped_run_keeps_the_last_summary(window, monkeypatch, wait_until):
    """中途「停止抓取」那一轮不录快照：上一轮看过的那份还在，按回去看到的是它。"""
    w = window("10000008780 | 甲\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    saved = w.last_summary

    # 第二轮抓到一半按了「停止抓取」：收尾照走，只是不弹总结、也不录快照。
    # 这一轮真的抓到过一条涨价——免得断言其实是在验「什么都没发生」
    w.run_changes = [
        {"kind": "up", "name": "甲", "old_price": "¥44", "new_price": "¥50",
         "delta": "↑6", "change": 6}
    ]
    w.poller_stopped = True
    w.SetBusy(True)

    w.OnPollFinished()

    assert w.last_summary is saved
    w.OnShowLastSummary()
    assert w.summary_dialog.headline.text() == "本次 1 项：降价 1"  # 不是那一轮的「涨价」


def test_last_summary_button_does_not_widen_the_window(window):
    """按钮加在顶部信息栏，不该把窗口的最小宽度顶上去（同 updated_label 那条规矩）。

    不写死像素，只比「有按钮」和「没按钮」的差：信息栏里本来就有那段 Stretch 接着它，
    所以两下算出来的最小宽度该是一样的；挤不下时多出来的那截会落到最小宽度上，
    这台机器上过不了的东西在别人那儿更过不了。
    """
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    with_button = w.minimumSizeHint().width()

    w.btn_last_summary.setVisible(False)
    without_button = w.minimumSizeHint().width()

    assert with_button == without_button


# ---------------- 累积确认 ----------------
#
# 报告里多出来的第四块：自上次确认以来攒下的变化（见 app.BuildAckSummary）。
# 基准是 ack_* 那几列，用户不点「确认」就不动，所以攒的内容跨轮、跨重启都在。


def _row(price=None, sold_out=0, ack=None, deals=None, ack_deals=None, ack_at=CACHED_AT,
         ack_deals_at=None, deals_at=None):
    """一条缓存记录（只摆判定用到的那几格）。

    ack 给确认基线那组的现价 (price_text, sold_out)，跟 store 里那两格同名同义；
    ack 为 None 表示还没确认过（新商品、或老库补列留下的空基线）。

    ack_deals_at 是基线里那份成交快照**抓回来**的时刻（store 的
    ack_deals_updated_at）；不给就跟 ack_at 一致，等价于"确认时顺手抓的"。
    deals_at 是当前这组成交抓回来的时刻（store 的 deals_updated_at）；不给也跟
    ack_at 一致。判"两轮之间过了多久"靠它与 ack_deals_at 相减，所以当前成交比确认
    新一轮时得单独给（见 test_ack_new_deals_stays_quiet_when_the_user_confirms_late）。
    """
    record = {
        "price_text": price,
        "sold_out": sold_out,
        "deals_json": json.dumps(deals) if deals is not None else None,
        "deals_updated_at": deals_at if deals_at else ack_at,
    }
    ack_price, ack_sold_out = ack if ack else (None, 0)
    record["ack_price_text"] = ack_price
    record["ack_price_value"] = parser.price_number(ack_price)
    record["ack_sold_out"] = ack_sold_out
    record["ack_deals_json"] = json.dumps(ack_deals) if ack_deals is not None else None
    record["ack_deals_updated_at"] = ack_deals_at if ack_deals_at else ack_at
    record["ack_at"] = ack_at if ack else None
    return record


@pytest.mark.parametrize(
    "ack, current, kind",
    [
        (("¥50", 0), ("¥44", 0), "down"),     # 确认之后降了
        (("¥44", 0), ("¥50", 0), "up"),       # 涨了
        (("¥44", 0), ("¥44", 0), None),       # 没动
        (("¥44", 0), ("¥44", 1), "sold_out"), # 售罄了：价格不比，状态单独报
        (("¥44", 1), ("¥44", 0), "on_sale"),  # 又上架了
        (("¥44", 1), ("¥38", 1), None),       # 两边都售罄：那格的"现价"是原价，不比
        (("¥44", 0), ("面议", 0), None),      # 认不出数字就不比
        (("¥44", 0), (None, 0), None),        # 这次没抓到价格
        (None, ("¥44", 0), None),             # 确认时没抓到价格：没有基准可比
    ],
)
def test_ack_change(ack, current, kind):
    """累积的价格变动跟本轮同一套判据，只是基准换成"上次确认那一刻"。"""
    change = app_module.ack_change(_row(current[0], current[1], ack=ack))

    if kind is None:
        assert change is None
        return
    assert change["kind"] == kind
    if kind in ("down", "up"):
        assert (change["old_price"], change["new_price"]) == (ack[0], current[0])


def test_ack_new_deals_uses_the_confirmation_as_the_baseline():
    """成交也拿确认那一刻当基准：确认之后才挤进来的那条才算新增。"""
    at = datetime.now().isoformat(timespec="seconds")
    baseline = [{"price": "¥205", "time": "1000000秒前"}]
    current = [{"price": "¥205", "time": "978400秒前"}, {"price": "¥205", "time": "1000000秒前"}]

    fresh = app_module.ack_new_deals(
        _row("¥44", ack=("¥44", 0), deals=current, ack_deals=baseline, ack_at=at)
    )

    assert [deal["time"] for deal in fresh] == ["978400秒前"]


def test_ack_new_deals_stays_quiet_when_the_user_confirms_late():
    """回归：确认得晚，也不能让已读的成交在下一轮又冒出来。

    成交快照的锚点是**抓回来**的时刻，不是用户点确认的时刻。这里快照抓回来 40 分钟
    之后才点确认、又过 30 分钟再抓一轮：那 40 分钟要是漏算，老成交会被当成"变年轻了"
    重新报成新增——就是「已读后下一次抓取还包含这次成交」那个 bug。
    """
    now = datetime.now()

    def stamp(seconds):
        return (now - timedelta(seconds=seconds)).isoformat(timespec="seconds")

    record = _row(
        "¥44",
        ack=("¥44", 0),
        # 现在这轮：同一条成交已经 40 分钟前
        deals=[{"price": "¥44", "time": "40分钟前"}],
        # 确认时快照里它是「刚刚」，那份快照是 40 分钟前抓的；用户 30 分钟前才点确认
        ack_deals=[{"price": "¥44", "time": "刚刚"}],
        ack_at=stamp(1800),
        ack_deals_at=stamp(2400),
        deals_at=stamp(0),  # 现在这一轮，同一条成交已经 40 分钟前
    )

    assert app_module.ack_new_deals(record) == []


def test_ack_new_deals_stays_quiet_when_the_snapshot_has_been_sitting_for_a_while():
    """回归：确认时基线跟当前是同一份快照，放多久都不该冒出「新增成交」。

    现场：抓完 5 分钟后点确认，「未确认 8 项变化」一直清不掉。根因是 elapsed 拿
    "基线抓回来到现在"算，把当前这份也当成了刚抓的——可它其实也放了 5 分钟，
    这段时间被重复加了一遍，「27分钟前」那条就落不进原来的年龄格了。两份快照
    一个字节都不差，elapsed 本来就该是 0（见 app.ack_new_deals）。
    """
    now = datetime.now()
    fetched = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    deals = [{"price": "¥21", "time": "27分钟前"}]

    record = _row(
        "¥24",
        ack=("¥24", 0),
        deals=deals,
        ack_deals=deals,
        ack_at=now.isoformat(timespec="seconds"),
        ack_deals_at=fetched,
        deals_at=fetched,
    )

    assert app_module.ack_new_deals(record) == []


def test_ack_new_deals_falls_back_to_ack_at_for_old_caches():
    """老缓存没有 ack_deals_updated_at：退回用确认时刻，行为跟升级前一样，别崩也别乱报。"""
    at = datetime.now().isoformat(timespec="seconds")
    record = _row(
        "¥44", ack=("¥44", 0),
        deals=[{"price": "¥205", "time": "1小时前"}],
        ack_deals=[{"price": "¥205", "time": "1小时前"}], ack_at=at,
    )
    record.pop("ack_deals_updated_at")  # 升级前写下的基线

    assert app_module.ack_new_deals(record) == []


def test_ack_new_deals_without_a_moment_reports_nothing():
    """确认时刻认不出来就没有"隔了多久"（老库补列的空值也走这条）：宁可不报。"""
    record = _row(
        "¥44", deals=[{"price": "¥205", "time": "刚刚"}],
        ack=("¥44", 0), ack_deals=[{"price": "¥205", "time": "刚刚"}], ack_at="上周三",
    )

    assert app_module.ack_new_deals(record) == []


def test_ack_new_deals_without_a_confirmed_baseline_reports_nothing():
    """确认时压根没记过成交：没有基准可比，宁可不报。"""
    record = _row("¥44", deals=[{"price": "¥205", "time": "刚刚"}], ack=None)

    assert app_module.ack_new_deals(record) == []


@pytest.mark.parametrize(
    "ack, current, expected, reached",
    [
        (("¥50", 0), ("¥44", 0), "45", True),   # 确认时没到，现在到了：刚跌破
        (("¥44", 0), ("¥44", 0), "45", False),  # 确认时就低了，不是这一轮才跌破的
        (("¥50", 0), ("¥50", 0), "45", False),  # 现在也没到
        (("¥50", 1), ("¥44", 0), "45", True),   # 确认时售罄（不比），现在到价了
        (("¥50", 0), ("¥44", 1), "45", False),  # 现在售罄：那格的"现价"是原价
        (("面议", 0), ("¥44", 0), "45", True),  # 确认时认不出数字：也算"刚跌破"，别漏报
        (("¥50", 0), ("面议", 0), "45", False), # 现在认不出数字
        (None, ("¥44", 0), "45", True),         # 首次观察没抓到确认价：同样别漏报
        (("¥44", 0), ("¥44", 0), "", False),    # 没设预期价
    ],
)
def test_ack_reached_only_reports_the_fresh_break(ack, current, expected, reached):
    """到价判定：只在"确认时没到、现在到了"那一刻报，跟通知那边同一条边沿规则。"""
    entry = links.LinkEntry("10000008780", "甲", expected)

    assert app_module.ack_reached(entry, _row(current[0], current[1], ack=ack)) is reached


def test_first_round_only_records_the_baseline(window, monkeypatch, wait_until):
    """第一轮只是记基线：那件商品第一次被抓到，没有"之前"可比，累积是空的。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥50")})
    )

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    dialog = w.summary_dialog
    assert dialog.ack is None                 # 第四块没内容就不摆
    assert app_module.ACK_HEADING not in dialog.detail.toPlainText()
    assert w.ack_label.text() == app_module.ACK_NONE_TEXT
    assert w.rows[0]["record"]["ack_price_text"] == "¥50"  # 基线记下了


def test_second_round_accumulates_against_the_recorded_baseline(window, monkeypatch, wait_until):
    """第二轮就报"相对第一次抓到的变化"，且这条一直攒着——用户不确认就不清。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥50")})
    )
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    assert w.summary_dialog.ack is None

    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    dialog = w.summary_dialog
    assert dialog.ack["count"] == 1
    assert dialog.ack["since"] is None  # 还没确认过，不假装有个起点
    assert w.ack_label.text() == app_module.ACK_COUNT_TEXT.format(count=1)
    tail = dialog.detail.toPlainText().split(app_module.ACK_HEADING)[-1]
    assert "甲" in tail and "¥50 → ¥44" in tail and "↓6" in tail


def test_unconfirmed_change_stays_in_the_block_across_rounds(window, monkeypatch, wait_until):
    """跨几轮都一样：基线不动，上一轮的内容自然还挂着，不需要任何合并逻辑。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)
    first = raw_ok(name="甲", price="¥50")
    later = raw_ok(name="甲", price="¥44")

    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"10000008780": first}))
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"10000008780": later}))
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    assert w.summary_dialog.ack["count"] == 1

    # 第三轮价格也没再动、成交还是那几条：但因为没人确认，这条依然在块里
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    assert w.summary_dialog.ack["count"] == 1
    assert w.ack_label.text() == app_module.ACK_COUNT_TEXT.format(count=1)


def test_accumulated_block_collects_the_new_deals_too(window, monkeypatch, wait_until):
    """成交也一起攒：第四块里该有两个栏目，价格那条和成交那条各算一项。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)
    first = raw_ok(name="甲", price="¥50", deal_times=["8天前", "8天前", "8天前"])
    later = raw_ok(name="甲", price="¥44", deal_times=["2小时前", "8天前", "8天前"])

    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"10000008780": first}))
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"10000008780": later}))
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    tail = w.summary_dialog.detail.toPlainText().split(app_module.ACK_HEADING)[-1]
    assert w.summary_dialog.ack["count"] == 2  # 降价 1 + 新增成交 1
    assert app_module.CHANGES_HEADING in tail and "¥50 → ¥44" in tail
    assert app_module.DEALS_HEADING in tail and "2小时前" in tail


def test_confirming_clears_the_block_and_flips_the_label(window, monkeypatch, wait_until):
    """点「确认（标记已读）」：基线刷成当前、块清掉、窗口留着，顶部换成「已确认」。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥50")})
    )
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    assert w.summary_dialog.ack["count"] == 1

    dialog = w.summary_dialog
    dialog.btn_ack.click()

    assert dialog.isVisible()  # 确认是动作按钮，不关窗
    assert dialog.ack is None
    assert app_module.ACK_HEADING not in dialog.detail.toPlainText()
    assert "¥44 → ¥50" in dialog.detail.toPlainText()  # 本轮明细还在
    assert w.ack_label.text() == f"{app_module.ACK_DONE_PREFIX} · 1 秒前"
    assert w.store.get_setting(store.ACK_AT_SETTING)  # 全局时刻落库了
    # 成交快照的锚点跟着"抓回来的时刻"走，不是确认时刻（见 ack_new_deals）
    row = w.store.get_item("10000008780")
    assert row["ack_deals_updated_at"] == row["deals_updated_at"]


def test_recent_deals_do_not_resurface_just_because_the_snapshot_is_old(window):
    """回归：抓完放几分钟再看，同一批成交不许变成「未确认」。

    现场：抓完 5 分钟才点确认，顶部那句「未确认 8 项变化」怎么都清不掉。这批成交
    在确认基线里已经有了，只是当前快照也放了几分钟——拿"基线抓回来到现在"当两轮
    间隔，把这段时间重复算了一遍，重算后的年龄格就对不上了（见 ack_new_deals）。
    """
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥24", avg="¥30", deals=1, deal_times=["27分钟前"]))
    fetched = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="seconds")
    w.store.conn.execute(
        "UPDATE items SET deals_updated_at = ?, ack_deals_updated_at = ? "
        "WHERE cluster_id = ?",
        (fetched, fetched, "10000008780"),
    )
    w.store.conn.commit()
    w.rows[0]["record"] = w.store.get_item("10000008780")

    w.UpdateAckLabel()
    assert w.ack_label.text() == app_module.ACK_NONE_TEXT  # 基线里本来就有这条

    w.OnAcknowledge()
    assert w.ack_label.text().startswith(app_module.ACK_DONE_PREFIX)


def test_confirmation_survives_a_restart(window, monkeypatch, wait_until):
    """确认状态跟基线都在缓存里：关掉再开，那句话和"已确认"的起点都还在。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥50")})
    )
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)
    w.OnAcknowledge()
    w.close()

    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)

    assert w.BuildAckSummary() is None
    assert w.ack_label.text().startswith(app_module.ACK_DONE_PREFIX)

    # 重启之后又降了：报的正是"相对确认那一刻"的这条，说明基线没被重启抹掉
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog.ack["count"] == 1


def test_confirming_does_not_change_the_notification_judgment(window):
    """回归：确认只刷 ack_*，企业微信推送那边仍走上一轮（previous）。

    确认之后涨上去再跌下来，通知按"上一轮 ¥66 → 这一轮 ¥50"判降价；要是误拿
    确认基线（¥44）当基准，这轮就会看成"涨回 50"，该推的就不推了。
    """
    w = window(
        "10000008780 | 甲 | *\n",
        config_toml=_notify_toml(notify_on_favorite_drop="true"),
    )
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥44"))
    w.OnAcknowledge()
    w.notify_queue.clear()

    w.OnResultReady(0, _fetched("¥66"))  # 涨上去：不推
    assert w.notify_queue == []

    w.OnResultReady(0, _fetched("¥50"))  # 相对上一轮是降价

    assert _queue_names(w) == ["甲 | 降价 ↓16"]
    assert w.ack_label.text() == app_module.ACK_COUNT_TEXT.format(count=1)  # 累积各算各的


def test_acknowledge_button_is_greyed_while_polling(window):
    """抓取中不给确认：基线正被这一轮的写入推着走，这时候清零会把中间的变化吞掉。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.ShowSummary()
    assert w.summary_dialog.btn_ack.isEnabled()

    w.SetBusy(True)
    assert not w.summary_dialog.btn_ack.isEnabled()

    w.SetBusy(False)
    assert w.summary_dialog.btn_ack.isEnabled()


def test_summary_opened_while_polling_has_the_button_greyed(window):
    """抓取中弹出来的总结窗口同样不给确认——按钮从打开那一刻就该是灰的。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.poller = FakePoller()

    w.ShowSummary()

    assert not w.summary_dialog.btn_ack.isEnabled()


def test_acknowledge_is_refused_while_polling(window):
    """就算按钮被绕过去（快捷键之类），抓取中的确认也一律不受理。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.poller = FakePoller()

    w.OnAcknowledge()

    assert w.store.get_setting(store.ACK_AT_SETTING) is None


def test_ack_label_uses_the_muted_colour(window):
    """次要信息，跟「原价」那格同一个弱化色，别跟按钮抢眼。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    for dark in (False, True):
        w.ApplyTheme(dark)
        assert theme.muted_color(dark).name() in w.ack_label.styleSheet()


def test_ack_block_follows_the_theme_too(window):
    """切主题时第四块跟着重画：它在 SetDark 里跟另外三块一起拼进同一份 HTML。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.ApplyTheme(False)
    w.ShowSummary()
    w.summary_dialog.SetAck(
        {
            "changes": [
                {"kind": "down", "name": "甲", "old_price": "¥50", "new_price": "¥44",
                 "delta": "↓6", "change": -6}
            ],
            "deals": [],
            "targets": [],
            "since": "2026-10-11 09:15:00",
            "count": 1,
        }
    )
    assert theme.PRICE_DOWN_COLOR_LIGHT in w.summary_dialog.detail.toHtml().lower()

    w.SwitchTheme(not w.dark)

    assert w.dark is True
    assert theme.PRICE_DOWN_COLOR_DARK in w.summary_dialog.detail.toHtml().lower()


def test_ack_label_does_not_widen_the_window(window):
    """那句累积提示加在顶部信息栏，不该把窗口的最小宽度顶上去（同 updated_label 那条规矩）。

    要拿它最长的样子试：「未确认 99 项变化」比默认那句「尚未确认」长得多——
    挤不下时多出来的那截会落到最小宽度上，所以比"有提示"和"没提示"的差。
    """
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.ack_label.setText(app_module.ACK_COUNT_TEXT.format(count=99))
    with_label = w.minimumSizeHint().width()

    w.ack_label.setVisible(False)
    without_label = w.minimumSizeHint().width()

    assert with_label == without_label


# ---------------- 自动抓取 ----------------
#
# 定时器是单次触发的，每轮收尾重挂（见 ScheduleAutoPoll）。所以用例都不等真定时器
# 到期——到期时刻记在 auto_poll_due 上，用例把它摆成「已经到点」再自己调
# OnAutoPoll，跑完再断言定时器有没有被重新挂上。


def _auto_toml(**overrides):
    """自动抓取的 config.toml 内容，默认开着、范围全部、不弹总结。"""
    values = {
        "auto_poll_enabled": "true",
        "auto_poll_interval_minutes": "30",
        "auto_poll_wake_seconds": "60",
        "auto_poll_scope": '"all"',
        "auto_poll_show_summary": "false",
    }
    values.update(overrides)
    return "".join(f"{k} = {v}\n" for k, v in values.items())


def _row_ids(tasks):
    """[(行号, LinkEntry)] 里的 clusterId 列表，断言抓了哪几件用。"""
    return [entry.cluster_id for _, entry in tasks]


def _due_now(w):
    """把「这一拍已经到期」摆出来：定时器停掉（到期的单次定时器就是停着的），
    两个钟的到期时刻都挪到过去一秒。"""
    w.auto_poll_timer.stop()
    w.auto_poll_due = time.monotonic() - 1
    w.auto_poll_due_wall = time.time() - 1


def _due_in(w):
    """距下一拍还有多少秒：两个钟取早的那个（跟 ArmAutoPollTimer 一个口径）。"""
    return min(w.auto_poll_due - time.monotonic(),
               w.auto_poll_due_wall - time.time())


def test_auto_poll_tasks_scope_all(window):
    """范围「全部」：清单里每一件都抓。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n", config_toml=_auto_toml())
    w.LoadWatchlist(w.watchlist_path)
    assert _row_ids(w.AutoPollTasks()) == ["10000008780", "10000000002"]


def test_auto_poll_tasks_scope_favorite(window):
    """范围「收藏」：只抓行尾带 * 的那几件。"""
    w = window(
        "10000008780 | 甲\n10000000002 | 乙 | *\n10000000003 | 丙 | 50 | *\n",
        config_toml=_auto_toml(auto_poll_scope='"favorite"'),
    )
    w.LoadWatchlist(w.watchlist_path)
    assert _row_ids(w.AutoPollTasks()) == ["10000000002", "10000000003"]


def test_auto_poll_tasks_scope_sold_out(window):
    """范围「售罄」：只抓缓存里记着已售罄的那几件。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n", config_toml=_auto_toml(
        auto_poll_scope='"sold_out"',
    ))
    _seed_cache(w, sold_out=True)  # 甲售罄
    _seed_cache(w, cluster_id="10000000002", sold_out=False)  # 乙在卖
    w.LoadWatchlist(w.watchlist_path)
    assert _row_ids(w.AutoPollTasks()) == ["10000008780"]


def test_auto_poll_tasks_sold_out_needs_a_past_fetch(window):
    """刚加进来还没抓过的商品不算售罄——不然「仅售罄」会把它一起捞进来。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml(
        auto_poll_scope='"sold_out"',
    ))
    w.LoadWatchlist(w.watchlist_path)
    assert w.AutoPollTasks() == []


def _iso_ago(**kwargs):
    """now 往前推一段，返回缓存里那种 ISO 时刻串。"""
    return (datetime.now() - timedelta(**kwargs)).isoformat(timespec="seconds")


def test_auto_poll_downgrades_sold_out_without_recent_deals(window):
    """售罄且近期没成交的商品降档：没到降档间隔就不抓，其余商品照抓。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n", config_toml=_auto_toml())
    when = _iso_ago(hours=12)  # 普通间隔 30 分钟早过了，但降档间隔 24 小时还没到
    _seed_cache(w, sold_out=True, when=when, fetched_when=when)  # 甲：售罄、无成交
    _seed_cache(
        w, cluster_id="10000000002", sold_out=False, when=when, fetched_when=when
    )  # 乙：在售
    w.LoadWatchlist(w.watchlist_path)

    assert _row_ids(w.AutoPollTasks()) == ["10000000002"]


@pytest.mark.parametrize("age_days, expected", [(0.5, []), (2, ["10000008780"])])
def test_auto_poll_downgraded_item_catches_up_after_interval(
    window, age_days, expected
):
    """降档商品到降档间隔了就照常抓，不要求它永远不抓。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    when = _iso_ago(days=age_days)
    _seed_cache(w, sold_out=True, when=when, fetched_when=when)
    w.LoadWatchlist(w.watchlist_path)

    assert _row_ids(w.AutoPollTasks()) == expected


def test_auto_poll_downgrade_respects_recent_deals(window):
    """售罄但有近期成交的商品不降档；成交都很老（或一条没有）才降档。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n", config_toml=_auto_toml())
    when = _iso_ago(hours=12)
    recent = [{"price": "¥10", "time": "1天前"}]
    stale = [{"price": "¥10", "time": "10天前"}]
    _seed_cache(
        w, sold_out=True, when=when, fetched_when=when,
        deals=recent, deals_when=when,
    )  # 甲：近期有成交 -> 不降档
    _seed_cache(
        w, cluster_id="10000000002", sold_out=True, when=when, fetched_when=when,
        deals=stale, deals_when=when,
    )  # 乙：成交很久了 -> 降档且没到间隔 -> 跳过
    w.LoadWatchlist(w.watchlist_path)

    assert _row_ids(w.AutoPollTasks()) == ["10000008780"]


def test_auto_poll_downgrade_can_be_disabled(window):
    """关掉降档后，售罄且近期无成交的商品也照旧按普通间隔抓。"""
    w = window(
        "10000008780 | 甲\n",
        config_toml=_auto_toml(auto_poll_downgrade_enabled="false"),
    )
    when = _iso_ago(hours=12)
    _seed_cache(w, sold_out=True, when=when, fetched_when=when)
    w.LoadWatchlist(w.watchlist_path)

    assert _row_ids(w.AutoPollTasks()) == ["10000008780"]


def test_auto_poll_all_downgraded_skips_with_its_own_message(window, monkeypatch):
    """范围里的商品都在降档间隔内：跳过并说清楚，下一拍照样挂上。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    when = _iso_ago(hours=12)
    _seed_cache(w, sold_out=True, when=when, fetched_when=when)
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)
    _due_now(w)

    w.OnAutoPoll()

    assert made == []
    assert w.progress_label.text() == app_module.AUTO_POLL_DOWNGRADED_TEXT
    assert w.auto_poll_timer.isActive()


def test_auto_poll_skips_the_tick_while_polling(window, monkeypatch):
    """手动在抓时那一拍跳过，而且不重挂：下一拍由正在跑的那轮的收尾去挂。

    两边都挂的话，定时器上会挂出两拍来。
    """
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)
    w.poller = FakePoller()  # 手动那一轮还在跑
    _due_now(w)  # 这一拍已经到期

    w.OnAutoPoll()

    assert made == []  # 没有起第二轮
    assert not w.auto_poll_timer.isActive()


def test_auto_poll_with_nothing_in_scope_skips_and_reschedules(window, monkeypatch):
    """范围内没有商品：提示一句、不启动抓取，但下一拍照样得挂上。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml(
        auto_poll_scope='"favorite"',
    ))
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)
    _due_now(w)

    w.OnAutoPoll()

    assert made == []
    assert w.progress_label.text() == app_module.AUTO_POLL_EMPTY_TEXT
    assert w.auto_poll_timer.isActive()


def test_auto_poll_starts_a_fetch_of_the_scoped_rows(window, monkeypatch):
    """范围内有商品时按范围起飞，并记下这轮是自动发起的。"""
    w = window("10000008780 | 甲\n10000000002 | 乙 | *\n", config_toml=_auto_toml(
        auto_poll_scope='"favorite"',
    ))
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)
    _due_now(w)

    w.OnAutoPoll()

    assert len(made) == 1
    assert _row_ids(made[0].tasks) == ["10000000002"]
    assert w.fetch_source == "auto"


def test_auto_poll_interval_is_read_as_minutes(window):
    """间隔按分钟算。写错单位的话 30 秒一次，接口会被打爆。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    assert 1798 < _due_in(w) <= 1800  # 30 分钟
    assert w.auto_poll_timer.isActive()
    assert w.auto_poll_timer.isSingleShot()
    # 一次等待切成「核对间隔」那么短，不等满 30 分钟
    assert w.auto_poll_timer.interval() == w.AutoPollWakeMs() == 60_000


def test_auto_poll_wake_seconds_is_configurable(window):
    """核对间隔可配：它决定一次等待多长，也决定休眠后最晚多久补抓。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml(
        auto_poll_wake_seconds="120",
    ))
    assert w.AutoPollWakeMs() == 120_000
    assert w.auto_poll_timer.interval() == 120_000


def test_auto_poll_wake_is_still_capped_by_the_remaining_time(window):
    """核对间隔比剩下的时间还长时，按剩下的时间挂（间隔本来就短时不该多等）。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml(
        auto_poll_interval_minutes="0.05",  # 3 秒
        auto_poll_wake_seconds="300",
    ))
    assert w.auto_poll_timer.interval() <= 3_001
    assert w.auto_poll_timer.interval() < w.AutoPollWakeMs()


def test_auto_poll_timer_wakes_up_well_before_the_interval(window):
    """一次等待切得比间隔短：系统睡一觉醒来，定时器不会还傻等整整一个间隔。

    QTimer 的等待不把休眠那段算进去，间隔 30 分钟就真再等半小时；按
    auto_poll_wake_seconds 醒来核对一次，最多晚这么久就能发现已经到点。
    """
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    assert w.auto_poll_timer.interval() == w.AutoPollWakeMs() == 60_000
    assert w.auto_poll_timer.interval() < 30 * 60_000


def test_auto_poll_catches_up_right_after_a_sleep(window, monkeypatch):
    """睡过去的这段也算进间隔：醒来定时器一响，到点的那一拍立刻补上。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)
    w.auto_poll_timer.stop()
    # 8 小时前就该跑的那一拍
    w.auto_poll_due = time.monotonic() - 8 * 3600
    w.auto_poll_due_wall = time.time() - 8 * 3600

    w.OnAutoPoll()

    assert len(made) == 1
    assert _row_ids(made[0].tasks) == ["10000008780"]


def test_auto_poll_catches_up_when_only_the_wall_clock_saw_the_sleep(
        window, monkeypatch):
    """monotonic 不走表（有些机器休眠时它就不动）时靠墙钟兜底。

    这是「睡了一夜，醒来半小时都不抓」那个毛病的正身：QTimer 和 monotonic
    都没算睡过去的那段，只有墙钟知道已经过了 8 小时。
    """
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)
    w.auto_poll_timer.stop()
    w.auto_poll_due = time.monotonic() + 1800   # monotonic 说还没到
    w.auto_poll_due_wall = time.time() - 8 * 3600  # 墙钟说早过了

    w.OnAutoPoll()

    assert len(made) == 1


def test_auto_poll_is_not_delayed_by_a_wall_clock_that_jumped_back(
        window, monkeypatch):
    """系统时间被调回过去：还有 monotonic 撑着，不会把这一拍拖后。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)
    w.auto_poll_timer.stop()
    w.auto_poll_due = time.monotonic() - 1
    w.auto_poll_due_wall = time.time() + 24 * 3600

    w.OnAutoPoll()

    assert len(made) == 1


def test_auto_poll_woken_early_keeps_waiting(window, monkeypatch):
    """定时器提前醒来看一眼（还没到点）：不抓，按剩下的时间接着等。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    made = _record_pollers(monkeypatch)
    w.auto_poll_timer.stop()
    w.auto_poll_due = time.monotonic() + 300  # 还有 5 分钟
    w.auto_poll_due_wall = time.time() + 300

    w.OnAutoPoll()

    assert made == []  # 没提前抓
    assert w.auto_poll_timer.isActive()
    assert w.auto_poll_timer.interval() <= w.AutoPollWakeMs()
    assert 298 < _due_in(w) <= 300  # 到期时刻没被顺延


def test_auto_poll_fires_on_its_own_from_the_event_loop(window, monkeypatch,
                                                        wait_until):
    """真的靠定时器跑一拍（不是用例直接调 OnAutoPoll）：间隔调小，等它自己响。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml(
        auto_poll_interval_minutes="0.02",  # 1.2 秒
    ))
    w.LoadWatchlist(w.watchlist_path)
    made = _record_pollers(monkeypatch)

    assert wait_until(lambda: len(made) == 1)


def test_auto_poll_disabled_leaves_the_timer_idle(window):
    """默认关着：一开程序不该自己跑起来抓接口。"""
    w = window()
    assert w.config["auto_poll_enabled"] is False
    assert not w.auto_poll_timer.isActive()
    assert w.auto_poll_label.text() == app_module.AUTO_POLL_OFF_TEXT


def test_auto_poll_label_shows_the_interval_and_scope(window):
    """顶部那截状态：开着时报间隔与范围，关掉时只说「关」。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml(
        auto_poll_interval_minutes="15", auto_poll_scope='"favorite"',
    ))
    assert w.auto_poll_label.text() == "自动：15 分钟 / 收藏"

    off = window(config_toml=_auto_toml(auto_poll_enabled="false"))
    assert off.auto_poll_label.text() == "自动：关"


def test_auto_poll_label_uses_the_muted_colour(window):
    """跟「上次更新时间」一样是次要信息，别跟按钮抢眼。"""
    w = window()
    for dark in (False, True):
        w.ApplyTheme(dark)
        assert theme.muted_color(dark).name() in w.auto_poll_label.styleSheet()


def test_auto_poll_progress_names_the_scope(window):
    """自动抓取时状态栏点明是自动、抓的哪个范围；手动照旧只写「查询中」。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml(
        auto_poll_scope='"favorite"',
    ))
    w.LoadWatchlist(w.watchlist_path)
    w.StartFetch([(0, w.rows[0]["entry"])], source="auto")
    w.OnProgress(3, 12)
    assert w.progress_label.text() == "自动抓取（收藏）3/12"

    # 范围是「全部」时不写那截括号，省得白占地方
    all_scope = window("10000008780 | 甲\n", config_toml=_auto_toml())
    all_scope.LoadWatchlist(all_scope.watchlist_path)
    all_scope.StartFetch([(0, all_scope.rows[0]["entry"])], source="auto")
    all_scope.OnProgress(3, 12)
    assert all_scope.progress_label.text() == "自动抓取 3/12"

    manual = window("10000008780 | 甲\n")
    manual.LoadWatchlist(manual.watchlist_path)
    manual.StartFetch([(0, manual.rows[0]["entry"])])
    manual.OnProgress(3, 12)
    assert manual.progress_label.text() == "查询中 3/12"


def test_poll_finished_reschedules_the_timer(window):
    """收尾时挂下一拍：单次定时器用完就空了，漏挂等于自动抓取跑一轮就没了。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    w.SetBusy(True)
    w.auto_poll_timer.stop()

    w.OnPollFinished()

    assert w.auto_poll_timer.isActive()
    assert 1798 < _due_in(w) <= 1800  # 间隔从这一轮收尾算起


def test_poll_finished_reschedules_even_after_a_manual_stop(window):
    """手动按了「停止抓取」也照挂：用户不想要的是这一轮，不是要把自动抓取关掉。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    w.SetBusy(True)
    w.poller_stopped = True
    w.auto_poll_timer.stop()

    w.OnPollFinished()

    assert w.auto_poll_timer.isActive()


def test_auto_poll_disabled_does_not_reschedule(window):
    """关掉自动抓取时谁都不挂：收尾也不该偷偷把定时器点起来。"""
    w = window("10000008780 | 甲\n")
    w.SetBusy(True)

    w.OnPollFinished()

    assert not w.auto_poll_timer.isActive()
    assert w.auto_poll_due is None
    assert w.auto_poll_due_wall is None


def test_auto_poll_run_does_not_pop_a_summary(window, monkeypatch, wait_until):
    """自动抓取跑完不弹总结：它是没人看着的时候跑的，每轮弹一个窗口会把桌面糊满。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    _due_now(w)
    w.OnAutoPoll()
    assert _wait_run(w, wait_until)

    assert w.fetch_source == "auto"
    assert w.summary_dialog is None
    assert w.auto_poll_timer.isActive()  # 跑完这一轮，下一拍已经挂好了


def test_auto_poll_without_summary_still_records_last_summary(
    window, monkeypatch, wait_until
):
    """自动抓取不弹窗也照样录「上次总结」，按钮点亮、按回去能看这一轮。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥44")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    _due_now(w)
    w.OnAutoPoll()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog is None  # 没弹窗
    assert w.btn_last_summary.isEnabled()  # 但按钮该亮了
    assert w.last_summary is not None
    w.btn_last_summary.click()
    assert w.summary_dialog is not None
    assert w.summary_dialog.headline.text() == "本次 1 项：降价 1"


def test_auto_poll_pops_a_summary_when_asked(window, monkeypatch, wait_until):
    """配置里要总结的话，自动抓取照弹（判据是配置，不是谁发起的）。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml(
        auto_poll_show_summary="true",
    ))
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    _due_now(w)
    w.OnAutoPoll()
    assert _wait_run(w, wait_until)

    assert w.summary_dialog is not None and w.summary_dialog.isVisible()


def test_manual_fetch_still_pops_a_summary(window, monkeypatch, wait_until):
    """手动抓取那一项配置管不着：照旧弹。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert w.fetch_source == "manual"
    assert w.summary_dialog is not None and w.summary_dialog.isVisible()


def test_close_event_stops_the_timer(window):
    """关窗口得把定时器停掉：不然退出前还会自己起一轮抓取。"""
    w = window("10000008780 | 甲\n", config_toml=_auto_toml())
    assert w.auto_poll_timer.isActive()
    w.close()
    assert not w.auto_poll_timer.isActive()
    assert w.auto_poll_due is None
    assert w.auto_poll_due_wall is None


# ---------------- 状态栏 ----------------


def _status(w):
    """状态栏标签（StatusLabel），省得每行都写一遍。"""
    return w.progress_label


def _painted(label):
    """标签实际画出来的那行字。

    StatusLabel.text() 故意返回全文（程序自己还要在它后面接着拼字），
    所以想看省略号得绕过它，问基类的实现。
    """
    return QLabel.text(label)


def test_status_shows_short_text_as_is(window, qapp):
    """放得下就一个字不动，不画蛇添足地加省略号。"""
    w = window("10000008780 | 甲\n")
    w.show()
    qapp.processEvents()

    _status(w).setText("完成")

    assert _status(w).text() == "完成"
    assert _status(w).toolTip() == "完成"


def test_status_elides_what_does_not_fit(window, qapp):
    """放不下就省略号收尾：QLabel 自己只会把字裁掉半截，看不出还有下文。"""
    w = window("10000008780 | 甲\n")
    w.show()
    qapp.processEvents()
    long_text = "失败原因" * 100

    _status(w).setText(long_text)

    assert _status(w).text() == long_text  # 程序自己读到的还是全文
    assert _status(w).toolTip() == long_text
    shown = _painted(_status(w))
    assert shown.endswith("…") and len(shown) < len(long_text)


def test_status_text_does_not_widen_the_window(window):
    """状态栏文案再长，窗口的最小宽度也不动。

    这是这条状态栏当初的真实毛病：它的文字宽度就是窗口的最小宽度，一条几百
    字符的推送失败原因能把最小宽度顶到 1700 多，1366 的笔记本上直接超出屏幕。
    """
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    before = w.minimumSizeHint().width()

    _status(w).setText("网络请求失败: " + "很长的一串" * 40)

    assert w.minimumSizeHint().width() == before
    assert before <= w.width()


def test_status_size_hint_is_capped(window):
    """想要的宽度：短文案按实际需要，长文案封顶——不能由着它想多宽就多宽。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    label = _status(w)

    label.setText("完成")
    assert label.sizeHint().width() == QFontMetrics(label.font()).width("完成")

    label.setText("很长" * 200)
    assert label.sizeHint().width() == app_module.STATUS_PREFERRED_WIDTH


def test_status_minimum_width_does_not_follow_the_text(window):
    """最小宽度是个常数：布局算窗口最小宽度时取的是它，跟着文字走就白改了。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    label = _status(w)

    for text in ("完成", "很长" * 200):
        label.setText(text)
        assert label.minimumSizeHint().width() == app_module.STATUS_MIN_WIDTH


def test_status_preferred_width_fits_the_usual_messages(window):
    """封顶的那个宽度得够现有的文案用，否则常用提示都会平白多出省略号。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    label = _status(w)
    metrics = QFontMetrics(label.font())

    # 载入清单那句是目前最长的一条
    assert metrics.width("共 1 件商品（缓存新增 1，删除 0），点「开始抓取」开始查询") <= (
        app_module.STATUS_PREFERRED_WIDTH
    )


def test_status_updates_on_resize(window, qapp):
    """窗口变大后能多显示几个字：省略的位置跟着控件宽度走。"""
    w = window("10000008780 | 甲\n")
    w.show()
    qapp.processEvents()
    _status(w).setText("很长的失败原因" * 40)
    narrow = len(_painted(_status(w)))

    _status(w).resize(1000, _status(w).height())

    assert len(_painted(_status(w))) > narrow


# ---------------- 企业微信推送 ----------------


WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc-123"


def _notify_toml(**overrides):
    """推送的 config.toml 内容，默认开着、地址齐、限流 60 秒。"""
    values = {
        "notify_enabled": "true",
        "notify_wecom_webhook": f'"{WEBHOOK}"',
        "notify_min_interval_seconds": "60",
    }
    values.update(overrides)
    return "".join(f"{k} = {v}\n" for k, v in values.items())


def _sent_notifications(w):
    """把 notifier.send 换成记录器，返回记录下来的 (地址, 内容) 列表。

    发送本身（起线程、发请求、回信号）在 tests/test_notifier.py 里测，
    这里只关心「app 有没有在合适的时候把合适的内容交出去」。
    """
    sent = []
    w.notifier.send = lambda url, text: sent.append((url, text))
    return sent


def _item(name="甲", price=44.0, tags="低于预期价", url="https://example.test/d/1001"):
    """一条待推送的商品，字段就是触发那侧会递进来的那几个。"""
    return {"name": name, "price": price, "tags": tags, "url": url}


# ---- 状态栏 ----

def test_notify_sent_reports_on_the_status_bar(window):
    """推送成功在状态栏说一声。"""
    w = window("10000008780 | 甲\n")
    w.last_note = ""

    w.OnNotifySent("企业微信推送成功")

    assert w.progress_label.text() == "企业微信推送成功"


def test_notify_sent_keeps_the_pending_note(window):
    """那行字后面还挂着降级提示时，别把它冲掉。"""
    w = window("10000008780 | 甲\n")
    w.last_note = "；已把商品名写回 watchlist.txt"

    w.OnNotifySent("企业微信推送成功")

    assert w.progress_label.text().endswith("已把商品名写回 watchlist.txt")


def test_notify_failed_appends_to_the_status_bar(window, capsys):
    """推送失败降级到状态栏，并且打印留痕。"""
    w = window("10000008780 | 甲\n")
    w.progress_label.setText("完成")

    w.OnNotifyFailed("webhook 为空")

    assert w.progress_label.text() == "完成；企业微信推送失败：webhook 为空"
    assert w.last_note == "企业微信推送失败：webhook 为空"
    assert "[notify] webhook 为空" in capsys.readouterr().out


def test_notify_failed_keeps_the_full_reason_on_hover(window, qapp, capsys):
    """原因太长时画面上收成省略号，但一个字都没丢：悬停能看全，控制台也有一份。"""
    w = window("10000008780 | 甲\n")
    w.show()
    qapp.processEvents()
    reason = "网络请求失败: HTTPSConnectionPool(host='qyapi.weixin.qq.com', port=443): " * 3

    w.OnNotifyFailed(reason)

    assert w.last_note == app_module.NOTIFY_FAIL_PREFIX + reason
    assert w.progress_label.text().endswith(reason)
    assert w.progress_label.toolTip() == w.progress_label.text()
    assert reason.strip() in capsys.readouterr().out


def test_notify_failed_does_not_pop_a_dialog(window, msgboxes):
    """失败不弹窗：推送是后台的事，弹窗只会打断手上正在干的。"""
    w = window("10000008780 | 甲\n")

    w.OnNotifyFailed("HTTP 500")

    assert msgboxes == []


# ---- 设置窗口里的「测试 Webhook」 ----

def _open_test_dialog(w):
    """造一份设置窗口并按真窗那样接上那颗测试按钮（不弹，见 OnOpenSettings）。"""
    dialog = w.SettingsDialog()
    dialog.test_webhook_requested.connect(w.OnTestWebhook)
    return dialog


def test_webhook_test_button_sends_the_test_message(window):
    """按下测试按钮：把 notifier 里那条测试文案连同地址交出去。

    文案归 notifier 定（见 TEST_MESSAGE）：设置窗口改的是地址，不是消息格式，
    测试要是自拟一段内容，那就是在测另一条消息了。
    """
    w = window()
    sent = []
    w.test_notifier.send = lambda url, text: sent.append((url, text))
    dialog = _open_test_dialog(w)
    dialog.editors["notify_wecom_webhook"].setText(WEBHOOK)

    dialog.test_button.click()

    assert sent == [(WEBHOOK, notifier.TEST_MESSAGE)]


def test_webhook_test_result_lands_in_the_settings_dialog(window):
    """结果回到开着的那份设置窗口上，不进状态栏。"""
    w = window()
    dialog = _open_test_dialog(w)
    w.settings_dialog = dialog

    w.test_notifier.sent.emit(notifier.NOTIFY_OK_TEXT)

    assert dialog.test_label.text() == notifier.NOTIFY_OK_TEXT
    # 状态栏那行是抓取进度，测试结果混进去下次就没人认得它是哪轮留下的
    assert notifier.NOTIFY_OK_TEXT not in w.progress_label.text()


def test_webhook_test_failure_is_reported_in_the_dialog_and_the_console(window, capsys):
    """没发出去：窗口里报一句，控制台再留一份——原因多半得照着改地址。"""
    w = window()
    dialog = _open_test_dialog(w)
    w.settings_dialog = dialog

    w.test_notifier.failed.emit("网络请求失败: ConnectTimeout")

    assert "发不出去" in dialog.test_label.text()
    assert "ConnectTimeout" in dialog.test_label.text()
    assert "[notify] webhook 测试失败" in capsys.readouterr().out


def test_webhook_test_result_arriving_after_the_dialog_closed_is_ignored(window, capsys):
    """窗口关了（或压根没开）才回来的结果：谁也不写，失败仍在控制台留一份。

    槽里抛异常在 PyQt 下是直接 abort 进程的（同 closeEvent 那段），所以这条
    「没有人接就静静放下」得钉住。
    """
    w = window()

    assert w.settings_dialog is None
    w.test_notifier.sent.emit(notifier.NOTIFY_OK_TEXT)
    w.test_notifier.failed.emit("网络请求失败")

    assert "[notify] webhook 测试失败" in capsys.readouterr().out


def test_opening_settings_holds_the_dialog_only_while_it_is_open(window, monkeypatch):
    """开着的这段时间里才记着那份窗口：关掉之后再回来的结果就别往它上面写了。"""
    w = window()
    seen = []

    def _exec_(dialog):
        seen.append(w.settings_dialog is dialog)
        return QDialog.Rejected

    monkeypatch.setattr(settings.SettingsDialog, "exec_", _exec_)

    w.OnOpenSettings()

    assert seen == [True]
    assert w.settings_dialog is None


def test_enabled_without_webhook_is_reported_at_startup(window, capsys):
    """开了推送却没填地址，启动时留一行痕。

    逐键校验看不出这个状态（单看哪一项都合法），不说一声的话用户只会觉得
    「开着推送，怎么一条都没收到」。
    """
    w = window("10000008780 | 甲\n", config_toml=_notify_toml(notify_wecom_webhook='""'))

    w.ReportStartupNotes()

    assert "notify_wecom_webhook" in capsys.readouterr().out


# ---- 触发判定 ----

def _queue_names(w):
    """队列里每件商品的「名字 | 标签」，比一条条断整段文字好读。"""
    return [f"{item['name']} | {item['tags']}" for item in w.notify_queue]


def _fetched(price, **kwargs):
    """一次抓取结果，商品名统一给「甲」（清单里那件）。

    通知里写的是**这次抓到的**名字（跟总结一个口径），不给的话会写成
    _raw_response 的默认名，断言里就看不见清单里那个名字了。
    """
    return result_ok(name="甲", price=price, **kwargs)


def test_restock_triggers_notification(window):
    """售罄 → 在售：状态变了就推，不用收藏过（这条默认开着）。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥88", sold_out=True))
    assert w.notify_queue == []  # 售罄本身不推

    w.OnResultReady(0, _fetched("¥88"))

    assert _queue_names(w) == ["甲 | 恢复在售"]


def test_first_observation_never_triggers(window):
    """首次观察不发通知：没有上一轮记录，一切「变化」都是凭空成立的。"""
    w = window("10000008780 | 甲 | 50 | *\n", config_toml=_notify_toml())
    w.LoadWatchlist(w.watchlist_path)

    # 收藏着、低于预期价（50）、也是史上最低——三个条件同时成立，照样不推
    w.OnResultReady(0, _fetched("¥44"))

    assert w.notify_queue == []
    # 只是不推，缓存照写：下一轮就有比较的基准了
    assert w.rows[0]["record"]["price_text"] == "¥44"


def test_favorite_target_triggers_on_the_edge_only(window):
    """收藏商品的到价：只在「上一次没到、这一次到了」那一刻推，不是每轮都推。"""
    w = window("10000008780 | 甲 | 50 | *\n", config_toml=_notify_toml())
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥66"))  # 没到价：攒基准
    assert w.notify_queue == []

    w.OnResultReady(0, _fetched("¥44"))  # 这一次到了

    assert _queue_names(w) == ["甲 | 低于预期价"]

    w.OnResultReady(0, _fetched("¥43"))  # 还是低于预期价，状态没变

    assert _queue_names(w) == ["甲 | 低于预期价"]  # 没多出来第二条


def test_any_target_switch_controls_unfavorited_items(window):
    """非收藏商品的到价由 notify_on_any_target 单独控制，收藏那条管不着它。"""
    w = window("10000008780 | 甲 | 50\n", config_toml=_notify_toml())
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥66"))

    w.OnResultReady(0, _fetched("¥44"))

    assert w.notify_queue == []  # 默认关着，非收藏的不推

    w = window(
        "10000008780 | 甲 | 50\n",
        config_toml=_notify_toml(notify_on_any_target="true"),
    )
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥66"))
    w.OnResultReady(0, _fetched("¥44"))

    assert _queue_names(w) == ["甲 | 低于预期价"]


def test_favorite_lowest_triggers_only_when_the_record_is_refreshed(window):
    """收藏商品创史低：判的是「刷新了记录」，不是「正落在史低价上」。"""
    w = window(
        "10000008780 | 甲 | *\n",
        config_toml=_notify_toml(notify_on_favorite_lowest="true"),
    )
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥60"))  # 第一次：史低价是这一轮才写进去的，不算刷新
    assert w.notify_queue == []

    w.OnResultReady(0, _fetched("¥50"))  # 更低了 → 刷新记录

    assert _queue_names(w) == ["甲 | 创史低"]

    w.OnResultReady(0, _fetched("¥50"))  # 持平：记录不动，也就不推

    assert _queue_names(w) == ["甲 | 创史低"]

    w.OnResultReady(0, _fetched("¥55"))  # 涨回去：史低价只降不升

    assert _queue_names(w) == ["甲 | 创史低"]


def test_favorite_drop_triggers_only_for_favorites(window):
    """收藏商品降价；没收藏的降价不推（这一项容易刷屏，默认还关着）。"""
    w = window(
        "10000008780 | 甲 | *\n",
        config_toml=_notify_toml(notify_on_favorite_drop="true"),
    )
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥60"))

    w.OnResultReady(0, _fetched("¥50"))

    assert _queue_names(w) == ["甲 | 降价 ↓10"]

    w = window(
        "10000008780 | 甲\n",
        config_toml=_notify_toml(notify_on_favorite_drop="true"),
    )
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥60"))
    w.OnResultReady(0, _fetched("¥50"))

    assert w.notify_queue == []  # 非收藏：降价不推


def test_several_triggers_on_one_item_share_a_line(window):
    """同一件商品一轮里命中几条，合并成一行，标签用「 · 」连着。"""
    w = window(
        "10000008780 | 甲 | 50 | *\n",
        config_toml=_notify_toml(
            notify_on_favorite_lowest="true", notify_on_restock="true"
        ),
    )
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥88", sold_out=True))  # 攒基准
    w.notify_queue.clear()

    # 恢复在售 + 创史低 + 低于预期价，三件事同一轮发生
    w.OnResultReady(0, _fetched("¥44"))

    assert _queue_names(w) == ["甲 | 恢复在售 · 低于预期价 · 创史低"]
    assert len(w.notify_queue) == 1


def test_switch_turns_off_only_its_own_trigger(window):
    """开关各自独立：关掉一条，别的照推——场景是收藏商品恢复在售、同时到价。"""
    for key, kept in (
        ("notify_on_restock", "低于预期价"),
        ("notify_on_favorite_target", "恢复在售"),
    ):
        w = window(
            "10000008780 | 甲 | 50 | *\n", config_toml=_notify_toml(**{key: "false"})
        )
        w.LoadWatchlist(w.watchlist_path)
        w.OnResultReady(0, _fetched("¥88", sold_out=True))
        w.notify_queue.clear()

        w.OnResultReady(0, _fetched("¥44"))

        assert _queue_names(w) == [f"甲 | {kept}"], f"{key} 不只关掉了自己那条"


def test_notifications_stay_off_when_disabled(window):
    """总开关关着时一个标签都不收集：省得攒一整轮再在收尾时被扔掉。"""
    w = window(
        "10000008780 | 甲 | 50 | *\n",
        config_toml=_notify_toml(
            notify_enabled="false",
            notify_on_restock="true",
            notify_on_favorite_target="true",
        ),
    )
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥88", sold_out=True))
    w.OnResultReady(0, _fetched("¥44"))

    assert w.notify_queue == []


def test_notification_carries_the_detail_link(window):
    """通知里那一行带上详情页链接，手机上收到就能直接点开。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, _fetched("¥88", sold_out=True))

    w.OnResultReady(0, _fetched("¥88"))

    url = w.notify_queue[0]["url"]
    assert "10000008780" in url
    assert url.startswith("https://")
    assert w.notify_queue[0]["price"] == "¥88"


# ---- FlushNotifications ----

def test_flush_does_nothing_when_disabled(window):
    """推送关着就一条都不发，队列也清掉——配置运行中不会中途打开，攒着没意义。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml(notify_enabled="false"))
    sent = _sent_notifications(w)
    w.notify_queue.append(_item())

    w.FlushNotifications()

    assert sent == []
    assert w.notify_queue == []


def test_flush_does_nothing_when_queue_is_empty(window):
    """没东西可推时连线程都不该起（notifier 那边「不发就不起线程」）。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    sent = _sent_notifications(w)

    w.FlushNotifications()

    assert sent == []


def test_flush_sends_and_clears_the_queue(window):
    """该发的时候：把攒下的拼成一条消息发给配置里的地址，队列清空。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    sent = _sent_notifications(w)
    w.notify_queue.append(_item(name="洛天依"))

    w.FlushNotifications()

    assert len(sent) == 1
    url, text = sent[0]
    assert url == WEBHOOK
    assert "洛天依" in text and "¥44" in text
    assert w.notify_queue == []
    assert w.last_notify_at > 0


def test_flush_merges_the_whole_queue_into_one_message(window):
    """一轮里好几件商品同时触发，只发一条消息，不是一件一条。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    sent = _sent_notifications(w)
    w.notify_queue.extend([_item(name="甲"), _item(name="乙"), _item(name="丙")])

    w.FlushNotifications()

    assert len(sent) == 1
    assert all(name in sent[0][1] for name in ("甲", "乙", "丙"))


def test_flush_throttles_but_keeps_the_queue(window):
    """离上次推送还不够间隔就先不发——但消息留在队列里，下一轮凑上再发。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    sent = _sent_notifications(w)
    w.notify_queue.append(_item(name="甲"))
    w.FlushNotifications()
    assert len(sent) == 1

    w.notify_queue.append(_item(name="乙"))
    w.FlushNotifications()

    assert len(sent) == 1, "限流没生效，第二批紧跟着又发了一条"
    assert [item["name"] for item in w.notify_queue] == ["乙"]


def test_flush_sends_again_after_the_interval(window):
    """过了间隔就再发一条：限流只压「发得太密」，不是发过一次就封顶。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    sent = _sent_notifications(w)
    w.notify_queue.append(_item(name="甲"))
    w.FlushNotifications()
    w.last_notify_at -= 61  # 把上次发送拨回 61 秒前

    w.notify_queue.append(_item(name="乙"))
    w.FlushNotifications()

    assert len(sent) == 2
    assert "乙" in sent[1][1]


def test_flush_uses_the_configured_interval(window):
    """间隔认配置：调到 0.5 秒，同一秒内再攒一条也发得出去。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml(notify_min_interval_seconds="0.5"))
    sent = _sent_notifications(w)
    w.notify_queue.append(_item(name="甲"))
    w.FlushNotifications()
    w.last_notify_at -= 1

    w.notify_queue.append(_item(name="乙"))
    w.FlushNotifications()

    assert len(sent) == 2


def test_first_push_is_not_throttled_by_uptime(window, monkeypatch):
    """开机头一分钟里的第一次推送也要发得出去。

    限流的基准是「上次推送」，不是系统开机时刻：monotonic 走的是开机以来的
    秒数，初值要是 0.0，刚开机的头一个间隔内所有通知都会被自己的限流挡掉，
    而边沿只发生一次——挡掉就是永远错过。
    """
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    sent = _sent_notifications(w)
    w.notify_queue.append(_item(name="甲"))
    monkeypatch.setattr(app_module.time, "monotonic", lambda: 5.0)  # 开机才 5 秒

    w.FlushNotifications()

    assert len(sent) == 1


# ---- BuildNotifyMarkdown ----

def test_build_markdown_shape(window):
    """一条消息的形状：标题 + 商品行 + 详情链接，段之间空一行。"""
    w = window("10000008780 | 甲\n")

    text = w.BuildNotifyMarkdown([_item(name="洛天依", price=44.0, url="https://x/y")])

    assert text == (
        "**B站市集提醒**\n"
        "\n"
        "> 洛天依 | ¥44 | 低于预期价\n"
        "> [打开详情](https://x/y)"
    )


def test_build_markdown_without_url(window):
    """没有链接那段就不写，不留一行空的。"""
    w = window("10000008780 | 甲\n")

    text = w.BuildNotifyMarkdown([_item(url="")])

    assert "打开详情" not in text
    assert text.count("\n") == 2


def test_build_markdown_survives_missing_fields(window):
    """缺字段、传进来的不是 dict，都按占位文字走，不让整条通知发不出去。"""
    w = window("10000008780 | 甲\n")

    text = w.BuildNotifyMarkdown([{}, "不是 dict", {"name": "甲"}])

    assert "未命名商品" in text and "价格未知" in text
    assert "不是 dict" not in text
    assert "甲 | ¥" not in text  # 没给价的那条也写着「价格未知」


def test_build_markdown_without_any_item(window):
    """一条都拼不出来时返回空串，调用方（FlushNotifications）据此不发。"""
    w = window("10000008780 | 甲\n")

    assert w.BuildNotifyMarkdown([]) == ""
    assert w.BuildNotifyMarkdown(["不是 dict"]) == ""


def test_build_markdown_truncates_by_bytes(window):
    """超长时按字节截断，且只截整块商品，不留半条。

    企业微信的上限是 4096 字节。中文一个字三字节，按字数截会截出一万多字节，
    照样被接口拒收——所以这里断言的是字节数，不是字符数。
    """
    w = window("10000008780 | 甲\n")
    items = [
        _item(name=f"商品{i:03d}" + "超长的商品名" * 20, price=44.0)
        for i in range(50)
    ]

    text = w.BuildNotifyMarkdown(items)

    assert len(text.encode("utf-8")) <= notifier.WECOM_MAX_BYTES
    assert text.endswith("…还有更多商品")
    assert "商品000" in text  # 前面的留着
    assert "商品049" not in text  # 后面的整块砍掉
    # 砍在块与块之间：每一行都是完整的商品行，没有截成半句的
    for line in text.splitlines():
        assert line == "**B站市集提醒**" or line == "…还有更多商品" or line == "" or line.startswith("> ")


def test_build_markdown_no_tail_when_it_fits(window):
    """放得下就一个字不截。"""
    w = window("10000008780 | 甲\n")

    text = w.BuildNotifyMarkdown([_item()])

    assert "还有更多商品" not in text


def test_notify_price_text(window):
    """价格那一截：数字标 ¥ 且不带小数点，现成的文案原样用。"""
    w = window("10000008780 | 甲\n")

    assert w.NotifyPriceText(44.0) == "¥44"
    assert w.NotifyPriceText(44.5) == "¥44.5"
    assert w.NotifyPriceText(0) == "¥0"
    assert w.NotifyPriceText("已售罄") == "已售罄"
    assert w.NotifyPriceText(None) == "价格未知"
    assert w.NotifyPriceText("") == "价格未知"


# ---- 接在抓取收尾上 ----

def test_a_round_with_a_trigger_sends_one_message(window, monkeypatch, wait_until):
    """整条链路走一遍：抓回来的结果命中触发，收尾时合成一条消息发出去。

    前面那些用例各测一段（收集、发送、拼消息），这条把三段接起来跑——
    真起抓取线程、真回结果、真在 OnPollFinished 里发。
    """
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    w.LoadWatchlist(w.watchlist_path)
    # 先在缓存里摆一条「售罄」，这一轮抓回来的是在售 → 恢复在售
    w.OnResultReady(0, _fetched("¥88", sold_out=True))
    w.notify_queue.clear()
    sent = _sent_notifications(w)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲", price="¥88")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert len(sent) == 1
    url, text = sent[0]
    assert url == WEBHOOK
    assert "甲 | ¥88 | 恢复在售" in text
    assert w.notify_queue == []  # 发出去就清空，不会下一轮又发一遍


def test_poll_finished_flushes_notifications(window, monkeypatch, wait_until):
    """一轮抓完把攒下的通知发出去。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    w.LoadWatchlist(w.watchlist_path)
    sent = _sent_notifications(w)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)
    w.notify_queue.append(_item(name="甲"))

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert len(sent) == 1
    assert "甲" in sent[0][1]


def test_poll_finished_flushes_even_after_a_manual_stop(window):
    """中途「停止抓取」那一轮也要发。

    这跟「弹不弹总结」是两回事：总结是半份数据的概括，而通知说的是已经真真切切
    观察到的结果（某件补货了、某件到价了），不会因为用户停了后面几件就不算数。
    （走的是 OnPollFinished 里 stop 那条早退路径，跟 test_poll_finished_after_stop
    一个口径：直接摆好状态再收尾，不真去跑线程。）
    """
    w = window("10000008780 | 甲\n", config_toml=_notify_toml())
    w.SetBusy(True)
    w.poller_stopped = True
    sent = _sent_notifications(w)
    w.notify_queue.append(_item(name="甲"))

    w.OnPollFinished()

    assert w.progress_label.text() == "已停止抓取，已抓到的结果保留"
    assert len(sent) == 1
    assert "甲" in sent[0][1]


def test_poll_finished_does_not_flush_when_disabled(window, monkeypatch, wait_until):
    """推送关着时，抓完一轮也不该有任何发送动作。"""
    w = window("10000008780 | 甲\n", config_toml=_notify_toml(notify_enabled="false"))
    w.LoadWatchlist(w.watchlist_path)
    sent = _sent_notifications(w)
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"10000008780": raw_ok(name="甲")})
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)
    w.notify_queue.append(_item(name="甲"))

    w.OnFetchPrices()
    assert _wait_run(w, wait_until)

    assert sent == []


# ---------------- 添加 / 删除 / 整理 ----------------


def test_add_appends_new_items_and_reports_skipped(window, data_files, monkeypatch):
    """「添加」：批量粘贴时批内去重，认不出的行计数上报。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    _fake_add_dialog(
        monkeypatch,
        "10000000002 | 乙\n"
        "10000000002\n"
        "https://mall.bilibili.com/neul-next/resell/detail.html?clusterId=10000000003&share_medium=android\n"
        "乱写的一行\n",
    )

    w.OnAdd()
    assert [item["entry"].cluster_id for item in w.rows] == [
        "10000008780",
        "10000000002",
        "10000000003",
    ]
    assert w.table.rowCount() == 3
    content = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    assert "10000000002 | 乙" in content
    assert "10000000003" in content
    assert "已添加 2 件商品" in w.progress_label.text()
    assert "1 行无法识别" in w.progress_label.text()


def test_add_reports_duplicates_already_in_list(window, monkeypatch):
    """已经在清单里的条目不再重复添加，但要告诉用户忽略了几个。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    _fake_add_dialog(monkeypatch, "10000008780\n10000000009\n")

    w.OnAdd()
    assert len(w.rows) == 2
    assert "已添加 1 件商品" in w.progress_label.text()
    assert "1 条已存在" in w.progress_label.text()


def test_add_all_known_items_tells_user(window, monkeypatch):
    """输入的全是已有商品时不写文件，只提示没有新商品。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    _fake_add_dialog(monkeypatch, "10000008780\n")

    w.OnAdd()
    assert len(w.rows) == 1
    assert "没有新商品" in w.progress_label.text()


def test_add_nothing_recognized_warns(window, msgboxes, monkeypatch):
    """一行都认不出来时弹提示，什么都不加。"""
    w = window()
    _fake_add_dialog(monkeypatch, "乱七八糟\n# 注释行\n")

    w.OnAdd()
    assert len(w.rows) == 0
    assert msgboxes[-1]["kind"] == "warning"
    assert "没有可添加的商品" in msgboxes[-1]["title"]


def test_add_cancelled_changes_nothing(window, data_files, monkeypatch):
    """取消弹窗后清单和界面都不变。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    before = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    _fake_add_dialog(monkeypatch, "10000000002\n", accepted=False)

    w.OnAdd()
    assert len(w.rows) == 1
    assert (data_files / "watchlist.txt").read_text(encoding="utf-8") == before


def test_delete_selected_removes_row_file_and_cache(window, data_files, monkeypatch):
    """删除选中：界面、清单、缓存三处一起删。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    w.table.selectRow(0)
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))

    w.OnDeleteSelected()
    assert [item["entry"].cluster_id for item in w.rows] == ["10000000002"]
    assert w.store.get_item("10000008780") is None
    content = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    assert "10000008780" not in content
    assert "10000000002" in content
    assert "已删除 1 件商品" in w.progress_label.text()


def test_delete_without_selection_asks_for_one(window, msgboxes):
    """没选中任何行时给个提示，不做删除。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.table.clearSelection()

    w.OnDeleteSelected()
    assert msgboxes[-1]["kind"] == "information"
    assert "请先" in msgboxes[-1]["text"]
    assert len(w.rows) == 1


def test_delete_cancelled_keeps_everything(window, data_files):
    """在确认框里选「否」：什么都不删（msgboxes fixture 默认答否）。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    before = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    w.table.selectRow(0)

    w.OnDeleteSelected()
    assert len(w.rows) == 2
    assert w.store.get_item("10000008780") is not None
    assert (data_files / "watchlist.txt").read_text(encoding="utf-8") == before


def test_refresh_list_picks_up_external_edits(window, data_files):
    """手工改过清单后点「刷新商品列表」：新增补行，已抓到的数据原地保留。"""
    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(price="¥99", name="甲"))
    (data_files / "watchlist.txt").write_text(
        "10000008780 | 甲\n10000000002 | 乙\n", encoding="utf-8"
    )

    w.OnRefreshList()
    assert [item["entry"].cluster_id for item in w.rows] == ["10000008780", "10000000002"]
    assert w.table.item(0, app_module.COL_PRICE).text() == "¥99"  # 已抓到的价格不丢
    assert w.table.item(0, app_module.COL_NAME).text() == "甲"
    assert w.table.item(0, app_module.COL_DEAL_BASE).text() == "¥205 · 8天前"
    assert w.table.item(1, app_module.COL_PRICE).text() == app_module.NO_DATA_TEXT  # 新行待抓
    assert "清单已同步" in w.progress_label.text()


def test_refresh_list_keeps_failed_rows_marked(window, data_files):
    """刷新时连「查询失败」的结果一起保留：错误原因不会因为刷新被抹掉。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_fail("HTTP 500"))

    w.OnRefreshList()
    cell = w.table.item(0, app_module.COL_NAME)
    assert cell.text() == app_module.FAILED_TEXT
    assert cell.toolTip() == "HTTP 500\n10000008780"


def test_refresh_rewrites_watchlist(window, data_files):
    """「刷新列表」把链接和裸 ID 统一成 `clusterId | 名字` 的规范格式。"""
    w = window(
        "# 手写的注释\n"
        "https://mall.bilibili.com/neul-next/resell/detail.html"
        "?clusterId=10000008780&share_medium=android\n"
        "10000000002\n"
    )
    w.LoadWatchlist(w.watchlist_path)

    w.OnRefreshList()
    content = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    lines = content.splitlines()
    assert lines[0].startswith("# 监视清单")
    assert "10000008780" in lines
    assert "10000000002" in lines
    assert "https://mall.bilibili.com" not in content
    assert "已按规范格式重写" in w.progress_label.text()


def test_save_watchlist_prefers_freshest_name(window, data_files):
    """回写时名字的优先级：本次抓到的 > 缓存 > 清单里的旧名。"""
    w = window("10000008780 | 清单里的旧名\n")
    w.LoadWatchlist(w.watchlist_path)
    w.OnResultReady(0, result_ok(name="接口给的新名"))

    assert w.SaveWatchlist() is True
    assert "10000008780 | 接口给的新名" in (data_files / "watchlist.txt").read_text(
        encoding="utf-8"
    )


def test_click_on_link_column_opens_browser(window, opened_urls):
    """只有「链接」列被点才开浏览器，其他列不理会。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    w.OnCellClick(0, app_module.COL_LINK)
    assert opened_urls == [w.row_urls[0]]

    w.OnCellClick(0, app_module.COL_NAME)
    assert len(opened_urls) == 1


# ---------------- 拖拽排序 ----------------


def _ids(w):
    """行模型里各行的 clusterId，按表格顺序。"""
    return [item["entry"].cluster_id for item in w.rows]


def _selected(w):
    """当前选中的行号（升序）。"""
    return sorted({index.row() for index in w.table.selectedIndexes()})


def _loaded(window, *items):
    """建窗口并把清单载入表格（拖拽相关的用例都要先有行）。"""
    w = window("".join(f"{cid} | {name}\n" for cid, name in items))
    w.LoadWatchlist(w.watchlist_path)
    return w


@pytest.mark.parametrize(
    "sources, target, expected",
    [
        ([0], 2, "B A C D"),      # 往下挪：插到原 2 号前面
        ([3], 0, "D A B C"),      # 往上挪
        ([1, 2], 4, "A D B C"),   # 多选整块挪到末尾
        ([0, 1], 0, "A B C D"),   # 原地放下
        ([0, 1], 2, "A B C D"),   # 挪到紧挨着的下一行：等于没动
    ],
)
def test_move_rows(sources, target, expected):
    """行号按挪动前的下标算，被挪的行之间保持原有相对顺序。"""
    assert app_module.move_rows(list("ABCD"), sources, target) == expected.split()


@pytest.mark.parametrize(
    "sources, target",
    [
        ([], 0),         # 没拖任何行
        ([9], 0),        # 行号越界
        ([-1], 0),
        (["0"], 0),      # 行号不是整数
        ([0], "1"),      # 落点不是整数
        (None, 0),       # 形状不对
    ],
)
def test_move_rows_degrades(sources, target):
    """入参不合法就原样返回：排序是给人看的，宁可不动也不能把清单弄乱。"""
    assert app_module.move_rows(list("ABCD"), sources, target) == list("ABCD")


def test_reorder_enabled_only_when_idle(window):
    """空闲时可以拖行；抓取中关掉（轮询任务记的是行号，中途插队会填错行）。"""
    w = window()
    assert w.table.dragDropMode() == QAbstractItemView.InternalMove
    w.SetBusy(True)
    assert w.table.dragDropMode() == QAbstractItemView.NoDragDrop
    w.SetBusy(False)
    assert w.table.dragDropMode() == QAbstractItemView.InternalMove


def test_table_rejects_foreign_drops(window):
    """只有自己拖自己才受理：从文件管理器拖进来的内容一律不理。

    （拖拽事件只存 QMimeData 的指针、不接管所有权，所以得留个引用给垃圾回收。）
    """
    w = window()
    mime = QMimeData()
    event = QDragEnterEvent(QPoint(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)

    w.table.dragEnterEvent(event)
    assert not event.isAccepted()


def test_drop_reorders_rows_table_and_watchlist(window, data_files):
    """拖拽排序：行模型、表格、清单三处顺序一致，并按新顺序写回文件。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))

    w.OnRowsDropped([2], 0)  # 把「丙」拖到最前面

    assert _ids(w) == ["10000000003", "10000008780", "10000000002"]
    assert w.table.item(0, app_module.COL_NAME).text() == "丙"
    assert w.row_urls[0].endswith("clusterId=10000000003")
    body = [
        line
        for line in (data_files / "watchlist.txt").read_text(encoding="utf-8").split("\n")
        if line and not line.startswith("#")
    ]
    assert body == ["10000000003 | 丙", "10000008780 | 甲", "10000000002 | 乙"]
    assert "已调整顺序" in w.progress_label.text()


def test_reorder_keeps_fetched_values_with_their_row(window):
    """已抓到的数据跟着商品走，不会留在原来的行号上。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    w.rows[1]["values"] = result_ok(name="乙最新")

    w.OnRowsDropped([1], 0)

    assert _ids(w) == ["10000000002", "10000008780"]
    assert w.rows[0]["values"]["name"] == "乙最新"
    assert w.table.item(0, app_module.COL_NAME).text() == "乙最新"
    assert w.table.item(0, app_module.COL_PRICE).text() == "¥44"
    assert w.table.item(1, app_module.COL_PRICE).text() == app_module.NO_DATA_TEXT


def test_reorder_moves_selection_with_the_rows(window):
    """重排后选中态跟着被挪的行走，不能留在原来的行号上。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))
    w.table.selectRow(2)  # 选中「丙」

    w.OnRowsDropped([2], 0)  # 把「丙」拖到最前面

    assert _ids(w) == ["10000000003", "10000008780", "10000000002"]
    assert _selected(w) == [0]


def test_reorder_keeps_the_whole_selection_together(window):
    """一次拖多行时，选中的几行要一起跟着走，不能只剩最后一行。"""
    w = _loaded(
        window,
        ("10000008780", "甲"),
        ("10000000002", "乙"),
        ("10000000003", "丙"),
        ("10000000004", "丁"),
    )
    # selectRow 会顶掉上一次的选择，多选得用 setRangeSelected
    w.table.setRangeSelected(QTableWidgetSelectionRange(1, 0, 2, w.table.columnCount() - 1), True)

    w.OnRowsDropped([1, 2], 4)  # 把「乙」「丙」拖到末尾

    assert _ids(w) == ["10000008780", "10000000004", "10000000002", "10000000003"]
    assert _selected(w) == [2, 3]


def test_reorder_to_same_place_keeps_selection(window, data_files):
    """原地放下不动表格，选中态也不该被动过。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    w.table.selectRow(1)

    w.OnRowsDropped([1], 1)

    assert _selected(w) == [1]


def test_reorder_to_same_place_changes_nothing(window, data_files):
    """原地放下（或又拖回原位）不重画也不写文件。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    before = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    w.progress_label.setText("哨兵")

    w.OnRowsDropped([0], 0)

    assert (data_files / "watchlist.txt").read_text(encoding="utf-8") == before
    assert w.progress_label.text() == "哨兵"


def test_reorder_ignored_while_polling(window, data_files):
    """抓取中忽略重排：轮询任务记的是行号，中途插队会把结果填错行。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    before = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    w.poller = FakePoller()

    w.OnRowsDropped([1], 0)

    assert _ids(w) == ["10000008780", "10000000002"]
    assert (data_files / "watchlist.txt").read_text(encoding="utf-8") == before


ROW1_RECT = QRect(0, 100, 300, 100)  # 假装第 1 行占了 y=100..199 这么一块


def test_drop_target_splits_the_row_at_its_middle(window, monkeypatch):
    """落点按行的中线分上/下半格——和画出来的那条横线是同一套算法。

    几何直接给死，免得依赖 offscreen 平台下真实的行高与滚动位置。
    """
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))
    monkeypatch.setattr(w.table, "indexAt", lambda pos: w.table.model().index(1, 0))
    monkeypatch.setattr(w.table, "visualRect", lambda index: ROW1_RECT)
    middle = ROW1_RECT.center().y()

    assert w.table._drop_target(QPoint(10, ROW1_RECT.top())) == 1
    assert w.table._drop_target(QPoint(10, middle)) == 1  # 正中间算上半格
    assert w.table._drop_target(QPoint(10, middle + 1)) == 2
    assert w.table._drop_target(QPoint(10, ROW1_RECT.bottom())) == 2


def test_drop_target_below_last_row_appends(window, monkeypatch):
    """拖到表格下方的空白区 = 挪到最后。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    monkeypatch.setattr(w.table, "indexAt", lambda pos: QModelIndex())

    assert w.table._drop_target(QPoint(0, 0)) == 2


def test_drop_hint_tracks_the_drag(window, monkeypatch):
    """拖动时记下落点（好画出那条横线），离开表格或松手就清掉。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))
    w.table.selectRow(0)
    monkeypatch.setattr(w.table, "indexAt", lambda pos: w.table.model().index(1, 0))
    monkeypatch.setattr(w.table, "visualRect", lambda index: ROW1_RECT)
    mime = w.table.model().mimeData([w.table.model().index(0, 0)])
    move = QDragMoveEvent(
        QPoint(10, ROW1_RECT.bottom()), Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier
    )

    w.table.dragMoveEvent(move)
    assert move.isAccepted()
    assert w.table._drop_at == 2

    w.table.dragLeaveEvent(QDragLeaveEvent())
    assert w.table._drop_at is None


# ---------------- 拖动时自动滚动 ----------------


def _many_rows(count=100):
    """够长、能滚起来的清单（缩略图那列让一行有一百来像素高）。"""
    return [(f"1000000{i:04d}", f"商品{i}") for i in range(count)]


def test_dragging_near_the_bottom_scrolls_the_view(window, qapp):
    """光标压到可视区下边缘，页面自己往下滚——够不着屏幕外的行就白拖了。"""
    w = _loaded(window, *_many_rows())
    w.show()
    qapp.processEvents()
    table = w.table
    bar = table.verticalScrollBar()
    bar.setValue(0)
    mime = QMimeData()

    for y in (table.viewport().height() - 2, table.viewport().height() - 20):
        table.dragMoveEvent(
            QDragMoveEvent(QPoint(10, y), Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier)
        )
        assert table._drag_scroll.isActive()
        assert table._drag_step > 0  # 越靠边越快，但方向都是往下
        before = bar.value()
        for _ in range(10):  # 慢档一个 tick 不够一像素，得多滚几格才看得出动静
            table._on_drag_scroll()
        assert bar.value() > before


def test_dragging_near_the_top_scrolls_up_and_stops_at_the_top(window, qapp):
    """对着上边缘拖就往上滚；滚到顶后定时器自己停掉，不空转。"""
    w = _loaded(window, *_many_rows())
    w.show()
    qapp.processEvents()
    table = w.table
    bar = table.verticalScrollBar()
    bar.setValue(bar.maximum())
    table.dragMoveEvent(
        QDragMoveEvent(QPoint(10, 2), Qt.MoveAction, QMimeData(), Qt.LeftButton, Qt.NoModifier)
    )

    assert table._drag_scroll.isActive()
    assert table._drag_step < 0
    while bar.value() > 0:
        table._on_drag_scroll()
    assert bar.value() == 0
    assert not table._drag_scroll.isActive()  # 到顶了，别再空转


def test_autoscroll_stops_away_from_the_edges(window, qapp):
    """光标回到中间就不滚了：不能拖到一半一直滚下去。"""
    w = _loaded(window, *_many_rows())
    w.show()
    qapp.processEvents()
    table = w.table
    table.dragMoveEvent(
        QDragMoveEvent(QPoint(10, 2), Qt.MoveAction, QMimeData(), Qt.LeftButton, Qt.NoModifier)
    )
    assert table._drag_scroll.isActive()

    table.dragMoveEvent(
        QDragMoveEvent(
            QPoint(10, table.viewport().height() // 2), Qt.MoveAction, QMimeData(),
            Qt.LeftButton, Qt.NoModifier,
        )
    )

    assert not table._drag_scroll.isActive()
    assert table._drag_step == 0


def test_autoscroll_at_the_edge_is_slow_enough_to_aim(window, qapp):
    """贴着边缘也得慢慢滚：一秒不到一行，再快就冲过头、落点对不准（用户反馈过快）。"""
    w = _loaded(window, *_many_rows())
    w.show()
    qapp.processEvents()
    table = w.table
    table.dragMoveEvent(
        QDragMoveEvent(
            QPoint(10, table.viewport().height() - 1), Qt.MoveAction, QMimeData(),
            Qt.LeftButton, Qt.NoModifier,
        )
    )

    per_second = table._drag_step * 1000 / app_module.DRAG_SCROLL_INTERVAL_MS
    assert table._drag_step > 0
    assert per_second < table.rowHeight(0)  # 一行 104px，一秒别滚过一整行


def test_autoscroll_supports_sub_pixel_steps(window, qapp):
    """一格不到一像素时攒着，攒够一像素再滚：慢档要能低到 0.1px/tick 那种。"""
    w = _loaded(window, *_many_rows())
    w.show()
    qapp.processEvents()
    table = w.table
    bar = table.verticalScrollBar()
    bar.setValue(0)
    table._drag_pos = QPoint(10, table.viewport().height() - 1)
    table._drag_step = 0.25

    before = bar.value()
    for _ in range(3):
        table._on_drag_scroll()
    assert bar.value() == before  # 0.75px，还不够一格
    table._on_drag_scroll()
    assert bar.value() == before + 1  # 攒到 1px 才动
    assert table._drag_rest == pytest.approx(0.0)


def test_autoscroll_clears_the_sub_pixel_remainder_on_stop(window, qapp):
    """松手时零头也得清掉：留到下次拖拽，开局就多滚一下。"""
    w = _loaded(window, *_many_rows())
    w.show()
    qapp.processEvents()
    table = w.table
    table._drag_pos = QPoint(10, table.viewport().height() - 1)
    table._drag_step = 0.5
    table._on_drag_scroll()
    assert table._drag_rest == pytest.approx(0.5)

    table._stop_drag_scroll()

    assert table._drag_rest == 0.0
    assert table._drag_step == 0.0


def test_autoscroll_stops_on_drop(window, qapp, monkeypatch):
    """松手后定时器必须停：留着它，下一次拖到一半就自己滚起来了。"""
    w = _loaded(window, *_many_rows())
    w.show()
    qapp.processEvents()
    table = w.table
    table.selectRow(0)
    monkeypatch.setattr(table, "indexAt", lambda pos: QModelIndex())
    table.dragMoveEvent(
        QDragMoveEvent(QPoint(10, 2), Qt.MoveAction, QMimeData(), Qt.LeftButton, Qt.NoModifier)
    )
    assert table._drag_scroll.isActive()

    table.dropEvent(
        QDropEvent(QPoint(10, 2), Qt.MoveAction, QMimeData(), Qt.LeftButton, Qt.NoModifier)
    )

    assert not table._drag_scroll.isActive()
    assert table._drag_pos is None


def test_drop_hint_is_painted(window, qapp):
    """那条横线是真画出来了：有落点和没落点的截图得不一样。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    w.show()  # 没显示过就没有可视区，画不出东西
    qapp.processEvents()
    plain = w.table.viewport().grab().toImage()

    w.table._set_drop_hint(1)
    hinted = w.table.viewport().grab().toImage()

    assert hinted != plain


def test_drop_event_reports_target_and_leaves_cells_alone(window, monkeypatch):
    """dropEvent 只算落点、发信号，自己一行都不搬。

    "Qt 会不会顺手把源行删掉"只能在真实拖拽里才会发生（本类靠 startDrag 里
    自己起 QDrag 绕开它），这里退一步，守住"表格行数不变"这条底线。
    """
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))
    w.table.selectRow(0)
    monkeypatch.setattr(w.table, "indexAt", lambda pos: w.table.model().index(1, 0))
    monkeypatch.setattr(w.table, "visualRect", lambda index: ROW1_RECT)  # 落在下半格
    mime = QMimeData()  # 得留个引用：QDropEvent 只存指针，不接管所有权
    event = QDropEvent(
        QPoint(10, ROW1_RECT.bottom()), Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier
    )

    w.table.dropEvent(event)

    assert event.isAccepted()
    assert w.table._drop_at is None  # 松手后提示要收掉
    assert w.table.rowCount() == 3
    assert _ids(w) == ["10000000002", "10000008780", "10000000003"]


def test_drop_event_requires_a_selection(window, monkeypatch):
    """没选中任何行就没什么可挪的，事件退回给 Qt。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    w.table.clearSelection()
    mime = QMimeData()
    event = QDropEvent(QPoint(10, 10), Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier)

    w.table.dropEvent(event)

    assert not event.isAccepted()
    assert _ids(w) == ["10000008780", "10000000002"]


def test_start_drag_carries_model_mime_and_keeps_rows(window, qapp, monkeypatch):
    """自己起的那个拖拽带着模型认得的 mime，且一行都不动。

    真拖一遍要点住鼠标、走进 Qt 的拖拽循环，测试里跑不了；这里把 exec_ 换掉，
    只验"起出来的是个什么样的拖拽"，不跑那圈循环。
    """
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))
    w.show()  # 取拖拽小图要用到真实几何
    qapp.processEvents()
    w.table.selectRow(1)
    made = []

    def fake_exec(drag, *args, **kwargs):
        made.append((drag.mimeData(), drag.pixmap()))
        return Qt.IgnoreAction

    monkeypatch.setattr(QDrag, "exec_", fake_exec)
    w.table.startDrag(Qt.MoveAction)

    assert len(made) == 1
    mime, pixmap = made[0]
    assert mime is not None
    assert mime.hasFormat(w.table.model().mimeTypes()[0])  # 有它 Qt 那边才 canDrop
    assert not pixmap.isNull()
    assert w.table.rowCount() == 3
    assert _ids(w) == ["10000008780", "10000000002", "10000000003"]


def test_start_drag_without_selection_does_nothing(window, monkeypatch):
    """没选中行时不起拖拽。"""
    w = _loaded(window, ("10000008780", "甲"))
    w.table.clearSelection()
    made = []
    monkeypatch.setattr(QDrag, "exec_", lambda drag, *a, **k: made.append(drag))

    w.table.startDrag(Qt.MoveAction)

    assert made == []


def test_reorder_uses_whole_selection(window, monkeypatch):
    """多选时整块一起挪，块内保持原顺序。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))
    # selectRow 会顶掉上一次的选择，多选得用 setRangeSelected
    w.table.setRangeSelected(QTableWidgetSelectionRange(0, 0, 1, w.table.columnCount() - 1), True)
    monkeypatch.setattr(w.table, "indexAt", lambda pos: QModelIndex())  # 落在空白区
    mime = QMimeData()
    event = QDropEvent(QPoint(10, 10), Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier)

    w.table.dropEvent(event)

    assert _ids(w) == ["10000000003", "10000008780", "10000000002"]


def test_thumbnails_are_reused_across_redraws(window, monkeypatch):
    """下过的缩略图存起来复用：重画表格（拖拽排序、增删）不再重下一遍。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.store.upsert_item("10000008780", "甲", "https://example.test/a.png")
    w.store.upsert_item("10000000002", "乙", "https://example.test/b.png")
    fetched = []
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: fetched.append(url))

    w.LoadWatchlist(w.watchlist_path)
    assert len(fetched) == 2  # 缓存里没有，两张都得下

    for url in ("https://example.test/a.png", "https://example.test/b.png"):
        pixmap = QPixmap(8, 8)  # 假装两张图都下载回来了
        pixmap.fill(Qt.red)
        w.OnImageFetched(url, pixmap)

    fetched.clear()
    w.RenderTable()
    assert fetched == []
    assert not w.table.item(0, app_module.COL_IMG).icon().isNull()


# ---------------- 序号 ----------------


def _numbers(w):
    """表格里各行的序号文本，按表格顺序。"""
    header = w.table.verticalHeader()
    return [header.model().headerData(row, Qt.Vertical) for row in range(w.table.rowCount())]


def test_row_numbers_start_at_one(window):
    """序号从 1 数起，与行序一一对应。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))

    assert _numbers(w) == ["1", "2", "3"]
    # 用例里窗口不 show()，isVisible() 恒为假；isVisibleTo 问的是"父窗口露出来时它露不露"
    assert w.table.verticalHeader().isVisibleTo(w.table)


def test_row_numbers_stand_for_the_position_not_the_item(window):
    """序号是"第几行"，不是"这件商品的编号"：重排后要重编一遍。

    不重编的话序号会跟着商品走，变成 3 1 2 这种跳号。
    """
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))

    w.OnRowsDropped([2], 0)  # 把「丙」拖到最前面

    assert _ids(w) == ["10000000003", "10000008780", "10000000002"]
    assert _numbers(w) == ["1", "2", "3"]


def test_row_numbers_shrink_with_the_list(window, monkeypatch):
    """删行后序号得跟着缩短——setRowCount 会把序号清空，靠重画补回来。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))
    w.table.setRangeSelected(QTableWidgetSelectionRange(2, 0, 2, w.table.columnCount() - 1), True)
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))

    w.OnDeleteSelected()

    assert _numbers(w) == ["1", "2"]


def test_row_numbers_clear_with_the_list(window, data_files):
    """换成空清单后不该残留上一份清单的序号。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    (data_files / "watchlist.txt").write_text("", encoding="utf-8")

    w.LoadWatchlist(w.watchlist_path)

    assert w.rows == []
    assert _numbers(w) == []


def test_row_number_width_grows_with_the_digits(window):
    """序号涨到两位数时槽要跟着变宽，否则数字会被截掉一半。"""
    w = _loaded(window, *[(f"1000000000{i}", f"商品{i}") for i in range(9)])
    one_digit = w.table.verticalHeader().width()

    w2 = _loaded(window, *[(f"1000000000{i}", f"商品{i}") for i in range(12)])

    assert _numbers(w2)[-1] == "12"
    assert w2.table.verticalHeader().width() > one_digit


# ---------------- 主题 ----------------


def test_switch_theme_persists_choice(window, qapp):
    """切主题：立即生效、写进设置，下次启动沿用（不再跟随系统）。"""
    w = window()
    start = w.dark

    w.SwitchTheme(not w.dark)
    assert w.dark is not start
    assert w.store.get_setting("theme") == ("dark" if w.dark else "light")
    assert qapp.styleSheet() == (theme.DARK_QSS if w.dark else theme.LIGHT_QSS)

    w2 = window()  # 同一个临时库：新窗口应当沿用刚才的选择
    assert w2.dark is w.dark


def test_apply_theme_installs_tooltip_delay(window, qapp, monkeypatch):
    """应用主题时顺带拉长悬停提示的延时（样式表管不到，得走样式提示）。"""
    installed = []
    monkeypatch.setattr(theme, "install_tooltip_delay", installed.append)

    w = window()
    assert installed[-1] is qapp  # 建窗口时就装上了

    w.SwitchTheme(not w.dark)
    assert installed[-1] is qapp  # 切主题时再装一次也无妨（装过就跳过）


# ---------------- 设置窗口 ----------------


def _button_row(window):
    """按钮行那个 QHBoxLayout：设置按钮就在这一排里。"""
    layout = window.centralWidget().layout()
    for index in range(layout.count()):
        bar = layout.itemAt(index).layout()
        if bar is not None and bar.indexOf(window.btn_settings) >= 0:
            return bar
    raise AssertionError("按钮行里没找到设置按钮")


def _accept(monkeypatch, edits=None, boxes=None):
    """让设置窗口的「确定」直接兑现：改完这几个控件就返回 Accepted。

    模态窗口在测试里没人点，所以拦下 exec_（办法同 QMessageBox 那一组）。
    edits 是输入框（键 -> 文本），boxes 是复选框（键 -> 勾没勾）。
    """
    edits = edits or {}
    boxes = boxes or {}

    def _exec_(dialog):
        for key, text in edits.items():
            dialog.editors[key].setText(text)
        for key, checked in boxes.items():
            dialog.checkboxes[key].setChecked(checked)
        dialog.OnAccept()        # 真按「确定」时按钮走的就是它（校验也在里头）
        return dialog.result()   # 有不合格的项就停在「取消」上，跟真弹窗一个结果

    monkeypatch.setattr(settings.SettingsDialog, "exec_", _exec_)


def _cancel(monkeypatch):
    """让设置窗口返回「取消」，并照着真人的做法勾了一堆东西再取消。"""
    def _exec_(dialog):
        box = dialog.checkboxes[settings.THEME_KEY]
        box.setChecked(not box.isChecked())
        dialog.editors["poll_interval_seconds"].setText("99")
        dialog.checkboxes["auto_poll_enabled"].setChecked(True)
        return QDialog.Rejected

    monkeypatch.setattr(settings.SettingsDialog, "exec_", _exec_)


def test_settings_button_sits_at_the_right_end_of_the_button_row(window):
    """设置按钮在按钮行最右边：状态栏那截字紧挨着它左边。"""
    w = window()
    row = _button_row(w)
    widgets = [row.itemAt(i).widget() for i in range(row.count())]

    assert w.btn_settings.text() == "设置"
    assert widgets[-1] is w.btn_settings
    assert widgets[-2] is w.progress_label  # 状态栏就在它前面，隔着的只有伸缩位


def test_settings_button_drops_the_old_theme_button(window):
    """主题按钮并进设置窗口了，按钮行上不再单留一个。"""
    w = window()
    labels = [
        widget.text()
        for widget in (w.btn_add, w.btn_delete, w.btn_refresh_list, w.btn_fetch,
                       w.btn_fetch_new, w.btn_pause, w.btn_stop, w.btn_settings)
    ]

    assert not hasattr(w, "btn_theme")
    assert "暗色模式" not in labels and "浅色模式" not in labels


def test_settings_ok_writes_only_the_changed_keys(window, data_files, monkeypatch):
    """按确定：只把改过的项写回 config.toml，没碰的项连行都不重写一遍。"""
    original = ("# 这是我自己的注释\n"
                "poll_interval_seconds = 2\n"
                "request_timeout_seconds = 8\n")
    w = window("10000008780\n", config_toml=original)
    _accept(monkeypatch, edits={"poll_interval_seconds": "5"})

    w.OnOpenSettings()

    written = (data_files / "config.toml").read_text(encoding="utf-8")
    assert "poll_interval_seconds = 5" in written
    assert "request_timeout_seconds = 8" in written
    assert "# 这是我自己的注释" in written
    assert w.config["poll_interval_seconds"] == 5.0
    assert w.config["request_timeout_seconds"] == 8.0
    assert w.progress_label.text() == "设置已保存：1 项已写入 config.toml"


def test_settings_ok_with_nothing_changed_does_not_touch_the_file(
    window, data_files, monkeypatch,
):
    """什么都没改就按确定：文件一个字节都不动，状态栏说一声没改动。"""
    original = "poll_interval_seconds = 2\n"
    w = window("10000008780\n", config_toml=original)
    _accept(monkeypatch)

    w.OnOpenSettings()

    assert (data_files / "config.toml").read_text(encoding="utf-8") == original
    assert w.progress_label.text() == "设置已保存：没有改动"


def test_settings_cancel_changes_nothing(window, data_files, monkeypatch, qapp):
    """取消：勾了主题也好、改了数也好，一样都不生效，文件也不动。"""
    original = "poll_interval_seconds = 2\n"
    w = window("10000008780\n", config_toml=original)
    start = w.dark
    sheet = qapp.styleSheet()
    _cancel(monkeypatch)

    w.OnOpenSettings()

    assert (data_files / "config.toml").read_text(encoding="utf-8") == original
    assert w.config["poll_interval_seconds"] == 2.0
    assert not w.auto_poll_timer.isActive()
    assert w.dark is start
    assert qapp.styleSheet() == sheet          # 界面颜色没被预览动过
    assert w.store.get_setting("theme") is None
    assert "设置已保存" not in w.progress_label.text()


def test_settings_ok_records_the_theme(window, data_files, monkeypatch, qapp):
    """主题也勾着改了：按确定才换，并连同配置一起记下来，下次启动沿用。"""
    w = window("10000008780\n", config_toml="poll_interval_seconds = 2\n")
    start = w.dark
    _accept(monkeypatch, edits={"poll_interval_seconds": "5"},
            boxes={settings.THEME_KEY: not start})

    w.OnOpenSettings()

    assert w.dark is not start
    assert qapp.styleSheet() == (theme.DARK_QSS if w.dark else theme.LIGHT_QSS)
    assert w.store.get_setting("theme") == ("dark" if w.dark else "light")
    assert w.progress_label.text() == "设置已保存：1 项已写入 config.toml、主题已记下"


def test_settings_apply_the_highlight_at_once(window, monkeypatch):
    """成交高亮那两处是启动时算好存下来的：改完当场重算，不用重启。"""
    w = window("10000008780\n", config_toml="deal_highlight_within_hours = 24\n")
    _accept(monkeypatch, edits={"deal_highlight_within_hours": "0",
                                "deal_highlight_color": "#123456"})

    w.OnOpenSettings()

    assert w.deal_highlight_seconds == 0
    assert w.deal_highlight_brush.color().name() == theme.deal_highlight_color(
        "#123456"
    ).name()


def test_settings_reschedule_the_auto_poll_timer(window, monkeypatch):
    """自动抓取的开关、间隔和核对间隔：定时器当场重挂，状态字跟着换。"""
    w = window("10000008780\n", config_toml="auto_poll_enabled = false\n")
    assert not w.auto_poll_timer.isActive()
    _accept(monkeypatch,
            edits={"auto_poll_interval_minutes": "15",
                   "auto_poll_wake_seconds": "90"},
            boxes={"auto_poll_enabled": True})

    w.OnOpenSettings()

    assert w.auto_poll_timer.isActive()
    assert 898 < _due_in(w) <= 900  # 15 分钟
    assert w.auto_poll_timer.interval() == w.AutoPollWakeMs() == 90_000
    assert w.auto_poll_label.text() == "自动：15 分钟 / 全部"


def test_settings_stops_the_auto_poll_timer_when_switched_off(window, monkeypatch):
    """本来是开着的，改完关掉：挂着的那一拍要摘掉，别让它再跑一轮。"""
    w = window("10000008780\n",
               config_toml="auto_poll_enabled = true\nauto_poll_interval_minutes = 30\n")
    assert w.auto_poll_timer.isActive()
    _accept(monkeypatch, boxes={"auto_poll_enabled": False})

    w.OnOpenSettings()

    assert not w.auto_poll_timer.isActive()
    assert w.auto_poll_due is None
    assert w.auto_poll_due_wall is None
    assert w.auto_poll_label.text() == app_module.AUTO_POLL_OFF_TEXT


def test_settings_refresh_the_tooltips_that_quote_config(window, monkeypatch):
    """提示文字里写着配置的，改完要重拼——不然按钮上还是老间隔。"""
    w = window("10000008780\n", config_toml="poll_interval_seconds = 2\n")
    _accept(monkeypatch,
            edits={"poll_interval_seconds": "7",
                   "detail_url_template": "https://example.test/new?clusterId={clusterId}"})

    w.OnOpenSettings()

    assert "7 秒" in w.btn_fetch.toolTip()
    assert "https://example.test/new?clusterId={clusterId}" in (
        w.table.horizontalHeaderItem(app_module.COL_LINK).toolTip()
    )


def test_settings_write_failure_changes_nothing(
    window, data_files, monkeypatch, msgboxes, qapp,
):
    """写不进去（只读、盘满）：一份都别生效，主题也不换，并说明白怎么回事。"""
    original = "poll_interval_seconds = 2\n"
    w = window("10000008780\n", config_toml=original)
    start = w.dark
    sheet = qapp.styleSheet()
    _accept(monkeypatch, edits={"poll_interval_seconds": "5"},
            boxes={settings.THEME_KEY: not start})

    def _boom(changes, path=None):
        raise OSError("磁盘只读")

    monkeypatch.setattr(config, "save_config", _boom)
    w.OnOpenSettings()

    assert w.config["poll_interval_seconds"] == 2.0
    assert w.dark is start
    assert qapp.styleSheet() == sheet
    assert (data_files / "config.toml").read_text(encoding="utf-8") == original
    assert w.store.get_setting("theme") is None
    assert msgboxes[-1]["kind"] == "warning"
    assert "磁盘只读" in msgboxes[-1]["text"]


# ---------------- 缩略图 ----------------


def test_image_ready_sets_icon(window, monkeypatch):
    """图片线程回传后给整行装上图标；没人等的那张图不抛异常。"""
    w = window("10000008780\n")
    w.store.upsert_item("10000008780", "甲", "https://img.test/a.jpg")
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda key, url: None)
    w.LoadWatchlist(w.watchlist_path)
    pixmap = QPixmap(8, 8)
    pixmap.fill(Qt.red)

    w.OnImageFetched("https://img.test/a.jpg", pixmap)
    assert not w.table.item(0, app_module.COL_IMG).icon().isNull()

    w.OnImageFetched("https://img.test/nobody-waits.png", pixmap)  # 不抛异常即通过


def test_thumbnail_comes_from_the_disk_cache(window, monkeypatch, png_bytes):
    """盘里存过就直接贴，一个请求都不发（这就是重启后图标立刻出现的那条路）。"""
    w = window("10000008780\n")
    w.store.upsert_item("10000008780", "甲", "https://img.test/a.jpg")
    url = "https://img.test/a.jpg" + app_module.IMAGE_SUFFIX
    thumbs.save(url, png_bytes)
    fetched = []
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda key, u: fetched.append(u))

    w.LoadWatchlist(w.watchlist_path)

    assert fetched == []
    assert not w.table.item(0, app_module.COL_IMG).icon().isNull()


def test_broken_disk_cache_falls_back_to_the_network(window, monkeypatch, png_bytes):
    """盘上那份解不出图（半张、被改坏了）就当没缓存，仍旧去网络拿。"""
    w = window("10000008780\n")
    w.store.upsert_item("10000008780", "甲", "https://img.test/a.jpg")
    image_url = "https://img.test/a.jpg"
    thumbs.save(image_url + app_module.IMAGE_SUFFIX, b"<html>not an image</html>")
    fetched = []
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda key, u: fetched.append(u))

    w.LoadWatchlist(w.watchlist_path)

    assert fetched == [image_url + app_module.IMAGE_SUFFIX]
    assert w.table.item(0, app_module.COL_IMG).icon().isNull()  # 还没回来，先留白


def test_one_image_shared_by_two_rows_is_fetched_once(window, monkeypatch):
    """两个商品用同一张图：只发一个请求，回来时两行都贴上（行号只是"贴哪儿"）。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    shared = "https://img.test/same.jpg"
    w.store.upsert_item("10000008780", "甲", shared)
    w.store.upsert_item("10000000002", "乙", shared)
    fetched = []
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda key, url: fetched.append((key, url)))
    w.LoadWatchlist(w.watchlist_path)

    assert fetched == [(shared, shared + app_module.IMAGE_SUFFIX)]

    pixmap = QPixmap(8, 8)
    pixmap.fill(Qt.red)
    w.OnImageFetched(shared, pixmap)

    for row in (0, 1):
        assert not w.table.item(row, app_module.COL_IMG).icon().isNull()


def test_a_late_thumbnail_does_not_land_on_the_wrong_row(window, monkeypatch):
    """下载期间表格重排过：迟到的图按地址核对，不往挪了位的行上贴。

    行号是"贴哪儿"的临时坐标，商品一排序就作废。不核对的话，甲商品的图会贴到
    乙商品上，还会被 icons 按错的地址记住——落了盘就是永久错图。
    """
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.store.upsert_item("10000008780", "甲", "https://img.test/a.jpg")
    w.store.upsert_item("10000000002", "乙", "https://img.test/b.jpg")
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda key, url: None)
    w.LoadWatchlist(w.watchlist_path)

    # 甲那张图还在路上，用户先把两行调了个头（乙跑到第 0 行）
    w.watch_entries.reverse()
    w.RebuildRows()

    pixmap = QPixmap(8, 8)
    pixmap.fill(Qt.red)
    w.OnImageFetched("https://img.test/a.jpg", pixmap)

    assert w.rows[0]["entry"].name == "乙"
    assert w.table.item(0, app_module.COL_IMG).icon().isNull()  # 第 0 行现在是乙，不该贴
    assert not w.table.item(1, app_module.COL_IMG).icon().isNull()  # 甲挪到这儿了，贴这儿


def test_failed_thumbnail_is_retried_on_the_next_redraw(window, monkeypatch):
    """下载失败要清掉等待表：否则这张图往后重画也不肯再请求，永远留白。"""
    w = window("10000008780\n")
    w.store.upsert_item("10000008780", "甲", "https://img.test/a.jpg")
    fetched = []
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda key, url: fetched.append(url))
    w.LoadWatchlist(w.watchlist_path)
    assert len(fetched) == 1

    w.OnImageFailed("https://img.test/a.jpg")
    w.RenderTable()

    assert len(fetched) == 2


def test_image_fetcher_emits_downloaded_pixmap(qapp, png_bytes, wait_until, monkeypatch):
    """ImageFetcher 下载成功时通过信号回传 QPixmap。"""

    class _Resp:
        content = png_bytes

    monkeypatch.setattr(net, "get", lambda url, timeout=None: _Resp().content)
    fetcher = app_module.ImageFetcher()
    got = []
    fetcher.fetched.connect(lambda row, pixmap: got.append((row, pixmap)))

    fetcher.fetch(3, "https://example.test/x.png@96w_96h_85q.webp")

    assert wait_until(lambda: got, timeout=5)
    row, pixmap = got[0]
    assert row == 3
    assert not pixmap.isNull()


def test_image_fetcher_survives_download_failure(qapp, wait_until):
    """下载失败（conftest 已把网络堵死）时静默放弃。"""
    fetcher = app_module.ImageFetcher()
    got = []
    fetcher.fetched.connect(lambda row, pixmap: got.append(row))

    fetcher.fetch(0, "https://example.test/broken.png")

    time.sleep(0.2)  # 给线程一点时间跑完那条注定失败的下载
    qapp.processEvents()
    assert got == []


def test_image_fetcher_ignores_a_repeated_request(qapp, wait_until, monkeypatch):
    """同一对 (key, url) 只下一次：重画表格会把每张图再要一遍。"""
    called = []
    monkeypatch.setattr(
        net, "get", lambda url, timeout=None: called.append(url) or b""
    )
    fetcher = app_module.ImageFetcher(workers=1)
    failed = []
    fetcher.failed.connect(failed.append)

    for _ in range(3):
        fetcher.fetch(5, "https://example.test/a.png")
    fetcher.fetch(5, "https://example.test/b.png")  # 换了个地址，是另一件事

    assert wait_until(lambda: len(failed) == 2, timeout=5)  # 空字节解不出图，都走失败
    assert called == ["https://example.test/a.png", "https://example.test/b.png"]


def test_image_fetcher_runs_at_most_workers_at_a_time(qapp, wait_until, monkeypatch):
    """同时最多 workers 张：几百个线程各自跟 CDN 握手会互相拖垮。"""
    release = threading.Event()
    lock = threading.Lock()
    running = []
    peak = []

    def _get(url, timeout=None):
        with lock:
            running.append(url)
            peak.append(len(running))
        release.wait(10)
        with lock:
            running.remove(url)
        return b""

    monkeypatch.setattr(net, "get", _get)
    fetcher = app_module.ImageFetcher(workers=3)
    failed = []
    fetcher.failed.connect(failed.append)

    for i in range(10):
        fetcher.fetch(i, f"https://example.test/{i}.png")

    assert wait_until(lambda: max(peak or [0]) == 3, timeout=5)
    release.set()
    assert wait_until(lambda: len(failed) == 10, timeout=10)
    assert max(peak) == 3  # 第四个没挤进来


def test_image_fetcher_stops_quietly(qapp, monkeypatch):
    """收尾之后一张都不回包：窗口都销毁了，信号再送过去就是 abort 进程。"""
    inflight = threading.Event()
    started = threading.Event()

    def _get(url, timeout=None):
        started.set()
        inflight.wait(10)
        return b""

    monkeypatch.setattr(net, "get", _get)
    fetcher = app_module.ImageFetcher(workers=1)
    got = []
    fetcher.fetched.connect(lambda key, pixmap: got.append(key))
    failed = []
    fetcher.failed.connect(failed.append)

    fetcher.fetch(1, "https://example.test/a.png")
    assert started.wait(5)  # 这一张正在路上
    fetcher.stop()
    inflight.set()  # 现在让它跑完，看它还发不发信号

    time.sleep(0.2)
    qapp.processEvents()
    assert got == [] and failed == []

    fetcher.fetch(2, "https://example.test/b.png")  # 停了之后也不再接活儿
    time.sleep(0.1)
    qapp.processEvents()
    assert got == [] and failed == []


def test_image_fetcher_hands_the_bytes_to_the_cache(
    qapp, wait_until, monkeypatch, png_bytes
):
    """给了 cache 就把下回来的字节交它存一份（缩略图落盘的那一步）。"""
    monkeypatch.setattr(net, "get", lambda url, timeout=None: png_bytes)
    saved = []
    fetcher = app_module.ImageFetcher(cache=lambda url, data: saved.append((url, data)))
    got = []
    fetcher.fetched.connect(lambda key, pixmap: got.append(key))

    url = "https://example.test/a.png@96w_96h_85q.webp"
    fetcher.fetch("k", url)

    # 存盘在发信号之前，两件事都得等到（信号是排队送过来的，得转事件循环）
    assert wait_until(lambda: saved and got, timeout=5)
    assert saved == [(url, png_bytes)]
    assert got == ["k"]


def test_image_fetcher_reports_download_failure(qapp, wait_until):
    """下载不了要说一声（大图那头靠它把「正在加载」换成失败文案）。"""
    fetcher = app_module.ImageFetcher()
    failed = []
    fetcher.failed.connect(failed.append)

    fetcher.fetch(7, "https://example.test/broken.png")

    assert wait_until(lambda: failed)
    assert failed == [7]


def test_image_fetcher_reports_a_response_that_is_not_an_image(
    qapp, wait_until, monkeypatch
):
    """200 也可能不是图（CDN 出错时回一页 HTML）：一样算失败。"""

    class _Resp:
        content = b"<html>not an image</html>"

    monkeypatch.setattr(net, "get", lambda url, timeout=None: _Resp().content)
    fetcher = app_module.ImageFetcher()
    failed = []
    fetcher.failed.connect(failed.append)

    fetcher.fetch(0, "https://example.test/nope.png")

    assert wait_until(lambda: failed)
    assert failed == [0]


# ---------------- 双击看大图 ----------------


def _row_with_image(w, monkeypatch, image_url="https://img.test/a.jpg", name="甲"):
    """备一行缓存里有缩略图的商品，返回记录大图请求的列表（线程挡掉，只看请求）。"""
    w.store.upsert_item("10000008780", name, image_url)
    w.LoadWatchlist(w.watchlist_path)
    requested = []
    monkeypatch.setattr(
        w.preview_fetcher, "fetch", lambda key, url: requested.append((key, url))
    )
    return requested


def test_thumbnail_cell_hints_at_the_double_click(window):
    """双击这个动作没有可见的入口，缩略图格的提示里得说一句。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    assert w.table.item(0, app_module.COL_IMG).toolTip() == "双击查看大图"


def test_double_clicking_a_thumbnail_opens_the_big_image(window, monkeypatch):
    """双击缩略图：开窗 + 按 480w 后缀去下大图（不是把 96 的缩略图放大）。"""
    w = window("10000008780 | 甲\n")
    requested = _row_with_image(w, monkeypatch)

    dialog = w.PreviewRow(0)

    assert requested == [(1, "https://img.test/a.jpg" + app_module.PREVIEW_SUFFIX)]
    assert dialog.windowTitle() == "甲"
    assert dialog.isModal() is False  # 看图的当口还想顺手点点表格
    assert dialog.label.text() == app_module.PREVIEW_LOADING_TEXT
    assert dialog.isVisible()


def test_double_clicking_another_column_opens_nothing(window, monkeypatch):
    """别的格子双击另有用途（比如拖列宽），别顺手弹出大图。"""
    w = window("10000008780 | 甲\n")
    requested = _row_with_image(w, monkeypatch)

    w.OnCellDoubleClick(0, app_module.COL_IMG)
    assert len(requested) == 1

    w.OnCellDoubleClick(0, app_module.COL_PRICE)
    w.OnCellDoubleClick(0, app_module.COL_NAME)

    assert len(requested) == 1  # 只有缩略图那一下发起了请求


def test_preview_shows_the_downloaded_image(window, monkeypatch):
    """大图回来后贴进窗口，并记下来供下次复用。"""
    w = window("10000008780 | 甲\n")
    _row_with_image(w, monkeypatch)
    dialog = w.PreviewRow(0)
    pixmap = QPixmap(app_module.PREVIEW_SIZE, app_module.PREVIEW_SIZE)
    pixmap.fill(Qt.red)

    w.OnPreviewFetched(1, pixmap)

    assert dialog.label.pixmap() is not None
    assert not dialog.label.pixmap().isNull()
    assert dialog.label.text() == ""
    assert w.previews == {}  # 已经贴上了，不用再等
    assert w.preview_images["https://img.test/a.jpg"] is pixmap


def test_second_look_reuses_the_downloaded_image(window, monkeypatch):
    """同一件商品再看一次不再下一遍：大图有 30 多 KB，没必要反复拉。"""
    w = window("10000008780 | 甲\n")
    requested = _row_with_image(w, monkeypatch)
    w.PreviewRow(0)
    pixmap = QPixmap(app_module.PREVIEW_SIZE, app_module.PREVIEW_SIZE)
    pixmap.fill(Qt.red)
    w.OnPreviewFetched(1, pixmap)

    dialog = w.PreviewRow(0)

    assert requested == [(1, "https://img.test/a.jpg" + app_module.PREVIEW_SUFFIX)]
    assert not dialog.label.pixmap().isNull()  # 一开窗就是图，不经过「正在加载」
    assert dialog.label.text() == ""


def test_preview_comes_from_the_disk_cache(window, monkeypatch, png_bytes):
    """看过的图落盘了：内存缓存空着（等于重启一次）也直接贴盘里的，不下网。"""
    w = window("10000008780 | 甲\n")
    requested = _row_with_image(w, monkeypatch)
    thumbs.save("https://img.test/a.jpg" + app_module.PREVIEW_SUFFIX, png_bytes)

    dialog = w.PreviewRow(0)

    assert requested == []
    assert dialog.label.text() == ""
    assert not dialog.label.pixmap().isNull()
    assert w.preview_images["https://img.test/a.jpg"] is not None


def test_bad_cached_preview_falls_back_to_the_network(window, monkeypatch):
    """盘里那份解不出图（坏文件）就当没缓存，照常去下，回来会覆盖它。"""
    w = window("10000008780 | 甲\n")
    requested = _row_with_image(w, monkeypatch)
    thumbs.save(
        "https://img.test/a.jpg" + app_module.PREVIEW_SUFFIX,
        b"<html>not an image</html>",
    )

    dialog = w.PreviewRow(0)

    assert requested == [(1, "https://img.test/a.jpg" + app_module.PREVIEW_SUFFIX)]
    assert dialog.label.text() == app_module.PREVIEW_LOADING_TEXT


def test_downloaded_preview_is_saved_to_disk(window, wait_until, monkeypatch, png_bytes):
    """大图下回来顺手落一份到盘里：关掉程序再开也不用重新拉。"""
    w = window("10000008780 | 甲\n")
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda key, url: None)
    w.store.upsert_item("10000008780", "甲", "https://img.test/a.jpg")
    w.LoadWatchlist(w.watchlist_path)
    monkeypatch.setattr(net, "get", lambda url, timeout=None: png_bytes)

    dialog = w.PreviewRow(0)

    assert wait_until(lambda: dialog.label.pixmap() is not None, timeout=5)
    assert thumbs.load("https://img.test/a.jpg" + app_module.PREVIEW_SUFFIX) == png_bytes


def test_a_cached_big_image_is_not_mistaken_for_a_thumbnail(window, monkeypatch, png_bytes):
    """两种尺寸共用一个目录但 key 不同：盘里有大图，表格那格仍去下 96 那张。"""
    w = window("10000008780 | 甲\n")
    fetched = []
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda key, url: fetched.append(url))
    monkeypatch.setattr(w.preview_fetcher, "fetch", lambda key, url: None)
    thumbs.save("https://img.test/a.jpg" + app_module.PREVIEW_SUFFIX, png_bytes)
    w.store.upsert_item("10000008780", "甲", "https://img.test/a.jpg")
    w.LoadWatchlist(w.watchlist_path)

    assert fetched == ["https://img.test/a.jpg" + app_module.IMAGE_SUFFIX]
    assert w.table.item(0, app_module.COL_IMG).icon().isNull()


def test_preview_failure_says_so_instead_of_loading_forever(window, monkeypatch):
    """大图下不下来时窗口里要有个交代，不能一直挂着「正在加载大图…」。"""
    w = window("10000008780 | 甲\n")
    _row_with_image(w, monkeypatch)
    dialog = w.PreviewRow(0)

    w.OnPreviewFailed(1)

    assert dialog.label.text() == app_module.PREVIEW_FAILED_TEXT
    assert w.previews == {}


def test_closing_a_preview_before_the_image_arrives_drops_it(window, monkeypatch):
    """等图的时候把窗口关了：图回来就丢掉，不往已销毁的窗口上贴。"""
    w = window("10000008780 | 甲\n")
    _row_with_image(w, monkeypatch)
    dialog = w.PreviewRow(0)

    dialog.close()
    assert w.previews == {}  # 关窗即摘牌

    pixmap = QPixmap(app_module.PREVIEW_SIZE, app_module.PREVIEW_SIZE)
    pixmap.fill(Qt.red)
    w.OnPreviewFetched(1, pixmap)  # 不抛异常即通过

    assert w.preview_images == {}  # 没人看的大图不值得占内存


def test_preview_result_for_an_unknown_request_is_ignored(window, monkeypatch):
    """回包认不出是谁要的（号码对不上）就当没收到。"""
    w = window("10000008780 | 甲\n")
    _row_with_image(w, monkeypatch)
    pixmap = QPixmap(4, 4)

    w.OnPreviewFetched(99, pixmap)
    w.OnPreviewFailed(99)  # 不抛异常即通过

    assert w.preview_images == {}


def test_preview_without_a_thumbnail_tells_the_user(window):
    """还没抓到缩略图的行双击不出窗口，只在状态栏说一句。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    assert w.PreviewRow(0) is None

    assert app_module.NO_THUMBNAIL_TEXT in w.progress_label.text()
    assert w.previews == {}


# ---------------- 预览窗口的放大 ----------------
#
# 这几条得让窗口真 show 出来：可视区尺寸和滚动条 range 都是滚动区排版时才算的，
# 光 _Update 一遍量到的全是旧值，铺满和居中都验不了。窗口尺寸只给个大概值，真正
# 铺多大由布局和滚动条决定，所以断言都拿量到的可视区来推，不写死像素。


@pytest.fixture
def preview(qapp):
    """造预览窗口的工厂：按真机那样开出来，用完收干净。

    with_image=False 时只开窗不贴图，给「图还没回来」那几条用。
    """
    made = []

    def _make(window=(700, 760), with_image=True):
        dialog = app_module.ImagePreviewDialog("甲")
        dialog.resize(*window)
        dialog.show()
        qapp.processEvents()
        if with_image:
            pixmap = QPixmap(app_module.PREVIEW_SIZE, app_module.PREVIEW_SIZE)
            pixmap.fill(Qt.blue)
            dialog.SetImage(pixmap)
            qapp.processEvents()
        made.append(dialog)
        return dialog

    yield _make

    for dialog in made:
        dialog.close()
        dialog.deleteLater()


def _fit_side(dialog):
    """铺满时图该有多大：方图铺满可视区的短边。"""
    viewport = dialog.area.viewport().size()
    return min(viewport.width(), viewport.height())


def test_preview_window_is_not_a_fixed_size(preview):
    """窗口不再写死尺寸：默认开得比一下能看全的尺寸大，也还能接着往大拖。"""
    dialog = preview(with_image=False)

    assert dialog.maximumSize().width() > 100000  # 没被 setFixedSize 钉死
    assert dialog.minimumSize().width() == app_module.PREVIEW_MIN_SIDE
    assert dialog.size().width() > app_module.PREVIEW_MIN_SIDE  # 默认比下限大


def test_image_fills_the_viewport_by_default(preview):
    """默认那一档是铺满：图整个摊在可视区里，不是缩在一角。"""
    dialog = preview()

    shown = dialog.label.pixmap().size()
    assert shown.width() == _fit_side(dialog)
    assert shown.height() == shown.width()


def test_a_bigger_window_shows_a_bigger_image(preview, qapp):
    """窗口拖大，图跟着一起大——「放大」不只有滚轮一条路。"""
    dialog = preview()
    before = dialog.label.pixmap().width()

    dialog.resize(1100, 1160)
    qapp.processEvents()

    assert dialog.label.pixmap().width() > before
    assert dialog.label.pixmap().width() == _fit_side(dialog)  # 大完还是铺满


def test_wheel_up_zooms_in(preview):
    """往上滚放大：放完比铺满还大，大出来的部分交给滚动条。"""
    dialog = preview()
    before = dialog.label.pixmap().width()

    dialog.OnWheel(120)

    assert dialog.zoom > 1.0
    assert dialog.label.pixmap().width() > before


def test_zooming_keeps_the_middle_in_view(preview):
    """放大后视图落在正中：不然每滚一格都从左上角看起，中间那块得自己拖回去。"""
    dialog = preview()

    for _ in range(3):
        dialog.OnWheel(120)

    for bar in (dialog.area.horizontalScrollBar(), dialog.area.verticalScrollBar()):
        assert bar.maximum() > 0  # 图确实超出可视区了
        # 容一点误差：图刚撑出滚动条那一档，可视区会窄掉一条滚动条，而 range 要等
        # 排完版才是最终值，居中会差那么几像素；再往后几档就是准的
        assert abs(bar.value() - bar.maximum() // 2) <= 16


def test_wheel_down_stops_at_fit(preview):
    """往下滚最多缩回铺满：再缩就是图在窗口里越缩越小，看图时没有意义。"""
    dialog = preview()

    dialog.OnWheel(-120)
    dialog.OnWheel(-120)

    assert dialog.zoom == 1.0
    assert dialog.label.pixmap().width() == _fit_side(dialog)


def test_zoom_stops_at_the_top(preview):
    """放大有顶：720 的图撑到 4 倍往上就只剩马赛克了。"""
    dialog = preview()

    for _ in range(40):
        dialog.OnWheel(120)

    assert dialog.zoom == app_module.ZOOM_MAX


def test_wheel_before_the_image_arrives_is_ignored(preview, qapp):
    """图还没到就滚滚轮：不该炸，也不该把缩放记下来去影响后面贴上的图。"""
    dialog = preview(with_image=False)

    dialog.OnWheel(120)  # 不抛异常即通过

    assert dialog.zoom == 1.0
    pixmap = QPixmap(app_module.PREVIEW_SIZE, app_module.PREVIEW_SIZE)
    pixmap.fill(Qt.blue)
    dialog.SetImage(pixmap)
    qapp.processEvents()

    assert dialog.label.pixmap().width() == _fit_side(dialog)  # 贴上来还是铺满那一档


def test_wheel_over_the_image_is_turned_into_zoom(window):
    """滚轮得从滚动区手里抢过来做缩放，而不是让它滚滚动条。"""
    area = app_module.PreviewArea()
    got = []
    area.wheeled.connect(got.append)

    class _Wheel:
        def angleDelta(self):
            return QPoint(0, 120)

        def accept(self):
            pass

    area.wheelEvent(_Wheel())

    assert got == [120]


def _mouse(kind, local, screen, button=Qt.LeftButton, pressed=Qt.NoButton):
    """造个鼠标事件：local 是控件内坐标，screen 是屏幕坐标。

    真机上这两个数常常对不上：拖动会把控件从光标底下挪走，控件内坐标跟着滚，
    屏幕坐标不动。正因如此，拖着挪画面只认屏幕坐标。
    """
    return QMouseEvent(kind, local, screen, button, pressed, Qt.NoModifier)


def _zoom_in(dialog, notches=3):
    """滚到图明确超出可视区，好让它有的可拖。"""
    for _ in range(notches):
        dialog.OnWheel(120)


def test_dragging_the_image_moves_the_view(preview, qapp):
    """按住左键拖：画面跟着手走，往右下拖，滚动条就该往回退。"""
    dialog = preview()
    _zoom_in(dialog)
    hbar = dialog.area.horizontalScrollBar()
    vbar = dialog.area.verticalScrollBar()
    start = (hbar.value(), vbar.value())
    assert hbar.maximum() > 40  # 留得出拖的余量，别撞到两头

    at = QPoint(500, 500)
    qapp.sendEvent(dialog.label, _mouse(QEvent.MouseButtonPress, QPoint(100, 100), at))
    qapp.sendEvent(
        dialog.label,
        _mouse(QEvent.MouseMove, QPoint(100, 100), at + QPoint(40, 30), Qt.NoButton, Qt.LeftButton),
    )

    assert (start[0] - hbar.value(), start[1] - vbar.value()) == (40, 30)


def test_dragging_follows_the_screen_not_the_widget(preview, qapp):
    """拖的是屏幕位移，不是控件内坐标。

    滚动的时候控件就在光标底下挪，拿控件内坐标算位移会自己咬自己——挪一格
    又喂回下一格的基准，一拖就飞。所以控件内坐标怎么变都不该算数。
    """
    dialog = preview()
    _zoom_in(dialog)
    hbar = dialog.area.horizontalScrollBar()
    at = QPoint(500, 500)

    qapp.sendEvent(dialog.label, _mouse(QEvent.MouseButtonPress, QPoint(100, 100), at))
    before = hbar.value()
    # 光标没动，控件自己在底下挪了 40 像素
    qapp.sendEvent(
        dialog.label,
        _mouse(QEvent.MouseMove, QPoint(60, 70), at, Qt.NoButton, Qt.LeftButton),
    )

    assert hbar.value() == before  # 控件内坐标变了也当没看见

    # 光标真动了 40 像素，这回才算数
    qapp.sendEvent(
        dialog.label,
        _mouse(QEvent.MouseMove, QPoint(20, 10), at + QPoint(40, 0), Qt.NoButton, Qt.LeftButton),
    )

    assert before - hbar.value() == 40


def test_dragging_is_off_while_the_image_still_fits(preview, qapp):
    """铺满那一档没内容可挪：按下就别拦事件，光标也别给抓手。"""
    dialog = preview()
    hbar = dialog.area.horizontalScrollBar()

    press = _mouse(QEvent.MouseButtonPress, QPoint(100, 100), QPoint(500, 500))
    qapp.sendEvent(dialog.label, press)

    assert not press.isAccepted()
    assert hbar.value() == 0


def test_moving_without_pressing_does_not_pan(preview, qapp):
    """松手之后接着晃鼠标不该还在挪——不然拖完一松手，画面自己跟着走。"""
    dialog = preview()
    _zoom_in(dialog)
    hbar = dialog.area.horizontalScrollBar()
    at = QPoint(500, 500)

    qapp.sendEvent(dialog.label, _mouse(QEvent.MouseButtonPress, QPoint(100, 100), at))
    qapp.sendEvent(
        dialog.label,
        _mouse(QEvent.MouseMove, QPoint(100, 100), at + QPoint(40, 0), Qt.NoButton, Qt.LeftButton),
    )
    qapp.sendEvent(dialog.label, _mouse(QEvent.MouseButtonRelease, QPoint(100, 100), at))
    after_release = hbar.value()

    qapp.sendEvent(
        dialog.label,
        _mouse(QEvent.MouseMove, QPoint(100, 100), at + QPoint(200, 0), Qt.NoButton, Qt.LeftButton),
    )

    assert hbar.value() == after_release


def test_cursor_says_whether_the_image_can_be_dragged(preview, qapp):
    """光标说实话：铺满时是箭头，放大后张开手明示能拖，拖起来攥上，松手再张开。"""
    dialog = preview()
    viewport = dialog.area.viewport()
    at = QPoint(500, 500)

    assert viewport.cursor().shape() == Qt.ArrowCursor  # 还没超出可视区，拖不动

    _zoom_in(dialog)
    assert viewport.cursor().shape() == Qt.OpenHandCursor

    qapp.sendEvent(dialog.label, _mouse(QEvent.MouseButtonPress, QPoint(100, 100), at))
    assert viewport.cursor().shape() == Qt.ClosedHandCursor

    qapp.sendEvent(dialog.label, _mouse(QEvent.MouseButtonRelease, QPoint(100, 100), at))
    assert viewport.cursor().shape() == Qt.OpenHandCursor

    for _ in range(5):
        dialog.OnWheel(-120)
    assert viewport.cursor().shape() == Qt.ArrowCursor  # 缩回铺满，抓手收回去


# ---------------- 轮询线程 ----------------


def test_poller_emits_results_in_order_with_progress(qapp, monkeypatch, join_thread):
    """依次（非并发）轮询：每条都回传结果，进度按 1/2、2/2 递增。"""
    log = []
    monkeypatch.setattr(
        client,
        "fetch_cluster",
        _fetch_by_id({"1": raw_ok(name="甲"), "2": raw_ok(name="乙")}, log),
    )
    thread = app_module.PollerThread(_tasks(["1", "2"]), 0.01, 0.01, 1.0)
    results, progress, done = [], [], []
    thread.result_ready.connect(lambda row, res: results.append((row, res["name"])))
    thread.progress_changed.connect(lambda cur, total: progress.append((cur, total)))
    thread.finished_all.connect(lambda: done.append(True))

    thread.start()
    assert join_thread(thread)

    assert results == [(0, "甲"), (1, "乙")]
    assert progress == [(1, 2), (2, 2)]
    assert done == [True]
    assert log == ["1", "2"]


def test_poller_looks_up_the_shop_once_per_item_id(qapp, monkeypatch, join_thread):
    """店铺按 itemsId 查一次：同一件主商品对应好几个 cluster 时也只问一次。"""
    shop_calls = []

    def _fake_item(item_id, timeout=None):
        shop_calls.append(item_id)
        return item_payload(merchant_id=4141564, shop_name="Vsinger官方旗舰店")

    resp = raw_ok(name="甲")
    resp["data"]["reportParams"] = {"item_id": "13662015", "sku_id": "1"}
    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"1": resp, "2": resp}))

    thread = app_module.PollerThread(
        _tasks(["1", "2"]), 0.01, 0.01, 1.0,
        shop_item_ids={"1": None, "2": None}, fetch_item=_fake_item,
    )
    results = []
    thread.result_ready.connect(lambda row, res: results.append(res))

    thread.start()
    assert join_thread(thread)

    assert shop_calls == ["13662015"]
    assert [r["shop"]["name"] for r in results] == ["Vsinger官方旗舰店"] * 2
    assert all(r["shop"]["self"] is False for r in results)


def test_poller_skips_the_shop_when_the_item_id_is_unchanged(qapp, monkeypatch, join_thread):
    """缓存里那份店铺对应的 itemsId 没变就不再问（店铺几乎不变，省一次请求）。"""
    shop_calls = []

    def _fake_item(item_id, timeout=None):
        shop_calls.append(item_id)
        return item_payload(merchant_id=0)

    resp = raw_ok(name="甲")
    resp["data"]["reportParams"] = {"item_id": "13662015"}
    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"1": resp}))

    thread = app_module.PollerThread(
        _tasks(["1"]), 0.01, 0.01, 1.0,
        shop_item_ids={"1": "13662015"}, fetch_item=_fake_item,
    )
    results = []
    thread.result_ready.connect(lambda row, res: results.append(res))

    thread.start()
    assert join_thread(thread)

    assert shop_calls == []
    assert "shop" not in results[0]


def test_poller_does_not_look_up_the_shop_for_a_failed_cluster(qapp, monkeypatch, join_thread):
    """价格都没抓到就没什么可查的：失败的行不带店铺请求。"""
    shop_calls = []

    def _fake_item(item_id, timeout=None):
        shop_calls.append(item_id)
        return item_payload(merchant_id=0)

    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"1": client.ApiError("HTTP 503")})
    )

    thread = app_module.PollerThread(
        _tasks(["1"]), 0.01, 0.01, 1.0,
        shop_item_ids={"1": None}, fetch_item=_fake_item,
    )
    thread.start()
    assert join_thread(thread)

    assert shop_calls == []


def test_poller_drops_the_shop_when_the_lookup_fails(qapp, monkeypatch, join_thread):
    """查店铺失败只影响店铺：这一行的价格结果照常回传，下轮再问。"""
    def _broken_item(item_id, timeout=None):
        raise client.ApiError("网络请求失败")

    resp = raw_ok(name="甲")
    resp["data"]["reportParams"] = {"item_id": "13662015"}
    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"1": resp}))

    thread = app_module.PollerThread(
        _tasks(["1"]), 0.01, 0.01, 1.0,
        shop_item_ids={"1": None}, fetch_item=_broken_item,
    )
    results = []
    thread.result_ready.connect(lambda row, res: results.append(res))

    thread.start()
    assert join_thread(thread)

    assert results[0]["ok"] is True and results[0]["name"] == "甲"
    assert "shop" not in results[0]


def test_poller_reports_a_gone_item_as_an_answer(qapp, monkeypatch, join_thread):
    """商品被删（81100001）也要带回去：主线程记下 itemsId，往后不再问。"""
    resp = raw_ok(name="甲")
    resp["data"]["reportParams"] = {"item_id": "13662015"}
    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"1": resp}))

    thread = app_module.PollerThread(
        _tasks(["1"]), 0.01, 0.01, 1.0,
        shop_item_ids={"1": None},
        fetch_item=lambda item_id, timeout=None: item_payload(code=81100001),
    )
    results = []
    thread.result_ready.connect(lambda row, res: results.append(res))

    thread.start()
    assert join_thread(thread)

    assert results[0]["shop"] == {
        "item_id": "13662015", "name": None, "self": None,
    }


def test_poller_fills_in_self_from_the_service_tags_when_the_item_is_gone(
    qapp, monkeypatch, join_thread
):
    """商品已删、问不出店铺，但 cluster 的标签说「自营 / 官仓直发」：徽标照给。

    10000012731 就是这种：cluster 活得好好的，reportParams 指向的主商品却已经
    回 81100001，标签是这时唯一还能说明"这单是谁卖的"的东西。
    """
    resp = raw_ok(name="甲")
    resp["data"]["reportParams"] = {"item_id": "13662015"}
    resp["data"]["clusterServiceFloorVO"] = {
        "services": [
            {"type": "self", "name": "自营", "style": 1},
            {"type": "direct", "name": "官仓直发", "style": 1},
        ]
    }
    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"1": resp}))

    thread = app_module.PollerThread(
        _tasks(["1"]), 0.01, 0.01, 1.0,
        shop_item_ids={"1": None},
        fetch_item=lambda item_id, timeout=None: item_payload(code=81100001),
    )
    results = []
    thread.result_ready.connect(lambda row, res: results.append(res))

    thread.start()
    assert join_thread(thread)

    assert results[0]["shop"] == {"item_id": "13662015", "name": None, "self": True}


def test_poller_does_not_invent_self_without_the_tags(qapp, monkeypatch, join_thread):
    """没标签的商品删了就是删了：别把"不知道"写成"自营"。"""
    resp = raw_ok(name="甲")
    resp["data"]["reportParams"] = {"item_id": "13662015"}
    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"1": resp}))

    thread = app_module.PollerThread(
        _tasks(["1"]), 0.01, 0.01, 1.0,
        shop_item_ids={"1": None},
        fetch_item=lambda item_id, timeout=None: item_payload(code=81100001),
    )
    results = []
    thread.result_ready.connect(lambda row, res: results.append(res))

    thread.start()
    assert join_thread(thread)

    assert results[0]["shop"] == {"item_id": "13662015", "name": None, "self": None}


def test_result_ready_backfills_self_from_tags_for_an_already_checked_row(window):
    """早先查过、当时没认出店铺的行：这轮标签说自营，补进缓存，重启后也有徽标。"""
    w = window("10000008780 | 甲\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": None, "self": None},
    )
    w.LoadWatchlist(w.watchlist_path)
    assert w.table.item(0, app_module.COL_NAME).data(app_module.NAME_SELF_ROLE) is False

    result = result_ok(name="甲")
    result["item_id"] = "13662015"
    result["self_hint"] = True
    w.OnResultReady(0, result)

    assert w.store.get_item("10000008780")["shop_self"] == 1
    assert w.table.item(0, app_module.COL_NAME).data(app_module.NAME_SELF_ROLE) is True


def test_result_ready_does_not_fake_a_checked_row_from_the_tags(window):
    """还没查过店铺的行不按标签记账：那样会把 item_id 记成"查过了"，反而不再去问。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    result = result_ok(name="甲")
    result["item_id"] = "13662015"
    result["self_hint"] = True
    w.OnResultReady(0, result)

    record = w.store.get_item("10000008780")
    assert record["shop_item_id"] is None
    assert record["shop_self"] is None


def test_cached_shop_item_ids_only_covers_the_given_tasks(window):
    """只算这次要抓的那几行：部分抓取时不必把所有商品的店铺都扫一遍。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": "幻梦模玩", "self": False},
    )
    w.LoadWatchlist(w.watchlist_path)

    tasks = [(0, w.rows[0]["entry"])]
    assert w.CachedShopItemIds(tasks) == {"10000008780": "13662015"}

    # 还没查过的那行不出现在字典里（线程自然会去问），不是显式记一个 None
    both = [(0, w.rows[0]["entry"]), (1, w.rows[1]["entry"])]
    assert w.CachedShopItemIds(both) == {"10000008780": "13662015"}


def _stamp_days_ago(days):
    return (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")


def test_gone_shop_is_asked_again_after_a_week(window):
    """「商品已删」的结论会过期：隔 7 天再问，别让一次误报把这一行永久钉死。"""
    w = window("10000008780 | 甲\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": None, "self": None},
    )
    w.LoadWatchlist(w.watchlist_path)
    tasks = [(0, w.rows[0]["entry"])]

    assert w.CachedShopItemIds(tasks) == {"10000008780": "13662015"}  # 刚查过，不问

    w.rows[0]["record"]["shop_checked_at"] = _stamp_days_ago(8)
    assert w.CachedShopItemIds(tasks) == {}  # 过期了，再问一次


def test_shop_answers_are_not_rechecked_even_when_old(window):
    """问出结果的（有店名/确认自营）不管放多久都不重问：店铺挂在主商品上，不会变。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.store.upsert_item(
        "10000008780", "甲", None,
        shop={"item_id": "13662015", "name": "幻梦模玩", "self": False},
    )
    w.store.upsert_item(
        "10000000002", "乙", None,
        shop={"item_id": "13662999", "name": None, "self": True},
    )
    w.LoadWatchlist(w.watchlist_path)
    for row in w.rows:
        row["record"]["shop_checked_at"] = _stamp_days_ago(365)

    tasks = [(row, item["entry"]) for row, item in enumerate(w.rows)]
    assert w.CachedShopItemIds(tasks) == {
        "10000008780": "13662015", "10000000002": "13662999",
    }


def test_shop_recheck_due_survives_a_broken_timestamp(window):
    """时间戳认不出来就当过期：宁可多问一次，也别把那行当成"问过了"。"""
    record = {
        "shop_item_id": "13662015",
        "shop_name": None,
        "shop_self": None,
        "shop_checked_at": "不是时间",
    }
    assert app_module.shop_recheck_due(record) is True
    assert app_module.shop_recheck_due({**record, "shop_checked_at": None}) is True


def test_poller_retries_once_after_failure(qapp, monkeypatch, join_thread):
    """单条失败后重试 1 次，第二次成功就照常出结果。"""
    attempts = []

    def _flaky(cluster_id, timeout=None):
        attempts.append(str(cluster_id))
        if len(attempts) == 1:
            raise client.ApiError("第一次失败")
        return raw_ok(name="第二次成功")

    monkeypatch.setattr(client, "fetch_cluster", _flaky)
    thread = app_module.PollerThread(_tasks(["1"]), 0.01, 0.01, 1.0)
    results = []
    thread.result_ready.connect(lambda row, res: results.append(res))

    thread.start()
    assert join_thread(thread)

    assert attempts == ["1", "1"]
    assert len(results) == 1
    assert results[0]["ok"] is True
    assert results[0]["name"] == "第二次成功"


def test_poller_reports_failure_after_two_attempts(qapp, monkeypatch, join_thread):
    """两次都失败才认输，结果里带着错误原因（界面据此显示「查询失败」）。"""
    attempts = []

    def _always_fail(cluster_id, timeout=None):
        attempts.append(str(cluster_id))
        raise client.ApiError("HTTP 503")

    monkeypatch.setattr(client, "fetch_cluster", _always_fail)
    thread = app_module.PollerThread(_tasks(["1"]), 0.01, 0.01, 1.0)
    results = []
    thread.result_ready.connect(lambda row, res: results.append(res))

    thread.start()
    assert join_thread(thread)

    assert len(attempts) == 2
    assert len(results) == 1
    assert results[0]["ok"] is False
    assert results[0]["error"] == "HTTP 503"


def test_poller_stop_interrupts_long_wait(qapp, monkeypatch, wait_until, join_thread):
    """停止要能立刻打断间隔等待，而不是干等完 poll_interval。"""
    log = []
    monkeypatch.setattr(
        client,
        "fetch_cluster",
        _fetch_by_id({"1": raw_ok(), "2": raw_ok(), "3": raw_ok()}, log),
    )
    thread = app_module.PollerThread(_tasks(["1", "2", "3"]), 5.0, 0.01, 1.0)
    results = []
    thread.result_ready.connect(lambda row, res: results.append(row))

    started = time.monotonic()
    thread.start()
    assert wait_until(lambda: results, timeout=5)

    thread.stop()
    assert join_thread(thread, timeout=3000)
    assert time.monotonic() - started < 3  # 没傻等那 5 秒
    assert log == ["1"]  # 后续商品不再发请求


def test_poller_stop_releases_pause(qapp, monkeypatch, wait_until, join_thread):
    """暂停中调用 stop 也能退出（否则线程会卡在暂停循环里）。"""
    monkeypatch.setattr(
        client, "fetch_cluster", _fetch_by_id({"1": raw_ok(), "2": raw_ok()})
    )
    thread = app_module.PollerThread(_tasks(["1", "2"]), 0.01, 0.01, 1.0)
    results = []
    thread.result_ready.connect(lambda row, res: results.append(row))

    thread.start()
    assert wait_until(lambda: results, timeout=5)

    thread.pause()
    time.sleep(0.1)
    thread.stop()
    assert join_thread(thread, timeout=3000)
    assert thread.is_paused() is False


def test_poller_pause_holds_until_resume(qapp, monkeypatch, wait_until, join_thread):
    """暂停期间不发下一条请求，继续后才接着抓。"""
    log = []
    monkeypatch.setattr(
        client,
        "fetch_cluster",
        _fetch_by_id({"1": raw_ok(), "2": raw_ok()}, log),
    )
    thread = app_module.PollerThread(_tasks(["1", "2"]), 1.0, 0.01, 1.0)
    results = []
    thread.result_ready.connect(lambda row, res: results.append(row))

    thread.start()
    assert wait_until(lambda: results, timeout=5)

    thread.pause()
    time.sleep(0.3)
    qapp.processEvents()
    assert log == ["1"]  # 暂停期间没有新请求

    thread.resume()
    assert wait_until(lambda: len(results) == 2, timeout=5)
    assert join_thread(thread)
    assert log == ["1", "2"]


def test_poller_with_no_tasks_just_finishes(qapp, join_thread):
    """空清单启动轮询：不发请求但照样报结束，界面不会卡在「抓取中」。"""
    thread = app_module.PollerThread([], 0.01, 0.01, 1.0)
    done = []
    thread.finished_all.connect(lambda: done.append(True))

    thread.start()
    assert join_thread(thread)
    assert done == [True]


def test_poller_stopped_before_start_does_nothing(qapp, monkeypatch, join_thread):
    """启动前就被停止的轮询不该发任何请求。"""
    log = []
    monkeypatch.setattr(client, "fetch_cluster", _fetch_by_id({"1": raw_ok()}, log))
    thread = app_module.PollerThread(_tasks(["1"]), 0.01, 0.01, 1.0)
    results = []
    thread.result_ready.connect(lambda row, res: results.append(row))

    thread.stop()
    thread.start()
    assert join_thread(thread)
    assert results == []
    assert log == []


# ---------------- 从界面发起抓取（端到端） ----------------


def test_start_fetch_runs_poller_and_updates_ui(window, monkeypatch, wait_until, data_files):
    """点「开始抓取」：轮询跑完、表格出价、新名字写回清单、按钮复位。"""
    w = window("10000008780 | 甲\n10000000002 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    log = []
    monkeypatch.setattr(
        client,
        "fetch_cluster",
        _fetch_by_id(
            {
                "10000008780": raw_ok(name="甲的新名", price="¥10"),
                "10000000002": raw_ok(name="乙的新名", price="¥20"),
            },
            log,
        ),
    )
    monkeypatch.setattr(w.image_fetcher, "fetch", lambda row, url: None)

    w.OnFetchPrices()
    assert w.IsPolling()
    assert not w.btn_fetch.isEnabled()

    assert wait_until(lambda: w.btn_fetch.isEnabled(), timeout=10)
    assert log == ["10000008780", "10000000002"]
    assert w.table.item(0, app_module.COL_PRICE).text() == "¥10"
    assert w.table.item(1, app_module.COL_NAME).text() == "乙的新名"
    assert w.names_learned is True
    assert "写回" in w.progress_label.text()
    assert "10000008780 | 甲的新名" in (data_files / "watchlist.txt").read_text(
        encoding="utf-8"
    )


def test_start_fetch_without_items_warns(window, msgboxes):
    """清单为空时点抓取只提示，不起线程。"""
    w = window()
    w.OnFetchPrices()
    assert msgboxes[-1]["kind"] == "information"
    assert not w.IsPolling()


def test_start_fetch_ignored_while_polling(window):
    """轮询进行中重复点抓取不应再起一个线程。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)
    existing = FakePoller()
    w.poller = existing

    w.OnFetchPrices()
    assert w.poller is existing


# ---------------- 小工具 ----------------


@pytest.mark.parametrize(
    "duplicated, invalid, expected",
    [
        (0, 0, ""),
        (2, 0, "（已忽略：2 条已存在）"),
        (0, 3, "（已忽略：3 行无法识别）"),
        (1, 2, "（已忽略：1 条已存在、2 行无法识别）"),
    ],
)
def test_skipped_note(duplicated, invalid, expected):
    """「添加」结果里的忽略说明按两种计数拼接。"""
    assert app_module._skipped_note(duplicated, invalid) == expected


@pytest.mark.parametrize(
    "deal, expected",
    [
        ({"price": "¥205", "time": "8天前"}, "¥205 · 8天前"),
        ({"price": "¥205", "time": ""}, "¥205"),  # 没有时间就不留个空尾巴
        ({"price": "", "time": "8天前"}, "8天前"),
        ({"price": "", "time": ""}, ""),
    ],
)
def test_deal_text(deal, expected):
    """成交格的文本：有价格有时间才拼「·」，缺一半时不留分隔符。"""
    assert app_module._deal_text(deal) == expected


@pytest.mark.parametrize(
    "previous, previous_sold_out, current, current_sold_out, expected",
    [
        ("¥50", False, "¥44", False, ("↓6", -6)),
        ("¥44", False, "¥50", False, ("↑6", 6)),
        ("¥44", False, "¥44.00", False, None),          # 没变就不提，别挂个「-」
        ("¥44.20", False, "¥50.70", False, ("↑6.5", 6.5)),
        ("¥1,299.50", False, "¥1,299.75", False, ("↑0.25", 0.25)),
        ("¥138", True, "¥44", False, None),             # 上次售罄
        ("¥44", False, "¥138", True, None),             # 这次售罄
        ("", False, "¥44", False, None),                # 没有上次的价格
        ("面议", False, "¥44", False, None),             # 认不出数字
        ("¥44", False, None, False, None),              # 这次没抓到价格
    ],
)
def test_price_delta(previous, previous_sold_out, current, current_sold_out, expected):
    """涨跌：红涨绿跌的方向与数字，售罄、认不出数字、价格没变时都不说。"""
    assert (
        app_module.price_delta(previous, previous_sold_out, current, current_sold_out)
        == expected
    )


@pytest.mark.parametrize(
    "previous, result, kind, delta",
    [
        ({"price_text": "¥44"}, {"price": "¥50"}, "up", "↑6"),
        ({"price_text": "¥50"}, {"price": "¥44"}, "down", "↓6"),
        # 售罄前后不比价格（那两个数不是一回事），但状态本身变了要报
        ({"price_text": "¥44"}, {"price": "¥50", "sold_out": True}, "sold_out", ""),
        ({"price_text": "¥138", "sold_out": 1}, {"price": "¥44"}, "on_sale", ""),
        # 没得比或没变：价格没动、两边都售罄、之前压根没抓到过价格
        ({"price_text": "¥44"}, {"price": "¥44"}, None, ""),
        ({"price_text": "¥44", "sold_out": 1}, {"price": "¥99", "sold_out": True}, None, ""),
        ({"price_text": None}, {"price": "¥44"}, None, ""),
        ({}, {"price": "¥44"}, None, ""),
        (None, {"price": "¥44"}, None, ""),
        ({"price_text": "面议"}, {"price": "¥44"}, None, ""),
    ],
)
def test_price_change(previous, result, kind, delta):
    """总结里的一条变动：涨/跌/售罄/恢复在售，没得比就不算一条。"""
    change = app_module.price_change(previous, result)

    if kind is None:
        assert change is None
        return
    assert (change["kind"], change["delta"]) == (kind, delta)
    assert change["old_price"] == previous["price_text"]
    assert change["new_price"] == result["price"]


def test_price_change_up_and_down_carry_the_number():
    """涨跌那条要把数字带上，总结里才排得出「降了多少」。"""
    up = app_module.price_change({"price_text": "¥44"}, {"price": "¥50"})
    down = app_module.price_change({"price_text": "¥50"}, {"price": "¥44"})

    assert up["change"] == 6
    assert down["change"] == -6


def test_summary_headline_counts_first_then_breaks_down():
    """头一句话先说共几项，再分门别类报数；顺序固定为跌、涨、售罄、恢复，然后是成交和到价。"""
    changes = [
        {"kind": "up"},
        {"kind": "down"},
        {"kind": "down"},
        {"kind": "sold_out"},
    ]
    deals = [{"name": "丙", "deals": [{"price": "¥44"}]}]
    targets = [{"name": "丁", "price": "¥18", "expected_price": "20"}]

    assert app_module.summary_headline(changes, None, None) == (
        "本次 4 项：降价 2 · 涨价 1 · 新售罄 1"
    )
    assert app_module.summary_headline(changes, deals, targets) == (
        "本次 6 项：降价 2 · 涨价 1 · 新售罄 1 · 新增成交 1 · 低于预期价格 1"
    )


@pytest.mark.parametrize(
    "changes, deals, targets",
    [
        ([], [], []),
        (None, None, None),
        (["乱写的一条"], ["乱写的一条"], ["乱写的一条"]),
    ],
)
def test_summary_headline_without_changes(changes, deals, targets):
    """三块都空时直说没有变化，别报「本次 0 项」。"""
    assert app_module.summary_headline(changes, deals, targets) == app_module.NO_CHANGE_TEXT


def test_summary_headline_counts_items_not_deals():
    """成交那块的数按商品件数算：一件商品冒出两条新成交，明细里也只占一行。"""
    deals = [{"name": "甲", "deals": [{"price": "¥44"}, {"price": "¥42"}]}]

    assert app_module.summary_headline([], deals, []) == "本次 1 项：新增成交 1"


def test_summary_subtitle_mentions_failures():
    """查失败的几件要交代：它们这次看不出变化，不说就像"一切正常"。"""
    assert app_module.summary_subtitle(12, 0, 21) == "本次共抓取 12 件商品，用时 21 秒"
    assert app_module.summary_subtitle(12, 2, 21) == (
        "本次共抓取 12 件商品，用时 21 秒，其中 2 件查询失败（这几件看不出变化）"
    )


@pytest.mark.parametrize(
    "seconds, expected",
    [
        (0.2, "1 秒"),        # 真跑起来总不止一秒，取整成「0 秒」看着像出错
        (21.4, "21 秒"),
        (59.6, "1 分"),       # 60 秒整不该写成「1 分 0 秒」
        (60, "1 分"),
        (96, "1 分 36 秒"),
        (3599, "59 分 59 秒"),
        (3600, "1 小时"),
        (5400, "1 小时 30 分"),
        (86400, "24 小时"),
    ],
)
def test_format_duration(seconds, expected):
    """用时的写法：秒 / 分秒 / 小时分，整的那一级不拖个 0 出来。"""
    assert app_module.format_duration(seconds) == expected


# 这一组用例用「N秒前」写时间：它是 1 秒宽的窄格子，老记录变老多少秒可以精确算出来，
# 换个「8天前」就得手算跨没跨格，算错的是用例而不是实现。
#
# 但窄格子是**躲开了**真实数据里最常见的一种情况：宽格子里原文压根不动。真实数据
# 长「5小时前」「5天前」这样（一小时、一天宽的格子），隔几分钟再抓一次，同一条成交
# 的原文一个字都不变。只写窄格子的话，实现里「原文不动时算不算同一条」这条路径一次
# 都走不到——曾经就是这么放过了一个 bug（见 _aged_from）。宽格子的用例另写一组。
_AGING = 21600  # 两轮之间的间隔：老记录会整整变老这么多


def test_new_deals_keeps_only_the_fresh_ones():
    """上一轮那几条要认出来剔掉，新挤进来的才算新增。"""
    old = [{"price": "¥205", "time": "1000000秒前"}, {"price": "¥50", "time": "2000000秒前"}]
    now = [
        {"price": "¥45", "time": "5000秒前"},        # 新成交：上一轮还没有
        {"price": "¥205", "time": "1021600秒前"},    # 老的，正好变老 21600 秒
        {"price": "¥50", "time": "2021600秒前"},     # 老的，同上
    ]

    assert app_module.new_deals(now, old, elapsed=_AGING) == [
        {"price": "¥45", "time": "5000秒前"}
    ]


def test_new_deals_recognizes_a_deal_that_merely_grew_older():
    """老成交只是变老了，仍然是同一条——比时间字符串的话这里就误报了。"""
    old = [{"price": "¥205", "time": "1000000秒前"}]
    now = [{"price": "¥205", "time": "1021600秒前"}]

    assert app_module.new_deals(now, old, elapsed=_AGING) == []


def test_new_deals_rejects_time_traveling_backwards():
    """同一价格却比上一轮还"新"，那就不是老记录变老，是新的一条。"""
    old = [{"price": "¥205", "time": "1000000秒前"}]

    assert app_module.new_deals(
        [{"price": "¥205", "time": "999999秒前"}], old, elapsed=_AGING
    ) == [{"price": "¥205", "time": "999999秒前"}]


def test_new_deals_is_not_fooled_by_position():
    """位置会随新成交往下挤，认的是「找不找得到」而不是「排第几」。"""
    old = [{"price": "¥205", "time": "1000000秒前"}]
    now = [
        {"price": "¥204", "time": "5000秒前"},      # 新的，挤到最前
        {"price": "¥205", "time": "1021600秒前"},   # 老的那条，退到第二位
    ]

    assert app_module.new_deals(now, old, elapsed=_AGING) == [
        {"price": "¥204", "time": "5000秒前"}
    ]


def test_new_deals_will_not_read_a_same_price_deal_as_new_forever():
    """同价位的成交没有旁的线索时按"老的"处理，宁可漏报也不一轮轮地误报。"""
    old = [{"price": "¥205", "time": "1000000秒前"}]

    assert app_module.new_deals(
        [{"price": "¥205", "time": "1021600秒前"}], old, elapsed=_AGING
    ) == []


@pytest.mark.parametrize("previous", [None, [], ["乱写的一条"]])
def test_new_deals_without_a_baseline_reports_nothing(previous):
    """没有基准（首次抓到）时一条都不报：全说成「新增」是假的。"""
    now = [{"price": "¥45", "time": "2小时前"}]

    assert app_module.new_deals(now, previous, elapsed=3600) == []


def test_new_deals_matches_on_price_when_time_is_missing():
    """成交时间认不出来（空串）时按原文相等认：同一条不重复报，新的照报。"""
    old = [{"price": "¥48", "time": ""}]

    assert app_module.new_deals([{"price": "¥48", "time": ""}], old, elapsed=3600) == []
    assert app_module.new_deals([{"price": "¥45", "time": ""}], old, elapsed=3600) == [
        {"price": "¥45", "time": ""}
    ]


def test_new_deals_falls_back_to_the_text_when_ages_are_unreadable():
    """两边都读不出年龄（「昨天」这种）时退回原文比对。"""
    old = [{"price": "¥48", "time": "昨天"}]

    assert app_module.new_deals([{"price": "¥48", "time": "昨天"}], old, elapsed=3600) == []
    assert app_module.new_deals([{"price": "¥48", "time": "前天"}], old, elapsed=3600) == [
        {"price": "¥48", "time": "前天"}
    ]


def test_new_deals_gives_the_interval_a_little_slack():
    """差在容限内（时钟抖动）不算新的，超出一个容限就算。

    老记录「3小时前」的格子是 [10800, 14399]，过 7200 秒之后该是
    [18000, 21599]，两端各留 60 秒容限 → [17940, 21659] 都还认得出。
    """
    old = [{"price": "¥205", "time": "3小时前"}]

    for inside in ("18000秒前", "21659秒前"):
        assert app_module.new_deals(
            [{"price": "¥205", "time": inside}], old, elapsed=7200
        ) == []
    for outside in ("17939秒前", "21660秒前"):
        assert app_module.new_deals(
            [{"price": "¥205", "time": outside}], old, elapsed=7200
        ) == [{"price": "¥205", "time": outside}]


def test_new_deals_uses_the_boundary_it_was_given():
    """elapsed=0（两轮之间没隔时间/认不出抓取时刻）：只有同一格才算同一条。

    「1000000秒前」的格子是 [1000000, 1000060)，容限 60——1000060 恰在边界上，
    再老一秒就出了容限，认不出来。
    """
    old = [{"price": "¥205", "time": "1000000秒前"}]

    assert app_module.new_deals(
        [{"price": "¥205", "time": "1000060秒前"}], old, elapsed=0
    ) == []
    assert app_module.new_deals(
        [{"price": "¥205", "time": "1000200秒前"}], old, elapsed=0
    ) == [{"price": "¥205", "time": "1000200秒前"}]


# ---- 宽格子：真实数据的样子。原文常常一个字都不变（上面的窄格子用例走不到）----


def test_new_deals_takes_an_unmoved_wide_bucket_for_the_same_deal():
    """「5小时前」是一小时宽的格子：隔十分钟再抓，原文一个字没变，还是同一条。

    这就是线上误报的主因：只消几分钟，宽格子的原文就不会动，而"老记录变老之后
    该处的区间"整段往右挪了那几分钟，拿"下界落没落进去"一判，老成交就成了新的。
    """
    old = [{"price": "¥87", "time": "5小时前"}]

    for elapsed in (60, 600, 3599):
        assert app_module.new_deals(
            [{"price": "¥87", "time": "5小时前"}], old, elapsed=elapsed
        ) == [], f"隔了 {elapsed} 秒就报成新增了"


def test_new_deals_takes_a_wide_bucket_that_did_move():
    """跨到下一格时同样认得出：「5小时前」过一小时该是「6小时前」。"""
    old = [{"price": "¥87", "time": "5小时前"}]

    assert app_module.new_deals(
        [{"price": "¥87", "time": "6小时前"}], old, elapsed=3600
    ) == []


def test_new_deals_on_a_realistic_round():
    """照真实缓存里那样来一轮：三条宽格子成交原文不动，只多了一条真新的。

    新增那条跟老成交同价（同一件东西连着卖出去的价往往一样），只能靠年龄把它挑出来。
    """
    old = [
        {"price": "¥87", "time": "5小时前"},
        {"price": "¥87", "time": "23小时前"},
        {"price": "¥89.99", "time": "5天前"},
    ]
    now = [
        {"price": "¥87", "time": "刚刚"},          # 新的：老的那几条都没这么年轻
        {"price": "¥87", "time": "5小时前"},
        {"price": "¥87", "time": "23小时前"},
    ]

    assert app_module.new_deals(now, old, elapsed=600) == [
        {"price": "¥87", "time": "刚刚"}
    ]


def test_new_deals_prefers_the_old_reading_inside_a_wide_bucket():
    """宽格子里同价位真分不清的时候按"老的"处理，代价是漏报，换的是不误报。

    老记录「2小时前」，隔十分钟它可能还在「2小时前」，也可能已跨进「3小时前」，
    两者都说得通——那就当它是老的。放宽判据保住"原文不动不误报"，代价记在这儿。
    """
    old = [{"price": "¥87", "time": "2小时前"}]

    assert app_module.new_deals(
        [{"price": "¥87", "time": "3小时前"}], old, elapsed=600
    ) == []


def test_new_deals_still_rejects_a_younger_deal_with_the_same_price():
    """放宽重叠判据不等于什么都说成老的：比上轮还年轻、又远在区间外的照报。"""
    old = [{"price": "¥87", "time": "5小时前"}]

    for younger in ("4小时前", "1小时前", "刚刚"):
        assert app_module.new_deals(
            [{"price": "¥87", "time": younger}], old, elapsed=600
        ) == [{"price": "¥87", "time": younger}]


def test_summary_sections_renders_every_block_with_content():
    """三块各带小标题、按价格变动 → 新增成交 → 低于预期价的顺序排。"""
    changes = [{"kind": "down", "name": "甲", "old_price": "¥50", "new_price": "¥44",
                "delta": "↓6", "change": -6}]
    deals = [{"name": "乙", "deals": [{"price": "¥44", "time": "2小时前"}]}]
    targets = [{"name": "丙", "price": "¥18", "expected_price": "20"}]

    markup = app_module.summary_sections(changes, deals, targets, dark=False)

    assert markup.index(app_module.CHANGES_HEADING) < markup.index(app_module.DEALS_HEADING)
    assert markup.index(app_module.DEALS_HEADING) < markup.index(app_module.TARGET_HEADING)
    assert "¥44 · 2小时前" in markup  # 成交那格：价格和时间拼成一条


@pytest.mark.parametrize(
    "changes, deals, targets",
    [
        ([], [], []),
        ([{"kind": "down", "name": "甲", "old_price": "¥50", "new_price": "¥44",
           "delta": "↓6", "change": -6}], [], []),
    ],
)
def test_summary_sections_drops_empty_blocks(changes, deals, targets):
    """没内容的那块整块省掉——留个孤零零的小标题最难看。"""
    markup = app_module.summary_sections(changes, deals, targets, dark=False)

    assert (app_module.DEALS_HEADING in markup) is bool(deals)
    assert (app_module.TARGET_HEADING in markup) is bool(targets)
    assert (app_module.CHANGES_HEADING in markup) is bool(changes)  # 变动那块也有标题
    assert bool(markup) is bool(changes or deals or targets)


def test_summary_tables_have_no_row_number_column():
    """三张明细表都不带序号列：表头没有「#」，行首也不摆一个数字。

    商品名摆第一列，扫一眼就是"哪件"；序号只是个位置，占了最显眼的地方又不说明什么。
    """
    changes = [{"kind": "down", "name": "甲", "old_price": "¥50", "new_price": "¥44",
                "delta": "↓6", "change": -6}]
    deals = [{"name": "乙", "deals": [{"price": "¥44", "time": "2小时前"}]}]
    targets = [{"name": "丙", "price": "¥18", "expected_price": "20"}]

    markup = app_module.summary_sections(changes, deals, targets, dark=False)

    assert "<td>#</td>" not in markup
    assert "<tr><td>1</td>" not in markup


def test_targets_html_colors_the_price_by_theme():
    """到价那几件的现价上到价色，扫一眼就知道是这几件跌到位了。"""
    targets = [{"name": "甲", "price": "¥18", "expected_price": "20"}]

    light = app_module.targets_html(targets, dark=False)
    dark = app_module.targets_html(targets, dark=True)

    # 到价色跟跌色是同一个色（见 theme.expected_reached_color），这里不另立一份断言
    assert theme.PRICE_DOWN_COLOR_LIGHT in light
    assert theme.PRICE_DOWN_COLOR_DARK in dark
    assert "¥20" in light  # 预期价带「¥」，跟表格里的展示一致


def test_changes_html_escapes_the_name():
    """商品名是接口给的，带尖括号也不能把表格拆了。"""
    markup = app_module.changes_html(
        [{"kind": "up", "name": "<b>甲</b>", "old_price": "¥1", "new_price": "¥2",
          "delta": "↑1", "change": 1}],
        dark=False,
    )

    assert "&lt;b&gt;甲&lt;/b&gt;" in markup
    assert "<b>甲</b>" not in markup


# ---------------- 报告里的商品名可点 ----------------


def _linked_item(name, cluster_id, **extra):
    """总结里的一行：名字 + clusterId，外加这一块自己的字段。"""
    return {"name": name, "cluster_id": cluster_id, **extra}


def test_summary_names_link_to_the_item_in_the_table():
    """三块明细里的商品名都做成链接：href 里带的是 clusterId，主窗口靠它认人。"""
    changes = [_linked_item("甲", "10000000001", kind="down", old_price="¥50",
                            new_price="¥44", delta="↓6", change=-6)]
    deals = [{"name": "乙", "cluster_id": "10000000002",
              "deals": [{"price": "¥44", "time": "2小时前"}]}]
    targets = [_linked_item("丙", "10000000003", price="¥18", expected_price="20")]

    markup = app_module.summary_sections(changes, deals, targets, dark=False)

    for cluster_id in ("10000000001", "10000000002", "10000000003"):
        assert f'href="{app_module.SUMMARY_ITEM_SCHEME}:{cluster_id}"' in markup
    assert f"color:{theme.LINK_COLOR_LIGHT}" in markup


def test_summary_links_follow_the_theme():
    """深色底下用更亮的那档链接色，否则蓝字沉进背景里看不出能点。"""
    changes = [_linked_item("甲", "10000000001", kind="down", old_price="¥50",
                            new_price="¥44", delta="↓6", change=-6)]

    assert theme.LINK_COLOR_LIGHT in app_module.changes_html(changes, dark=False)
    assert theme.LINK_COLOR_DARK in app_module.changes_html(changes, dark=True)


def test_summary_names_without_an_id_stay_plain_text():
    """没有 clusterId 的调用方（出图工具、旧快照）照旧渲染成纯文本，不是空白。"""
    markup = app_module.changes_html(
        [{"kind": "up", "name": "甲", "old_price": "¥1", "new_price": "¥2",
          "delta": "↑1", "change": 1}],
        dark=False,
    )

    assert "甲" in markup
    assert f"{app_module.SUMMARY_ITEM_SCHEME}:" not in markup


def test_summary_dialog_reports_a_click_on_a_name(qapp):
    """点链接只发 clusterId 出去；别的地址一律不理，也不自己开浏览器。"""
    dialog = app_module.SummaryDialog(
        [_linked_item("甲", "10000000001", kind="down", old_price="¥50",
                      new_price="¥44", delta="↓6", change=-6)],
        [], [], 1, 0, 1.0, dark=False,
    )
    seen = []
    dialog.name_clicked.connect(seen.append)
    # 先确认 Qt 那边真把 href 解析成了链接、颜色也跟着主题走（不然点上去什么都不会发生）
    anchor = dialog.detail.document().find("甲").charFormat()
    assert anchor.anchorHref() == f"{app_module.SUMMARY_ITEM_SCHEME}:10000000001"
    assert anchor.foreground().color().name() == theme.LINK_COLOR_LIGHT

    dialog.detail.anchorClicked.emit(
        QUrl(f"{app_module.SUMMARY_ITEM_SCHEME}:10000000001")
    )
    dialog.detail.anchorClicked.emit(QUrl("https://example.test/detail"))

    assert seen == ["10000000001"]


def test_clicking_a_summary_name_selects_the_row_and_keeps_the_report(window):
    """点商品名：报告留着，选中并滚到表格里那件商品。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"), ("10000000003", "丙"))
    w.ShowSummary()
    assert w.summary_dialog.isVisible()

    assert w.OnSummaryItemClicked("10000000003") is True

    assert w.summary_dialog.isVisible()  # 报告不关，还能接着点别的条目
    assert w.table.currentRow() == 2
    assert w.SelectedClusterIds() == {"10000000003"}
    assert "丙" in w.progress_label.text()


def test_clicking_a_summary_name_restores_a_minimized_main_window(window):
    """报告是在主窗口最小化时弹出来的：点商品名得先把主窗口还原，否则选中了也看不见。"""
    w = _loaded(window, ("10000008780", "甲"), ("10000000002", "乙"))
    w.show()
    w.setWindowState(Qt.WindowMinimized)
    assert w.isMinimized()
    w.ShowSummary()

    assert w.OnSummaryItemClicked("10000000002") is True

    assert not w.isMinimized()
    assert w.isVisible()
    assert w.table.currentRow() == 1


def test_clicking_a_summary_name_keeps_the_maximized_state(window):
    """最大化之后再最小化的那种：还原出来还是最大化，不能缩成默认大小的小窗。"""
    w = _loaded(window, ("10000008780", "甲"))
    w.show()
    w.setWindowState(Qt.WindowMaximized)
    w.setWindowState(w.windowState() | Qt.WindowMinimized)
    assert w.isMinimized() and w.isMaximized()
    w.ShowSummary()

    assert w.OnSummaryItemClicked("10000008780") is True

    assert not w.isMinimized()
    assert w.isMaximized()


def test_clicking_a_removed_summary_name_only_says_so(window):
    """报告开着的这段时间里那件商品被删了：只提示一句，不乱跳、也不关窗口。"""
    w = _loaded(window, ("10000008780", "甲"))
    w.ShowSummary()

    assert w.OnSummaryItemClicked("99999999999") is False

    assert w.summary_dialog.isVisible()
    assert w.progress_label.text() == app_module.SUMMARY_ITEM_MISSING_TEXT


def test_round_report_items_carry_the_cluster_id(window):
    """抓取结果进报告时就带上 clusterId：渲染那层只管拼链接，不必再回查一遍。"""
    w = _loaded(window, ("10000008780", "甲"))

    w.OnResultReady(0, _fetched("¥50"))
    w.OnResultReady(0, _fetched("¥44"))

    assert w.run_changes[0]["cluster_id"] == "10000008780"
    ack = w.BuildAckSummary()
    assert ack["changes"][0]["cluster_id"] == "10000008780"


@pytest.mark.parametrize(
    "kind, expected",
    [("sold_out", "已售罄"), ("on_sale", "恢复在售")],
)
def test_changes_html_shows_the_state_instead_of_a_delta(kind, expected):
    """售罄那两类没有可比的价格：状态写在价格那格，不摆一个假的涨跌。"""
    markup = app_module.changes_html(
        [{"kind": kind, "name": "甲", "old_price": "¥44", "new_price": "¥138",
          "delta": "", "change": None}],
        dark=False,
    )

    assert expected in markup
    assert "↑" not in markup and "↓" not in markup


def test_changes_html_colors_the_delta_by_theme():
    """涨跌那格的颜色跟着主题走，和表格里的涨跌是同一套色。"""
    change = {"kind": "down", "name": "甲", "old_price": "¥50", "new_price": "¥44",
              "delta": "↓6", "change": -6}

    assert theme.PRICE_DOWN_COLOR_LIGHT in app_module.changes_html([change], dark=False)
    assert theme.PRICE_DOWN_COLOR_DARK in app_module.changes_html([change], dark=True)


def test_split_price_text():
    """拆现价 / 涨跌 / 剩余件数：后两截永远照这个顺序在末尾，按长度切；对不上就原样返回。"""
    assert app_module.split_price_text("¥44 ↓6 · 2件", "↓6", " · 2件") == (
        "¥44 ", "↓6", " · 2件",
    )
    # 价格没变、只有件数：没有留给涨跌的那格空格，现价那截就是光一个价格
    assert app_module.split_price_text("¥44 · 2件", None, " · 2件") == (
        "¥44", "", " · 2件",
    )
    assert app_module.split_price_text("已售罄 ¥138", None, "") == ("已售罄 ¥138", "", "")
    assert app_module.split_price_text("¥44", "↓6", "") == ("¥44", "", "")
    assert app_module.split_price_text("", "↓6", "") == ("", "", "")
    # 传进来的那一截跟文本对不上（比如缓存里的写法变了）：不认它，整句都留在现价那截里
    assert app_module.split_price_text("¥44 ↑3", "↓6", " · 2件") == ("¥44 ↑3", "", "")


def test_stock_text():
    """剩余件数的展示文本；没有件数（解析层归一成 None）就不多这一截。"""
    assert app_module.stock_text(2) == " · 2件"
    assert app_module.stock_text(None) == ""
    assert app_module.stock_text(0) == ""


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-09-16T10:30:00", "上次更新时间：2026-09-16 10:30:00"),
        ("2026-09-16T10:30:00.123456", "上次更新时间：2026-09-16 10:30:00"),
        (None, ""),
        ("", ""),
        ("   ", ""),
        (123, ""),
        ("认不出来的时间", "上次更新时间：认不出来的时间"),  # 原样带出来，别假装没有
    ],
)
def test_cached_note(value, expected):
    """缓存价格的提示语：没有时间戳就什么都不说，认不出来的原样带出来。"""
    assert app_module._cached_note(value) == expected


# ---------------- 子模块降级提示的接线 ----------------


def test_note_helper_prints_and_formats(window, capsys):
    """Note() 既是留档（打印）也是状态栏文案（拼接）。"""
    w = window()

    assert w.Note(["一条提示"], None, []) == "；一条提示"
    assert w.Note() == ""
    assert w.Note(None, []) == ""
    assert "[降级] 一条提示" in capsys.readouterr().out


def test_startup_reports_corrupt_cache(window, data_files, capsys):
    """缓存库损坏时：程序照样起来，坏文件改名留档，状态栏和控制台都有提示。"""
    (data_files / "cache.db").write_text("这不是 SQLite 文件", encoding="utf-8")

    w = window("10000008780 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)
    w.ReportStartupNotes()

    assert w.store_warnings and "损坏" in w.store_warnings[0]
    assert "损坏" in w.progress_label.text()
    assert "cache.db.bad-" in w.progress_label.text()
    assert len(list(data_files.glob("cache.db.bad-*"))) == 1
    assert "[cache]" in capsys.readouterr().out
    # 缓存坏了也不影响使用：清单照常载入，写回清单也能成功
    assert w.table.rowCount() == 1
    assert w.SaveWatchlist() is True


def test_load_watchlist_surfaces_notes(window, data_files):
    """清单里有认不出来的行时，状态栏要说出来（而不是默默少几件商品）。"""
    w = window("# 注释\n1001 | 甲\n这行是什么鬼\n")

    assert w.LoadWatchlist(w.watchlist_path) is True

    assert "1 行认不出" in w.progress_label.text()
    assert w.table.rowCount() == 1


def test_refresh_list_keeps_the_note(window, data_files):
    """「刷新列表」会覆盖状态栏文案，降级提示必须跟着一起显示；
    而既然有认不出的行，这次就不重写清单——那行写没了就找不回来了。"""
    w = window("1001 | 甲\n乱码行\n")
    w.LoadWatchlist(w.watchlist_path)
    before = (data_files / "watchlist.txt").read_text(encoding="utf-8")

    w.OnRefreshList()

    assert "清单已同步" in w.progress_label.text()
    assert "认不出" in w.progress_label.text()
    assert "未重写" in w.progress_label.text()
    assert (data_files / "watchlist.txt").read_text(encoding="utf-8") == before


def test_save_watchlist_reports_skipped_rows(window):
    """行模型里混进非法 ID 时：能写的照写，跳过的条数报给用户。"""
    w = window("1001 | 甲\n1002 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    w.rows[1]["entry"].cluster_id = "不是数字"

    assert w.SaveWatchlist() is True

    assert "跳过" in w.last_note
    body = [
        line
        for line in open(w.watchlist_path, encoding="utf-8").read().split("\n")
        if line and not line.startswith("#")
    ]
    assert body == ["1001 | 甲"]  # 非法条目没被写进清单


def test_dangerous_name_is_cleaned_on_load_and_save(window):
    """清单里手写的名字带 "|" 时不进表格也不写回文件，两头都不会被撑坏。"""
    w = window("1001 | 甲|乙\n")
    w.LoadWatchlist(w.watchlist_path)

    assert w.table.item(0, app_module.COL_NAME).text() == "甲 乙"

    assert w.SaveWatchlist() is True
    body = [
        line
        for line in open(w.watchlist_path, encoding="utf-8").read().split("\n")
        if line and not line.startswith("#")
    ]
    assert body == ["1001 | 甲 乙"]


def test_deal_cell_without_time_has_no_separator(window):
    """接口没给成交时间时，单元格只显示价格，不是「¥205 · 」。"""
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    result = result_ok(deals=1)
    result["deals"][0]["time"] = ""
    w.OnResultReady(0, result)

    assert w.table.item(0, app_module.COL_DEAL_BASE).text() == "¥205"
    assert w.table.item(0, app_module.COL_DEAL_BASE + 1).text() == app_module.NO_DATA_TEXT


def test_close_event_closes_store(window):
    """关窗口时把缓存连接关掉（SQLite 写入落盘、别占着文件句柄）。"""
    w = window("1001 | 甲\n")
    w.LoadWatchlist(w.watchlist_path)

    w.close()

    assert w.store.conn is None


# ---------------- 缓存里的成交（首屏） ----------------
#
# 缓存里存着上一轮抓到的成交，刚打开程序就该摆出来，不必等再抓一轮。
# 麻烦在于缓存里那句「1分钟前」是抓取那一刻的说法：原样搬到首屏，三天前抓的
# 那条到今天还写着「1分钟前」。重算见 app._reaged_deals。


def _ago(seconds):
    """N 秒前的时刻串——重算年龄的用例拿它当那组成交的抓取时刻。"""
    return (datetime.now() - timedelta(seconds=seconds)).isoformat()


def _deals(w, row=0):
    """一行里三个成交格子的文本。"""
    return [w.table.item(row, app_module.COL_DEAL_BASE + i).text() for i in range(3)]


def test_cached_deals_show_up_on_startup(window):
    """缓存里有成交，首屏就显示，不留三个「—」。"""
    w = window("10000008780\n")
    _seed_cache(
        w, deals=[{"price": "¥205", "time": "2小时前"}], deals_when=_ago(3 * 86400)
    )

    w.LoadWatchlist(w.watchlist_path)

    assert _deals(w) == ["¥205 · 3天前", app_module.NO_DATA_TEXT, app_module.NO_DATA_TEXT]
    assert not _deal_item(w).font().bold()  # 三天前的算不上「近期成交」


def test_cached_deal_age_counts_from_the_fetch(window):
    """那句「2小时前」是抓取那一刻说的，得按抓到之后又过了多久往后挪。"""
    w = window("10000008780\n")
    _seed_cache(w, deals=[{"price": "¥205", "time": "2小时前"}], deals_when=_ago(3600))

    w.LoadWatchlist(w.watchlist_path)

    assert _deals(w)[0] == "¥205 · 3小时前"


def test_recent_cached_deal_is_highlighted(window):
    """重算完还够新鲜的照样高亮：刚抓完就重启，不该一开窗三条全不亮。"""
    w = window("10000008780\n")
    _seed_cache(w, deals=[{"price": "¥205", "time": "刚刚"}], deals_when=_ago(300))

    w.LoadWatchlist(w.watchlist_path)

    assert _deals(w)[0] == "¥205 · 5分钟前"
    assert _deal_item(w).font().bold()
    assert _deal_item(w).foreground().color().name() == "#e07000"


def test_cached_deals_survive_a_table_rebuild(window):
    """重画表格（拖拽排序、刷新清单、换主题）后缓存那组还在，年龄按锚点重算。"""
    w = window("10000008780\n")
    _seed_cache(w, deals=[{"price": "¥205", "time": "2小时前"}], deals_when=_ago(3600))
    w.LoadWatchlist(w.watchlist_path)

    w.RenderTable()

    assert _deals(w)[0] == "¥205 · 3小时前"


def test_cached_deal_without_an_anchor_shows_price_only(window):
    """有成交、却没有抓取时刻（老库补列留下的空洞）：时间留空，价格照显。"""
    w = window("10000008780\n")
    _seed_cache(w, deals=[{"price": "¥205", "time": "2小时前"}])
    with w.store.conn:
        w.store.conn.execute(
            "UPDATE items SET deals_updated_at = NULL WHERE cluster_id = '10000008780'"
        )

    w.LoadWatchlist(w.watchlist_path)

    assert _deals(w)[0] == "¥205"
    assert not _deal_item(w).font().bold()


@pytest.mark.parametrize(
    "text, elapsed, expected",
    [
        ("刚刚", 0, "刚刚"),
        ("刚刚", 120, "2分钟前"),
        ("2小时前", 3600, "3小时前"),
        ("8天前", 86400, "9天前"),  # 市集只说「天」，跨过一周也不改口说「1周前」
    ],
)
def test_reaged_deals_shift_by_the_elapsed(text, elapsed, expected):
    """对照表：原文 + 抓完之后又过了多久 = 现在该显示的说法。"""
    aged = app_module._reaged_deals([{"price": "¥205", "time": text}], elapsed)

    assert aged[0]["time"] == expected
    # 显示的说法和判定用的年龄得对得上：精确年龄要落在那句话的区间里
    # （「9天前」说的是"九天多、不到十天"，见 parser.age_bounds）
    lower, upper = parser.age_bounds(expected)
    assert lower <= aged[0]["age_seconds"] <= upper


def test_reaged_deal_with_an_unreadable_time_keeps_its_text():
    """认不出年龄的成交照旧显示原文（可能是绝对日期），只是不高亮。"""
    aged = app_module._reaged_deals([{"price": "¥205", "time": "很久以前"}], 3600)

    assert aged == [{"price": "¥205", "time": "很久以前", "age_seconds": None}]


def test_reaged_deal_without_an_anchor_drops_the_time():
    """连这组是什么时候抓的都认不出来，相对说法就一律留不得——价格是真的，照留。"""
    aged = app_module._reaged_deals([{"price": "¥205", "time": "2小时前"}], None)

    assert aged == [{"price": "¥205", "time": "", "age_seconds": None}]


def test_reaged_deals_skip_junk():
    """缓存是外部输入，形状不对的那条跳过，别把渲染卡住。"""
    aged = app_module._reaged_deals(
        [None, {"time": "1小时前"}, {"price": "¥205", "time": "1小时前"}], 0
    )

    assert [deal["price"] for deal in aged] == ["¥205"]


def test_this_round_deals_win_over_the_cache(window):
    """抓到新一轮就用新的，缓存那组只顶到抓取回填之前。"""
    w = window("10000008780\n")
    _seed_cache(
        w, deals=[{"price": "¥205", "time": "2小时前"}], deals_when=_ago(3 * 86400)
    )
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(deal_times=["5小时前"]))

    assert _deals(w) == ["¥205 · 5小时前", app_module.NO_DATA_TEXT, app_module.NO_DATA_TEXT]


def test_failed_fetch_keeps_showing_the_cached_deals(window):
    """这次没抓到不等于上次那几条不存在——跟价格一样退回缓存，而不是清成「—」。"""
    w = window("10000008780\n")
    _seed_cache(
        w, deals=[{"price": "¥205", "time": "2小时前"}], deals_when=_ago(3 * 86400)
    )
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_fail())

    assert _deals(w)[0] == "¥205 · 3天前"


def test_successful_fetch_without_deals_clears_the_cells(window):
    """抓到了、确实没有成交（比如售罄）：就别再摆着上一轮那几条。"""
    w = window("10000008780\n")
    _seed_cache(w, deals=[{"price": "¥205", "time": "刚刚"}], deals_when=_ago(60))
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_ok(avg=None))  # 响应里没有成交那一段

    assert _deals(w) == [app_module.NO_DATA_TEXT] * 3


# ---------------- 近期成交高亮 ----------------
#
# 阈值（默认 24 小时）内的成交在「成交①/②/③」里加粗 + 上配置色。
# 判定按每条成交自己的时间走，不依赖接口的排序。


def _deal_item(w, index=0):
    return w.table.item(0, app_module.COL_DEAL_BASE + index)


def _highlight_window(window, config_toml=None):
    """建一个单行窗口并载入清单（高亮用例都从这一步开始）。

    名字避开上面拖拽用例的 _loaded()——那个的第二个参数是清单条目，签名不一样。
    """
    w = window("10000008780\n", config_toml=config_toml)
    w.LoadWatchlist(w.watchlist_path)
    return w


def test_fresh_deal_is_highlighted(window):
    """24 小时内的成交加粗 + 用默认高亮色。"""
    w = _highlight_window(window)
    w.OnResultReady(0, result_ok(deal_times=["2小时前"]))

    item = _deal_item(w)
    assert item.text() == "¥205 · 2小时前"
    assert item.font().bold()
    assert item.foreground().color().name() == "#e07000"


def test_stale_deal_is_left_alone(window):
    """超过阈值的成交保持原样：不加粗，也不设前景色（留着走主题默认色）。"""
    w = _highlight_window(window)
    w.OnResultReady(0, result_ok(deal_times=["8天前"]))

    item = _deal_item(w)
    assert item.text() == "¥205 · 8天前"
    assert not item.font().bold()
    assert item.foreground().style() == Qt.NoBrush


def test_only_fresh_deals_are_highlighted(window):
    """三条成交各按自己的时间判定，只亮该亮的那几条。"""
    w = _highlight_window(window)
    w.OnResultReady(0, result_ok(deal_times=["2小时前", "8天前", "9小时前"]))

    assert _deal_item(w, 0).font().bold()
    assert not _deal_item(w, 1).font().bold()
    assert _deal_item(w, 2).font().bold()


@pytest.mark.parametrize(
    "time_text, expected",
    [
        ("刚刚", True),
        ("23小时前", True),
        ("24小时前", True),   # 阈值是「不超过」，边界算在内
        ("25小时前", False),
        ("2天前", False),
    ],
)
def test_highlight_threshold_boundary(window, time_text, expected):
    """阈值是「多少小时以内」，边界值算在内。"""
    w = _highlight_window(window)
    w.OnResultReady(0, result_ok(deal_times=[time_text]))
    assert _deal_item(w).font().bold() is expected


def test_threshold_comes_from_config(window):
    """阈值改成 1 小时后，2 小时前的成交就不再高亮。"""
    w = _highlight_window(window, config_toml="deal_highlight_within_hours = 1\n")
    w.OnResultReady(0, result_ok(deal_times=["2小时前"]))

    assert w.deal_highlight_seconds == 3600
    assert not _deal_item(w).font().bold()


def test_zero_threshold_disables_highlight(window):
    """阈值为 0 表示关闭高亮，再新鲜的成交也不上色。"""
    w = _highlight_window(window, config_toml="deal_highlight_within_hours = 0\n")
    w.OnResultReady(0, result_ok(deal_times=["刚刚"]))

    assert not _deal_item(w).font().bold()
    assert _deal_item(w).foreground().style() == Qt.NoBrush


def test_highlight_color_comes_from_config(window):
    """高亮色换成配置里的那个。"""
    w = _highlight_window(window, config_toml='deal_highlight_color = "#00ff00"\n')
    w.OnResultReady(0, result_ok(deal_times=["2小时前"]))

    assert _deal_item(w).foreground().color().name() == "#00ff00"


def test_unparsable_color_falls_back_instead_of_silently_losing_highlight(window):
    """配置写了个不存在的颜色名：退回默认色，而不是「功能看起来没生效」。"""
    w = _highlight_window(window, config_toml='deal_highlight_color = "orangejuice"\n')
    w.OnResultReady(0, result_ok(deal_times=["2小时前"]))

    assert _deal_item(w).foreground().color().name() == theme.DEAL_HIGHLIGHT_COLOR


def test_unknown_deal_time_is_not_highlighted(window):
    """时间认不出来时不上色——宁可少高亮一处，也不拿猜出来的新旧误导人。"""
    w = _highlight_window(window)
    w.OnResultReady(0, result_ok(deal_times=["很久以前"]))

    item = _deal_item(w)
    assert item.text() == "¥205 · 很久以前"  # 原文照旧显示，只是不上色
    assert not item.font().bold()


def test_highlight_survives_table_rebuild(window):
    """重画表格（拖拽排序、刷新清单、增删）后高亮还在。

    高亮走 FillRow -> SetDealCells，和抓取回填是同一条渲染路径，
    不能只在上一次回填时亮一下。
    """
    w = _highlight_window(window)
    w.OnResultReady(0, result_ok(deal_times=["2小时前"]))
    assert _deal_item(w).font().bold()

    w.RenderTable()

    assert _deal_item(w).font().bold()
    assert _deal_item(w).foreground().color().name() == "#e07000"


# ---------------- 顶部的「上次更新时间」 ----------------
#
# 首屏那几格价格是从缓存里搬出来的，得说清是什么时候抓的，不然看的人分不清
# 这是刚抓的还是上周的。取的是一屏数据里最新的那个抓取时刻（app.UpdateUpdatedLabel）。


def _updated_text(w):
    return w.updated_label.text()


def _parse_updated(w):
    """顶部那行里的时刻（datetime）——判「刚刷过」时用不着钉死到秒。"""
    return datetime.fromisoformat(
        _updated_text(w).removeprefix(app_module.LAST_UPDATE_PREFIX)
    )


def test_updated_label_says_never_fetched_on_a_fresh_cache(window):
    """缓存里一条都没抓到过：说「尚未抓取过」，不拿当前时间凑一个。"""
    w = window("10000008780\n")

    w.LoadWatchlist(w.watchlist_path)

    assert _updated_text(w) == app_module.NO_UPDATE_TEXT


def test_updated_label_shows_the_cached_stamp(window):
    """缓存里有抓取时刻，按「上次更新时间：yyyy-mm-dd hh:mm:ss」显示。"""
    w = window("10000008780\n")
    _seed_cache(w)

    w.LoadWatchlist(w.watchlist_path)

    assert _updated_text(w) == "上次更新时间：2026-09-16 10:30:00"


def test_updated_label_takes_the_newest_row(window):
    """多行各有各的抓取时刻，取最新的那个——跟行的顺序无关。

    第一行新、第二行旧，就是为了让「取最后一个」这种写法过不了。
    """
    w = window("10000008780\n10000008781\n")
    _seed_cache(w, when="2026-09-16T10:30:00")
    _seed_cache(w, cluster_id="10000008781", when="2026-09-18T09:05:07")

    w.LoadWatchlist(w.watchlist_path)

    assert _updated_text(w) == "上次更新时间：2026-09-18 09:05:07"


def test_updated_label_skips_unreadable_stamps(window):
    """老库补列留下的空时间戳、认不出的串都不算数，认得出来的那条照样用。"""
    w = window("10000008780\n10000008781\n")
    _seed_cache(w, when=None)
    _seed_cache(w, cluster_id="10000008781", when="上周三")

    w.LoadWatchlist(w.watchlist_path)

    assert _updated_text(w) == app_module.NO_UPDATE_TEXT


def test_updated_label_follows_a_successful_fetch(window):
    """抓完一条就往前走：屏幕上的价格变成刚抓的了，这个时间得跟着。"""
    w = window("10000008780\n")
    _seed_cache(w)
    w.LoadWatchlist(w.watchlist_path)
    assert _updated_text(w) == "上次更新时间：2026-09-16 10:30:00"

    w.OnResultReady(0, result_ok())

    stamp = _parse_updated(w)
    assert abs((datetime.now() - stamp).total_seconds()) < 60


def test_updated_label_ignores_a_failed_fetch(window):
    """这次没抓到，缓存里的价格还是老的那个，时间也就不该跟着变。"""
    w = window("10000008780\n")
    _seed_cache(w)
    w.LoadWatchlist(w.watchlist_path)

    w.OnResultReady(0, result_fail())

    assert _updated_text(w) == "上次更新时间：2026-09-16 10:30:00"


def test_updated_label_uses_the_muted_colour(window):
    """次要信息，跟「原价」那格同一个弱化色，别跟按钮抢眼。"""
    w = window("10000008780\n")
    for dark in (False, True):
        w.ApplyTheme(dark)
        assert theme.muted_color(dark).name() in w.updated_label.styleSheet()


def test_updated_label_does_not_widen_the_window(window):
    """这行字得自己占一行，不能塞进按钮行里。

    七个按钮已经占到 1265px（深色主题 1393），默认窗口才 1500；这行字再加进去就是
    1557，Qt 只好把窗口撑大——最小宽一旦超过 resize 的默认值，窗口尺寸就由它说了算。
    """
    w = window("10000008780\n")
    w.LoadWatchlist(w.watchlist_path)

    assert w.minimumSizeHint().width() <= w.width()

# ---------------- 分类 ----------------


CATEGORY_CONFIG = "categories_enabled = true\n"

CATEGORY_WATCHLIST = (
    "- 明日方舟\n"
    "10000000001 | 甲\n"
    "10000000002 | 乙\n"
    "- 初音未来\n"
    "10000000003 | 丙\n"
    "- 空分类\n"
    "- 未归类\n"
    "10000000004 | 丁\n"
)


def _category_window(window, config_toml=CATEGORY_CONFIG):
    w = window(CATEGORY_WATCHLIST, config_toml)
    assert w.LoadWatchlist(w.watchlist_path) is True
    return w


def test_categories_render_header_rows_and_mapping(window):
    """开启分类：每组一行表头；表格行号与商品下标分开记。"""
    w = _category_window(window)
    assert w.categories == ["明日方舟", "初音未来", "空分类", "未归类"]
    assert [item["entry"].cluster_id for item in w.rows] == [
        "10000000001", "10000000002", "10000000003", "10000000004",
    ]
    # 表头 0 / 甲 1 / 乙 2 / 表头 3 / 丙 4 / 表头 5 / 表头 6 / 丁 7
    assert w.table.rowCount() == 8
    assert w.ItemIndexAt(0) is None
    assert w.ItemIndexAt(1) == 0
    assert w.ItemIndexAt(2) == 1
    assert w.ItemIndexAt(3) is None
    assert w.ItemIndexAt(4) == 2
    assert w.TableRowOfItem(0) == 1
    assert w.TableRowOfItem(2) == 4
    assert "明日方舟" in w.table.item(0, 0).text()
    assert "初音未来" in w.table.item(3, 0).text()
    assert "空分类" in w.table.item(5, 0).text()
    assert w.table.verticalHeaderItem(0).text() == ""
    assert w.table.verticalHeaderItem(1).text() == "1"
    assert w.table.verticalHeaderItem(4).text() == "3"
    assert w.section_rows["初音未来"] == 3
    labels = [button.text() for button in w.category_buttons]
    assert labels[0] == "全部 4"
    assert "初音未来 1" in labels
    assert any(label.startswith("＋") for label in labels)


def test_categories_save_preserves_headers_and_empty_section(window, data_files):
    """收藏一下也会带着分类写回，空分类不能丢。"""
    w = _category_window(window)
    assert w.ToggleFavorite(1) is True  # 表格行 1 = 甲
    entries = links.load_links(str(data_files / "watchlist.txt"))
    assert [(e.cluster_id, e.category, e.favorite) for e in entries] == [
        ("10000000001", "明日方舟", True),
        ("10000000002", "明日方舟", False),
        ("10000000003", "初音未来", False),
        ("10000000004", "未归类", False),
    ]
    text = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    assert "- 空分类" in text


def test_categories_move_selected_to_end(window, data_files):
    """右键移动：选中的商品追加到目标分类末尾，并写回文件。"""
    w = _category_window(window)
    w.table.selectRow(1)  # 甲
    assert w.MoveSelectedToCategory("初音未来") is True
    assert [item["entry"].cluster_id for item in w.rows] == [
        "10000000002", "10000000003", "10000000001", "10000000004",
    ]
    assert [item["entry"].category for item in w.rows] == [
        "明日方舟", "初音未来", "初音未来", "未归类",
    ]
    entries = links.load_links(str(data_files / "watchlist.txt"))
    assert [(e.cluster_id, e.category) for e in entries] == [
        ("10000000002", "明日方舟"),
        ("10000000003", "初音未来"),
        ("10000000001", "初音未来"),
        ("10000000004", "未归类"),
    ]
    assert w.SelectedClusterIds() == {"10000000001"}


def test_categories_drag_only_within_category(window):
    """类内拖拽可以，跨类拖拽拒绝并提示。"""
    w = _category_window(window)
    w.OnRowsDropped([1], 3)  # 把甲拖到明日方舟末尾（下一类表头前）
    assert [item["entry"].cluster_id for item in w.rows[:2]] == [
        "10000000002", "10000000001",
    ]
    before = [item["entry"].cluster_id for item in w.rows]
    w.OnRowsDropped([2], 5)  # 把甲拖到初音未来的表头上
    assert [item["entry"].cluster_id for item in w.rows] == before
    assert "只能在本分类内" in w.progress_label.text()


def test_categories_switch_off_keeps_file_headers(window, data_files):
    """关掉分类只影响界面，写回时仍保留文件里的分类表头。"""
    w = _category_window(window, "")  # 默认关闭
    assert w.table.rowCount() == 4
    assert w.ItemIndexAt(0) == 0
    assert w.config["categories_enabled"] is False
    assert w.ToggleFavorite(0) is True
    entries = links.load_links(str(data_files / "watchlist.txt"))
    assert [(e.cluster_id, e.category) for e in entries] == [
        ("10000000001", "明日方舟"),
        ("10000000002", "明日方舟"),
        ("10000000003", "初音未来"),
        ("10000000004", "未归类"),
    ]


def test_categories_result_ready_targets_item_row_not_header(window):
    """抓取回填按商品下标找表格行，不能把结果写到表头上。"""
    w = _category_window(window)
    w.OnResultReady(1, result_ok(name="乙的新名", price="¥10"))
    assert w.table.item(2, app_module.COL_NAME).text() == "乙的新名"
    assert w.table.item(2, app_module.COL_PRICE).text() == "¥10"
    assert "甲" in w.table.item(1, app_module.COL_NAME).text()
    assert w.rows[1]["entry"].name == "乙的新名"


def test_categories_clear_prices_and_summary_jump(window):
    """清价与总结跳转都要先换算行号。"""
    w = _category_window(window)
    w.ClearPrices([1])
    assert w.table.item(2, app_module.COL_PRICE).text() == app_module.CLEARED_TEXT
    assert w.rows[1]["price_cleared"] is True
    assert w.OnSummaryItemClicked("10000000003") is True
    row = w.TableRowOfItem(2)
    assert w.table.currentRow() == row
    assert "第 3 件" in w.progress_label.text()


def test_categories_add_item_goes_to_unclassified(window, data_files, monkeypatch):
    """新添加的商品归入未归类，而不是掉进文件最后一个分类。"""
    class FakeDialog:
        def __init__(self, *args, **kwargs):
            pass

        def exec_(self):
            return QDialog.Accepted

        def text(self):
            return "10000000009 | 新商品"

    monkeypatch.setattr(app_module, "AddDialog", FakeDialog)
    w = _category_window(window)
    w.OnAdd()
    assert w.rows[-1]["entry"].cluster_id == "10000000009"
    assert w.rows[-1]["entry"].category == "未归类"
    entries = links.load_links(str(data_files / "watchlist.txt"))
    assert entries[-1].cluster_id == "10000000009"
    assert entries[-1].category == "未归类"



def test_categories_new_category_button_adds_empty_section(window, data_files, monkeypatch):
    """「＋ 分类」建的是空分类，插在未归类之前并立刻落盘。"""
    monkeypatch.setattr(
        app_module.QInputDialog, "getText", lambda *args, **kwargs: ("新分类", True)
    )
    w = _category_window(window)
    assert w.OnNewCategory() is None  # 槽函数按 Qt 习惯返回 None
    assert w.categories == ["明日方舟", "初音未来", "空分类", "新分类", "未归类"]
    assert w.section_rows["新分类"] == w.table.rowCount() - 3
    entries = links.load_links(str(data_files / "watchlist.txt"))
    assert [e.category for e in entries] == [
        "明日方舟", "明日方舟", "初音未来", "未归类",
    ]
    text = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    assert "- 新分类" in text
    assert text.index("- 新分类") < text.index("- 未归类")


def test_categories_add_pasted_sections(window, data_files, monkeypatch):
    """粘贴内容里的分类表头也认，新商品按表头归类，空分类一起保留。"""
    class FakeDialog:
        def __init__(self, *args, **kwargs):
            pass

        def exec_(self):
            return QDialog.Accepted

        def text(self):
            return "- 新分类\n10000000009 | 新商品\n- 空的新分类"

    monkeypatch.setattr(app_module, "AddDialog", FakeDialog)
    w = _category_window(window)
    w.OnAdd()
    added = next(item for item in w.rows if item["entry"].cluster_id == "10000000009")
    assert added["entry"].category == "新分类"
    assert w.rows[-1]["entry"].cluster_id == "10000000004"  # 未归类仍在最后
    assert w.categories == [
        "明日方舟", "初音未来", "空分类", "新分类", "空的新分类", "未归类",
    ]
    text = (data_files / "watchlist.txt").read_text(encoding="utf-8")
    assert "- 新分类" in text
    assert "- 空的新分类" in text


def test_categories_bar_survives_reload_and_save(window):
    """刷新/重写清单后分类按钮不能整排消失（窗口已经显示着时新建的按钮默认隐藏）。"""
    w = _category_window(window)
    w.show()
    assert w.category_buttons and w.category_scroll.isVisible()
    assert w.category_bar.height() > 10
    w.SaveWatchlist()
    assert w.category_buttons and w.category_scroll.isVisible()
    w.LoadWatchlist(w.watchlist_path)
    w.show()
    assert w.category_buttons and w.category_scroll.isVisible()
    assert w.category_bar.height() > 10
    assert w.category_buttons[0].isVisible()
    w.RenderTable()
    w.show()
    assert w.category_buttons and w.category_scroll.isVisible()
    assert w.category_bar.height() > 10
    assert w.category_buttons[0].isVisible()


# ---------------- 筛选 ----------------


FILTER_WATCHLIST = (
    "10000008780 | 初音未来 手办 | 20 | *\n"
    "10000000002 | 明日方舟 徽章 | 15\n"
    "10000000003 | 原神 立牌 | 20 | *\n"
    "10000000004 | 崩坏 挂件 | 20\n"
)


def _filter_window(window, config_toml=None):
    """四件商品：甲命中全部条件、乙都不命中、丙售罄、丁还没抓过。"""
    w = window(FILTER_WATCHLIST, config_toml)
    _seed_cache(
        w, price="¥10", lowest="¥10", avg="¥15", name="初音未来 手办"
    )
    _seed_cache(
        w, cluster_id="10000000002", price="¥20", lowest="¥10", avg="¥15",
        name="明日方舟 徽章",
    )
    _seed_cache(
        w, cluster_id="10000000003", price="¥10", lowest="¥10", avg="¥15",
        sold_out=True, name="原神 立牌",
    )
    w.LoadWatchlist(w.watchlist_path)
    return w


def _table_ids(w):
    """表格里当前显示的商品，按表格顺序（跳过分类表头行）。"""
    return [
        w.rows[item_index]["entry"].cluster_id
        for item_index in w.table_items
        if item_index is not None
    ]


@pytest.mark.parametrize("key, expected", [
    ("favorite", ["10000008780", "10000000003"]),
    ("lowest", ["10000008780"]),
    ("target", ["10000008780"]),
    ("avg", ["10000008780"]),
])
def test_filter_condition_buttons(window, key, expected):
    """四个条件开关各自筛出对得上的商品；售罄的不参与价格比较。"""
    w = _filter_window(window)

    w.filter_buttons[key].click()

    assert _table_ids(w) == expected
    assert w.filter_count_label.text() == (
        f"筛选出 {len(expected)} / 4 件"
    )


def test_filter_conditions_intersect(window):
    """同时勾多个条件取交集。"""
    w = _filter_window(window)

    w.filter_buttons["favorite"].click()
    w.filter_buttons["target"].click()

    assert _table_ids(w) == ["10000008780"]
    assert w.filter_count_label.text() == "筛选出 1 / 4 件"


def test_clear_filters_restores_every_row(window):
    """「清除筛选」把勾选、关键词和搜索词一起清掉，表格回到全部商品。"""
    w = _filter_window(window)
    w.filter_buttons["favorite"].click()
    w.filter_search.setText("初音")
    assert _table_ids(w) == ["10000008780"]

    w.btn_clear_filter.click()

    assert _table_ids(w) == [
        "10000008780", "10000000002", "10000000003", "10000000004",
    ]
    assert w.filter_count_label.text() == "共 4 件"
    assert not any(button.isChecked() for button in w.filter_buttons.values())
    assert w.filter_search.text() == ""
    assert w.filter_keyword == ""


def test_filter_bar_starts_collapsed_and_toggle_keeps_filters(window):
    """筛选栏默认收起；展开/收起只改显隐，已选条件和筛选结果都保留。"""
    w = window(FILTER_WATCHLIST)
    w.LoadWatchlist(w.watchlist_path)
    assert not w.filter_bar_widget.isVisibleTo(w)
    assert w.btn_toggle_filter.text() == app_module.FILTER_EXPAND_TEXT
    collapsed_icon = w.btn_toggle_filter.icon().cacheKey()
    assert not w.btn_toggle_filter.icon().isNull()

    w.btn_toggle_filter.click()
    assert w.filter_bar_widget.isVisibleTo(w)
    assert w.btn_toggle_filter.text() == app_module.FILTER_COLLAPSE_TEXT
    assert w.btn_toggle_filter.icon().cacheKey() != collapsed_icon  # 三角换了方向

    w.filter_buttons["favorite"].click()
    w.btn_toggle_filter.click()  # 收起
    assert not w.filter_bar_widget.isVisibleTo(w)
    assert _table_ids(w) == ["10000008780", "10000000003"]
    assert w.btn_toggle_filter.text() == app_module.FILTER_EXPAND_ACTIVE_TEXT

    w.btn_toggle_filter.click()  # 再展开，清掉筛选
    w.btn_clear_filter.click()
    w.btn_toggle_filter.click()  # 收起
    assert w.btn_toggle_filter.text() == app_module.FILTER_EXPAND_TEXT


def test_filter_keyword_presets_come_from_config(window):
    """关键词预设按配置列进下拉框，选中后按商品名包含筛选。"""
    w = window(FILTER_WATCHLIST, 'filter_keywords = ["初音", "原神"]\n')
    w.LoadWatchlist(w.watchlist_path)
    combo = w.filter_keyword_combo
    assert [combo.itemData(i) for i in range(combo.count())] == ["", "初音", "原神"]

    combo.setCurrentIndex(combo.findData("初音"))
    assert _table_ids(w) == ["10000008780"]

    combo.setCurrentIndex(0)
    assert len(_table_ids(w)) == 4


def test_filter_search_matches_name_id_shop_and_terms(window):
    """搜索匹配商品名 / ID / 店铺，空格分隔的多个词都须命中。"""
    w = window(FILTER_WATCHLIST)
    w.store.upsert_item(
        "10000000002", "明日方舟 徽章", None,
        shop={"item_id": "s1", "name": "某某小店", "self": False},
    )
    w.LoadWatchlist(w.watchlist_path)

    w.filter_search.setText("初音")
    assert _table_ids(w) == ["10000008780"]

    w.filter_search.setText("10000000003")
    assert _table_ids(w) == ["10000000003"]

    w.filter_search.setText("徽章 小店")
    assert _table_ids(w) == ["10000000002"]

    w.filter_search.setText("不存在")
    assert _table_ids(w) == []


def test_filter_search_matches_category_and_keeps_mapping(window):
    """分类也能搜到；开了分类时只画命中分类的表头，商品下标映射仍对得上。"""
    w = _category_window(window)
    w.filter_search.setText("初音未来")

    assert _table_ids(w) == ["10000000003"]
    assert w.table.rowCount() == 2  # 表头 + 丙
    assert w.ItemIndexAt(0) is None
    assert w.ItemIndexAt(1) == 2
    assert "初音未来" in w.table.item(0, 0).text()
    assert "1 件" in w.table.item(0, 0).text()


def test_filter_refreshes_when_a_fetch_result_changes_the_match(window):
    """筛选开着时抓取结果让商品刚跌破预期价：结果要写进去，行也要冒出来。"""
    w = window("10000008780 | 甲 | 40\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    w.filter_buttons["target"].click()
    assert _table_ids(w) == []

    w.OnResultReady(0, result_ok(price="¥30"))

    assert _table_ids(w) == ["10000008780"]
    assert w.store.get_item("10000008780")["price_text"] == "¥30"


def test_hidden_item_still_records_fetch_results(window):
    """被筛选藏起来的商品抓到结果照样写缓存，不能因为没画出来就丢掉。"""
    w = window("10000008780 | 甲\n")
    _seed_cache(w, price="¥50")
    w.LoadWatchlist(w.watchlist_path)
    w.filter_buttons["favorite"].click()  # 甲没收藏 -> 藏起来
    assert _table_ids(w) == []

    w.OnResultReady(0, result_ok(price="¥30"))

    assert w.store.get_item("10000008780")["price_text"] == "¥30"
    assert w.rows[0]["record"]["price_text"] == "¥30"
    assert _table_ids(w) == []  # 还是不符合收藏条件


def test_unfavoriting_hides_row_under_favorite_filter(window):
    """「收藏」筛选开着时取消收藏，那一行要跟着消失。"""
    w = window("10000008780 | 甲 | *\n10000000002 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    w.filter_buttons["favorite"].click()
    assert _table_ids(w) == ["10000008780"]

    assert w.ToggleFavorite(w.TableRowOfItem(0)) is True

    assert _table_ids(w) == []


def test_summary_jump_clears_filter_for_hidden_item(window):
    """总结里点了被筛选藏起来的商品：清掉筛选再定位，不能什么都不发生。"""
    w = window("10000008780 | 甲 | *\n10000000002 | 乙\n")
    w.LoadWatchlist(w.watchlist_path)
    w.filter_buttons["favorite"].click()
    assert _table_ids(w) == ["10000008780"]

    assert w.OnSummaryItemClicked("10000000002") is True

    assert _table_ids(w) == ["10000008780", "10000000002"]
    assert not w.filter_buttons["favorite"].isChecked()
    assert "已清除筛选" in w.progress_label.text()
