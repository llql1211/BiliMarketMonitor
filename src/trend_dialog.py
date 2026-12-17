"""历史走势窗口：自绘的价格折线与成交量柱状图，不引入图表依赖。

窗口只认已经取好的数据（provider 返回的行）和两个清除回调信号，
不认识数据库、也不发请求；重画、换主题、切换范围都在这里收口。
"""

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QFont, QPainter, QPen
from PyQt5.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

import history
import theme

RANGES = (("最近 30 天", 30), ("最近 90 天", 90), ("全部", None))

EMPTY_TEXT = "还没有历史数据。抓取几次之后，这里会出现\n本机每天看到的最低价，以及成交均价和成交量的走势。"

# 绘图区留白；paintEvent 和鼠标命中测试共用，避免两处对不上
PLOT_LEFT, PLOT_RIGHT, PLOT_TOP, PLOT_BOTTOM = 54, 52, 84, 26


def _yuan(fen) -> str:
    if fen is None:
        return "—"
    return f"¥{fen / 100:.2f}"


def _amount(fen) -> str:
    if fen is None:
        return "—"
    return "¥" + (f"{fen / 100:.2f}" if fen % 100 else str(fen // 100))


def dot_size(step: float) -> int:
    """数据点的直径：约列间距的 1/3，夹在 4~8 像素之间。

    点太细就看不出「这一天有个数」（官方日线稀疏时一天只有一个点，最需要
    看清的就是它），太粗又会在日期密的时候跟相邻的点连成一条粗带。
    """
    return max(4, min(8, int(step / 3)))


class TrendCanvas(QWidget):
    """上下两栏：上栏价格折线，下栏成交量柱；共用日期横轴。"""

    def __init__(self, dark: bool, parent=None):
        super().__init__(parent)
        self.dark = dark
        self.rows = []
        self.lowest_fen = None
        self.hover_index = None
        self.setMinimumSize(520, 380)
        self.setMouseTracking(True)

    def set_rows(self, rows, lowest_fen=None):
        self.rows = list(rows or [])
        self.lowest_fen = lowest_fen
        if self.hover_index is not None and self.hover_index >= len(self.rows):
            self.hover_index = None
        self.update()

    def set_dark(self, dark):
        self.dark = bool(dark)
        self.update()

    def _price_values(self):
        values = []
        for row in self.rows:
            for key in ("low_fen", "avg_fen"):
                value = row.get(key)
                if value is not None:
                    values.append(value / 100)
            count = row.get("count")
            if count:
                values.append(row["sum_fen"] / count / 100)
        if self.lowest_fen is not None:
            values.append(self.lowest_fen / 100)
        return values

    def _volume_values(self):
        values = []
        for row in self.rows:
            for key in ("volume", "count"):
                value = row.get(key)
                if value is not None:
                    values.append(value)
        return values

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if not self.rows:
            painter.setPen(theme.muted_color(self.dark))
            painter.drawText(self.rect(), Qt.AlignCenter, EMPTY_TEXT)
            return

        width, height = self.width(), self.height()
        # 价格和成交量共用一张图：左轴 ¥，右轴笔数；top 留出五行图例
        left, right, top, bottom = (
            PLOT_LEFT, PLOT_RIGHT, PLOT_TOP, PLOT_BOTTOM
        )
        plot = _Rect(left, top, width - left - right, height - top - bottom)

        prices = self._price_values()
        lo, hi = (min(prices), max(prices)) if prices else (0, 10)
        if hi - lo < 0.5:
            lo -= 0.25
            hi += 0.25
        pad = (hi - lo) * 0.12
        lo -= pad
        hi += pad
        volumes = self._volume_values()
        max_volume = max(volumes) if volumes else 1
        # 右轴取整到 4 的倍数，五条网格线才不会出现 5/4/2/1/0 这种跳号
        max_volume = max(4, ((max_volume + 3) // 4) * 4)

        grid = QPen(theme.trend_grid_color(self.dark))
        grid.setStyle(Qt.DashLine)
        label_color = theme.muted_color(self.dark)
        painter.setFont(QFont(self.font().family(), 8))

        # 横向网格：左轴价格，右轴成交量笔数，同一条线两种读法
        for index in range(5):
            y = int(plot.y + plot.h * index / 4)
            painter.setPen(grid)
            painter.drawLine(plot.x, y, plot.x + plot.w, y)
            price = hi - (hi - lo) * index / 4
            volume = max_volume - max_volume * index / 4
            painter.setPen(label_color)
            painter.drawText(
                0, y - 7, left - 6, 16, Qt.AlignRight, f"¥{price:.1f}"
            )
            painter.drawText(
                width - right + 6, y - 7, right - 6, 16,
                Qt.AlignLeft, f"{int(round(volume))} 笔",
            )

        count = len(self.rows)
        step = plot.w / count
        xs = [int(plot.x + step * (i + 0.5)) for i in range(count)]

        def y_price(value):
            return int(plot.y + plot.h * (hi - value) / (hi - lo))

        def y_volume(value):
            return int(plot.y + plot.h * (max_volume - value) / max_volume)

        # 柱画在折线下面：同一张图上线不该被柱子切断
        official_color = theme.trend_volume_color(self.dark)
        local_color = theme.trend_local_color(self.dark)
        official_color.setAlpha(170)  # 柱压淡一点，别盖住价格线
        local_color.setAlpha(150)
        bar_w = max(2, min(14, int(step / 2) - 1))
        for x, row in zip(xs, self.rows):
            # 柱以当天那列的中线 x 为轴左右对称，官方柱和本机柱同一套几何；
            # 两者不会并排画（官方有数据就以官方为准），所以也不需要错开
            bar_x = x - bar_w // 2
            volume = row.get("volume")
            if volume is not None:
                # 官方有数据就以官方为准，本机那天的推算不再并排画
                top_y = y_volume(volume)
                painter.fillRect(bar_x, top_y, bar_w,
                                 plot.y + plot.h - top_y, official_color)
            elif row.get("count") is not None:
                local_count = row["count"]
                top_y = y_volume(local_count)
                painter.fillRect(bar_x, top_y, bar_w,
                                 plot.y + plot.h - top_y, local_color)

        # 史低价（缓存里历次抓到的最低现价）：橙色横贯整张图的虚线，
        # 不随上方范围切换而变；轴范围已把它算进去，不会画到框外。
        # 画在价格线之前：它跟每日最低价的绿线是同一个价位的两种说法，
        # 重合时该让绿线压在上面，颜色再分开一档（橙 / 绿）就不至于糊成一根。
        if self.lowest_fen is not None:
            lowest_y = y_price(self.lowest_fen / 100)
            pen = QPen(theme.trend_lowest_color(self.dark))
            pen.setStyle(Qt.DashLine)
            pen.setWidthF(1.4)
            painter.setPen(pen)
            painter.drawLine(plot.x, lowest_y, plot.x + plot.w, lowest_y)

        # 本机最低价：绿色折线，只连确实抓到过的日期
        dot = dot_size(step)
        self._line(painter, xs, [(y_price(r["low_fen"] / 100)
                                  if r.get("low_fen") is not None else None)
                                 for r in self.rows],
                   theme.trend_low_color(self.dark), 2.2, dot)
        # 官方均价：粉线
        self._line(painter, xs, [(y_price(r["avg_fen"] / 100)
                                  if r.get("avg_fen") is not None else None)
                                 for r in self.rows],
                   theme.trend_official_color(self.dark), 2.2, dot)
        # 本机均价：官方没公布的那天才画灰线，有官方数据就以官方为准
        local_points = []
        for row in self.rows:
            if row.get("avg_fen") is not None or not row.get("count"):
                local_points.append(None)
            else:
                local_points.append(y_price(row["sum_fen"] / row["count"] / 100))
        self._line(painter, xs, local_points,
                   theme.trend_local_color(self.dark), 1.4, dot)

        # 日期刻度：密的时候隔几个画一个，避免糊成一片
        every = max(1, (count + 7) // 8)
        painter.setPen(label_color)
        for index, x in enumerate(xs):
            if index % every and index != count - 1:
                continue
            painter.drawText(x - 22, height - bottom + 4, 44, 18,
                             Qt.AlignCenter, self.rows[index]["label"])

        # 悬停竖虚线：吸附到鼠标所在的那个日期，随日期切换而移动
        if self.hover_index is not None and 0 <= self.hover_index < len(xs):
            pen = QPen(theme.muted_color(self.dark))
            pen.setStyle(Qt.DashLine)
            pen.setWidthF(1.0)
            painter.setPen(pen)
            hover_x = xs[self.hover_index]
            painter.drawLine(hover_x, plot.y, hover_x, plot.y + plot.h)

        self._legend(painter, plot.x + 6, 4)

    def _line(self, painter, xs, ys, color, width, dot=4):
        pen = QPen(color)
        pen.setWidthF(width)
        painter.setPen(pen)
        segments = []
        current = []
        for x, y in zip(xs, ys):
            if y is None:
                if len(current) > 1:
                    segments.append(current)
                current = []
            else:
                current.append((x, y))
        if len(current) > 1:
            segments.append(current)
        for segment in segments:
            for start, end in zip(segment, segment[1:]):
                painter.drawLine(start[0], start[1], end[0], end[1])
        # 数据点压在折线上：点比线宽，露出来才看得出那是「测到的一天」。
        # 实心（不设画刷的话 Qt 只描边，放大后是一串空心圈）
        painter.setBrush(color)
        for x, y in zip(xs, ys):
            if y is not None:
                painter.drawEllipse(x - dot // 2, y - dot // 2, dot, dot)
        painter.setBrush(Qt.NoBrush)

    def _legend(self, painter, x, y):
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        items = [
            ("在售最低价（本机观测）", theme.trend_low_color(self.dark), 0, False),
            ("成交均价（官方，左轴 ¥）", theme.trend_official_color(self.dark), 13, False),
            ("本机整理（仅无官方数据时）", theme.trend_local_color(self.dark), 26, False),
            ("成交量（官方，右轴 笔）", theme.trend_volume_color(self.dark), 39, False),
        ]
        if self.lowest_fen is not None:
            items.append((
                f"史低价（本机历次最低） {_yuan(self.lowest_fen)}",
                theme.trend_lowest_color(self.dark), 52, True,
            ))
        for text, color, dy, dashed in items:
            pen = QPen(color)
            if dashed:
                pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            painter.drawLine(x, y + dy + 5, x + 18, y + dy + 5)
            painter.setPen(theme.muted_color(self.dark))
            painter.drawText(x + 23, y + dy, 240, 14, Qt.AlignLeft, text)

    def mouseMoveEvent(self, event):
        if not self.rows:
            return
        index = self.index_at(event.x(), event.y())
        if index is None:
            if self.hover_index is not None:
                self.hover_index = None
                self.update()
            QToolTip.hideText()
            return
        if index != self.hover_index:
            self.hover_index = index
            self.update()
        row = self.rows[index]
        local = ""
        if row.get("count"):
            if row.get("avg_fen") is not None:
                status = "本机推算，图上以官方为准"
            elif row.get("verified"):
                status = "本机整理 · 与官方一致"
            else:
                status = (
                    "覆盖不完整" if row.get("complete") != 1
                    else "本机整理 · 待复核"
                )
            local = (
                f"\n本机成交：{row['count']} 笔 · 均价 "
                f"{_yuan(row['sum_fen'] / row['count'])}（{status}）"
            )
        official = ""
        if row.get("avg_fen") is not None:
            official = (
                f"\n官方成交：{row['volume']} 笔 · 均价 {_yuan(row['avg_fen'])}"
            )
        low = ""
        if row.get("low_fen") is not None:
            low = f"\n本机最低价：{_yuan(row['low_fen'])}"
        text = history.day_text(row["day"], full=True) + low + local + official
        QToolTip.showText(event.globalPos(), text, self)

    def leaveEvent(self, _event):
        if self.hover_index is not None:
            self.hover_index = None
            self.update()
        QToolTip.hideText()

    def index_at(self, x, y):
        """鼠标位置对应的日期下标；不在绘图区时返回 None。"""
        if not self.rows:
            return None
        plot_w = self.width() - PLOT_LEFT - PLOT_RIGHT
        plot_h = self.height() - PLOT_TOP - PLOT_BOTTOM
        if plot_w <= 0 or plot_h <= 0:
            return None
        if not (PLOT_LEFT <= x <= PLOT_LEFT + plot_w
                and PLOT_TOP <= y <= PLOT_TOP + plot_h):
            return None
        step = plot_w / len(self.rows)
        return min(len(self.rows) - 1, int((x - PLOT_LEFT) / step))


class _Rect:
    __slots__ = ("x", "y", "w", "h")

    def __init__(self, x, y, w, h):
        self.x, self.y, self.w, self.h = x, y, max(0, w), max(0, h)


class TrendDialog(QDialog):
    """走势窗口。provider(days) 返回该范围的行；days=None 表示全部。"""

    clear_item_requested = pyqtSignal()
    clear_all_requested = pyqtSignal()

    def __init__(self, name: str, cluster_id: str, provider, dark: bool,
                 parent=None):
        super().__init__(parent)
        self.cluster_id = cluster_id
        self.provider = provider
        self.dark = bool(dark)
        self.setWindowTitle(f"价格走势 · {name or cluster_id}")
        self.resize(760, 620)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("范围："))
        self.combo = QComboBox()
        for label, days in RANGES:
            self.combo.addItem(label, days)
        self.combo.currentIndexChanged.connect(self.reload)
        top.addWidget(self.combo)
        top.addStretch()
        self.info = QLabel()
        self.info.setWordWrap(True)
        layout.addLayout(top)
        self.canvas = TrendCanvas(self.dark)
        layout.addWidget(self.canvas, 1)
        layout.addWidget(self.info)
        note = QLabel(
            "官方统计图每日 1 点更新昨日数据，只能显示抓取时接口仍在返回的日期。\n"
            "没有数据的日期留空，不按 0 处理。\n"
            "灰色是官方还没公布那天的本机整理数据；官方有数据就以官方为准。"
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        buttons = QDialogButtonBox()
        self.btn_clear_item = buttons.addButton("清除本商品历史…",
                                                QDialogButtonBox.ActionRole)
        self.btn_clear_all = buttons.addButton("清除全部历史…",
                                               QDialogButtonBox.ActionRole)
        close_button = buttons.addButton(QDialogButtonBox.Close)
        close_button.setText("关闭")
        self.btn_clear_item.clicked.connect(self.clear_item_requested.emit)
        self.btn_clear_all.clicked.connect(self.clear_all_requested.emit)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.reload()

    def selected_days(self):
        return self.combo.currentData()

    def reload(self):
        rows, lowest_fen, note = self.provider(self.selected_days())
        self.canvas.set_rows(rows, lowest_fen)
        local_days = sum(1 for row in rows if row.get("count"))
        official_days = sum(1 for row in rows if row.get("avg_fen") is not None)
        checked = sum(1 for row in rows if row.get("verified"))
        self.info.setText(
            f"本机成交 {local_days} 天 · "
            f"官方日线 {official_days} 天 · 已复核 {checked} 天"
            + (f" · {note}" if note else "")
        )

    def set_dark(self, dark):
        self.dark = bool(dark)
        self.canvas.set_dark(self.dark)
