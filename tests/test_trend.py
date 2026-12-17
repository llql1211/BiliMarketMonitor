"""历史走势：抓取落库、走势窗口、清除历史的界面测试（全程离线、临时 data/）。"""

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QMessageBox

import app as app_module
import history
import history_store
import theme
import trend_dialog
from conftest import flush_deferred_deletes


def _result(price="¥7.70", chart=True, deals=True):
    data = {
        "clusterBasicInfoFloorVO": {"clusterName": "测试商品"},
        "clusterPriceFloorVO": {"priceTag": {"firstPrice": price}},
        "clusterHeaderFloorVO": {"clusterImgList": ["//i0.hdslb.com/a.jpg"]},
    }
    recent = {"avgPrice": "¥7.37"}
    if chart:
        recent["chartData"] = {
            "chartPoints": [
                {"dateLabel": "11-20", "avgPrice": "¥7", "volume": 2},
                {"dateLabel": "11-24", "avgPrice": "¥8.67", "volume": 3},
            ]
        }
    if deals:
        recent["recentDeals"] = [
            {"dealPrice": "¥7.70", "dealTime": "2天前",
             "userName": "变***", "userAvatar": "https://x/a.jpg"},
        ]
    data["clusterRecentBuyFloorVO"] = recent
    return app_module.parser.parse_cluster({"success": True, "data": data})


def _window(window, watchlist="10000008780 | 测试商品\n"):
    w = window(watchlist)
    w.LoadWatchlist(w.watchlist_path)
    return w


def _rows_demo():
    return [
        {"day": 20410, "label": "11-18", "low_fen": None, "avg_fen": 700,
         "volume": 2, "count": None, "sum_fen": None, "complete": 1,
         "verified": False},
        {"day": 20412, "label": "11-20", "low_fen": 740, "avg_fen": 737,
         "volume": 3, "count": 3, "sum_fen": 2211, "complete": 1,
         "verified": True},
        {"day": 20414, "label": "11-22", "low_fen": 770, "avg_fen": None,
         "volume": None, "count": 1, "sum_fen": 770, "complete": 0,
         "verified": False},
    ]


def test_parse_keeps_chart_and_full_deals():
    result = _result()
    assert len(result["chart_points"]) == 2
    assert len(result["recent_deals_full"]) == 1
    assert result["recent_deals_full"][0]["time"] == "2天前"


def test_fetch_writes_history_without_extra_request(window, data_files):
    w = _window(window)
    w.OnResultReady(0, _result())
    rows = w.history.series("10000008780")
    days = {r["day"] for r in rows}
    assert len(rows) >= 3  # 官方两点 + 本机最低价 + 本机成交
    assert any(r.get("low_fen") == 770 for r in rows)
    assert any(r.get("avg_fen") == 867 for r in rows)
    assert any(r.get("count") == 1 for r in rows)
    assert days  # 真的按日期存了
    assert (data_files / "history.db").exists()


def test_fetch_without_deals_does_not_break_history(window):
    w = _window(window)
    w.OnResultReady(0, _result(deals=False))
    assert w.history.series("10000008780")


def test_trend_dialog_shows_rows_and_ranges(qapp):
    seen = []

    def provider(days):
        seen.append(days)
        return _rows_demo(), 700, ""

    dialog = trend_dialog.TrendDialog("测试商品", "1", provider, False)
    assert "本机成交 2 天" in dialog.info.text()
    assert "官方日线 2 天" in dialog.info.text()
    assert "历史库" not in dialog.info.text()
    assert dialog.canvas.lowest_fen == 700
    dialog.combo.setCurrentIndex(1)
    qapp.processEvents()
    assert seen[-1] == 90
    assert dialog.canvas.lowest_fen == 700  # 切范围不改变全部日期的史低
    dialog.canvas.repaint()
    assert 7.0 in dialog.canvas._price_values()  # 史低落在价格轴范围内
    dialog.canvas.set_dark(True)
    dialog.close()
    dialog.deleteLater()
    flush_deferred_deletes(qapp)


def test_trend_dialog_opens_from_window_and_clears(window, qapp, msgboxes, monkeypatch):
    w = _window(window)
    w.table.selectRow(0)
    w.OnResultReady(0, _result())
    w.OnShowTrend()
    dialog = w.trend_dialog
    assert dialog is not None and dialog.isVisible()
    assert "测试商品" in dialog.windowTitle()
    assert dialog.canvas.lowest_fen == 770  # 史低参考线取自 cache.db 的史低价列

    dialog.btn_clear_item.click()
    assert msgboxes[-1]["kind"] == "question"
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    dialog.btn_clear_item.click()
    assert w.history.series("10000008780") == []
    assert "本机成交 0 天" in dialog.info.text()
    assert "历史数据已清除" in w.progress_label.text()

    dialog.close()
    qapp.processEvents()
    assert w.trend_dialog is None
    flush_deferred_deletes(qapp)


def test_trend_lowest_line_uses_cache_lowest_price(window, qapp):
    """史低虚线取「史低价」列，而不是从历史库逐日最低价另算一遍。"""
    w = _window(window)
    w.store.upsert_item(
        "10000008780", "测试商品", None,
        price_text="¥7.70", lowest_price="¥6.50",
    )
    w.table.selectRow(0)
    w.OnShowTrend()
    dialog = w.trend_dialog
    assert dialog.canvas.lowest_fen == 650
    dialog.close()
    qapp.processEvents()
    flush_deferred_deletes(qapp)


def test_clear_all_history_keeps_cache(window, qapp, msgboxes, monkeypatch):
    w = _window(window)
    w.OnResultReady(0, _result())
    assert w.store.get_item("10000008780") is not None
    w.table.selectRow(0)
    w.OnShowTrend()
    dialog = w.trend_dialog
    dialog.btn_clear_all.click()
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    dialog.btn_clear_all.click()
    assert w.history.series("10000008780") == []
    assert w.store.get_item("10000008780") is not None
    dialog.close()
    qapp.processEvents()
    flush_deferred_deletes(qapp)


def test_trend_follows_theme(window, qapp):
    w = _window(window)
    w.table.selectRow(0)
    w.OnShowTrend()
    dialog = w.trend_dialog
    w.SwitchTheme(True)
    assert dialog.dark is True and dialog.canvas.dark is True
    dialog.close()
    qapp.processEvents()
    flush_deferred_deletes(qapp)


def test_trend_column_opens_dialog_on_click(window, qapp):
    """表格多一列「价格走势」，每格写「查看」，点一下就开走势窗口。"""
    w = _window(window)
    assert w.table.horizontalHeaderItem(app_module.COL_TREND).text() == "价格走势"
    assert app_module.HEADERS.index("价格走势") < app_module.HEADERS.index("链接")
    cell = w.table.item(0, app_module.COL_TREND)
    assert cell.text() == "查看"
    assert "走势" in cell.toolTip()

    w.OnCellClick(0, app_module.COL_TREND)
    assert w.trend_dialog is not None and w.trend_dialog.isVisible()
    w.trend_dialog.close()
    qapp.processEvents()
    flush_deferred_deletes(qapp)


def test_volume_color_is_blue_and_distinct_from_price():
    """成交量用蓝柱，跟粉色均价线明确分开（深浅主题都要成立）。"""
    for dark in (False, True):
        blue = theme.trend_volume_color(dark)
        pink = theme.trend_official_color(dark)
        assert blue.blue() > blue.red()
        assert blue.name() != pink.name()


def test_trend_hover_snaps_to_a_date(qapp):
    """鼠标在哪个日期区间，竖虚线就吸附到那一天的列中心；移出绘图区就消失。"""
    canvas = trend_dialog.TrendCanvas(False)
    canvas.set_rows(_rows_demo())
    canvas.resize(700, 400)
    plot_w = 700 - trend_dialog.PLOT_LEFT - trend_dialog.PLOT_RIGHT
    step = plot_w / 3
    x = lambda i: int(trend_dialog.PLOT_LEFT + step * (i + 0.5))
    y = trend_dialog.PLOT_TOP + 20
    assert canvas.index_at(x(0), y) == 0
    assert canvas.index_at(x(1), y) == 1
    assert canvas.index_at(x(2), y) == 2
    assert canvas.index_at(trend_dialog.PLOT_LEFT - 5, y) is None
    canvas.hover_index = 1
    canvas.grab()  # 有悬停线时也画得出来
    canvas.close()
    canvas.deleteLater()
    flush_deferred_deletes(qapp)


def test_volume_bars_are_centered_on_the_day(qapp):
    """柱以当天那列的中线为轴：官方柱和本机柱同一套几何，都不许偏。

    官方柱曾经从 ``x + 1`` 起画，整根右偏了半根多；这里量渲染出来的像素，
    让「居中」有据可查，而不是靠读代码。
    """
    canvas = trend_dialog.TrendCanvas(False)
    canvas.set_rows([
        {"day": 1, "label": "11-20", "low_fen": None, "avg_fen": 700,
         "volume": 4, "count": None, "sum_fen": None, "complete": 1,
         "verified": False},
        {"day": 2, "label": "11-21", "low_fen": None, "avg_fen": None,
         "volume": None, "count": 4, "sum_fen": 2800, "complete": 1,
         "verified": False},
    ])
    canvas.resize(700, 400)
    image = QImage(canvas.size(), QImage.Format_ARGB32)
    image.fill(Qt.white)
    canvas.render(image)

    # 贴着绘图区底边扫一行：这一行上只有柱子（网格线更低、折线更高、日期字更低）
    y = canvas.height() - trend_dialog.PLOT_BOTTOM - 3
    background = image.pixelColor(0, y)
    spans, start = [], None
    for x in range(image.width()):
        filled = image.pixelColor(x, y) != background
        if filled and start is None:
            start = x
        elif not filled and start is not None:
            spans.append((start, x - 1))
            start = None
    if start is not None:
        spans.append((start, image.width() - 1))

    plot_w = canvas.width() - trend_dialog.PLOT_LEFT - trend_dialog.PLOT_RIGHT
    step = plot_w / len(canvas.rows)
    centers = [
        trend_dialog.PLOT_LEFT + step * (i + 0.5) for i in range(len(canvas.rows))
    ]
    assert len(spans) == len(centers)
    for (left, right), center in zip(spans, centers):
        # 柱宽是偶数像素时中线只能落在两个像素之间，所以留半像素的余地
        assert abs((left + right + 1) / 2 - center) <= 0.5

    canvas.close()
    canvas.deleteLater()
    flush_deferred_deletes(qapp)


def test_lowest_line_is_orange_and_under_the_daily_low(qapp):
    """史低价参考线换橙色，且压在每日最低价的绿线下面。

    两者说的是同一个价位，同色又叠在一起就分不出是哪条。这里让两天的最低价
    正好压在史低价上（绿线是横的、橙色虚线与它整条重合），再量像素：
    两天之间的那一段该是绿的（橙被盖住），两头露在绿线之外的那截才是橙的。
    """
    for dark in (False, True):
        orange = theme.trend_lowest_color(dark)
        green = theme.trend_low_color(dark)
        assert orange.name() != green.name()
        assert orange.red() > orange.green()  # 橙：红多于绿
        assert green.green() > green.red()  # 绿：反过来

    canvas = trend_dialog.TrendCanvas(False)
    canvas.set_rows([
        {"day": 1, "label": "11-20", "low_fen": 700, "avg_fen": None,
         "volume": None, "count": None, "sum_fen": None, "complete": 1,
         "verified": False},
        {"day": 2, "label": "11-21", "low_fen": 700, "avg_fen": None,
         "volume": None, "count": None, "sum_fen": None, "complete": 1,
         "verified": False},
    ], lowest_fen=700)
    canvas.resize(700, 400)
    image = QImage(canvas.size(), QImage.Format_ARGB32)
    image.fill(Qt.white)
    canvas.render(image)

    def is_green(color):
        return (color.green() > color.red() + 30
                and color.green() > color.blue() + 30)

    def is_orange(color):
        return (color.red() > color.green() + 30
                and color.green() > color.blue() + 30)

    plot_w = canvas.width() - trend_dialog.PLOT_LEFT - trend_dialog.PLOT_RIGHT
    step = plot_w / len(canvas.rows)
    xs = [
        int(trend_dialog.PLOT_LEFT + step * (i + 0.5))
        for i in range(len(canvas.rows))
    ]
    plot_h = canvas.height() - trend_dialog.PLOT_TOP - trend_dialog.PLOT_BOTTOM
    # 两天的中点这一列上，只有那条横着的绿线是绿的，用它认出线的位置
    middle = (xs[0] + xs[1]) // 2
    green_rows = [
        y for y in range(trend_dialog.PLOT_TOP, trend_dialog.PLOT_TOP + plot_h)
        if is_green(image.pixelColor(middle, y))
    ]
    assert green_rows, "两天的绿点之间该连成一条横线"
    line_y = green_rows[len(green_rows) // 2]

    covered = range(xs[0] + 5, xs[1] - 4)
    assert not any(is_orange(image.pixelColor(x, line_y)) for x in covered), \
        "史低价虚线不该盖在绿色最低价线上"
    # 虚线横贯整张图，绿线只连到两天那两点：两头露出来的那截得是橙的
    exposed = list(range(trend_dialog.PLOT_LEFT + 4, xs[0] - 4))
    exposed += list(range(xs[1] + 5, trend_dialog.PLOT_LEFT + plot_w - 3))
    assert any(is_orange(image.pixelColor(x, line_y)) for x in exposed)

    canvas.close()
    canvas.deleteLater()
    flush_deferred_deletes(qapp)


def test_data_dots_are_bolder_than_the_line(qapp):
    """数据点比折线粗一截：日期稀疏时量得出那「一坨」，日期密时不至于更小。"""
    assert trend_dialog.dot_size(400) == 8  # 上限：再疏也不超过 8
    assert trend_dialog.dot_size(20) == 6
    assert trend_dialog.dot_size(4) == 4  # 下限：再密也不小于 4
    sizes = [trend_dialog.dot_size(step) for step in range(1, 200)]
    assert sizes == sorted(sizes)  # 日期越密，点越小

    canvas = trend_dialog.TrendCanvas(False)
    canvas.set_rows([
        {"day": 1, "label": "11-20", "low_fen": 700, "avg_fen": None,
         "volume": None, "count": None, "sum_fen": None, "complete": 1,
         "verified": False},
        {"day": 2, "label": "11-21", "low_fen": 700, "avg_fen": None,
         "volume": None, "count": None, "sum_fen": None, "complete": 1,
         "verified": False},
    ])
    canvas.resize(700, 400)
    image = QImage(canvas.size(), QImage.Format_ARGB32)
    image.fill(Qt.white)
    canvas.render(image)

    def is_green(color):
        return (color.green() > color.red() + 30
                and color.green() > color.blue() + 30)

    plot_w = canvas.width() - trend_dialog.PLOT_LEFT - trend_dialog.PLOT_RIGHT
    step = plot_w / len(canvas.rows)
    xs = [
        int(trend_dialog.PLOT_LEFT + step * (i + 0.5))
        for i in range(len(canvas.rows))
    ]

    def green_rows(x):
        return [
            y for y in range(trend_dialog.PLOT_TOP,
                             canvas.height() - trend_dialog.PLOT_BOTTOM)
            if is_green(image.pixelColor(x, y))
        ]

    def longest_green_run(y):
        best = run = 0
        for x in range(xs[0] - 7, xs[0] + 8):
            run = run + 1 if is_green(image.pixelColor(x, y)) else 0
            best = max(best, run)
        return best

    dot_rows = green_rows(xs[0])
    assert len(dot_rows) >= 6  # 点：8 像素的实心圆
    assert len(dot_rows) > len(green_rows((xs[0] + xs[1]) // 2)) + 1  # 线：2.2 像素
    # 离圆心两像素那一行还得是一整段绿：只描边的话那里是两个小弧，中间空着
    center_y = (dot_rows[0] + dot_rows[-1]) // 2
    assert longest_green_run(center_y - 2) >= 5

    canvas.close()
    canvas.deleteLater()
    flush_deferred_deletes(qapp)
