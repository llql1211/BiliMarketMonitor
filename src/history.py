"""历史走势的纯逻辑：成交去重、相对时间归日、与官方逐日数据复核。

不碰数据库、不碰界面，也不发请求：只处理已经解析好的字典。
成交没有 ID，只有「2天前」这种区间和脱敏用户，所以这里的一切都是推断；
推断值带 exact / complete 标记，只有跟官方公布的均价、笔数对上时才算验证。
"""

import hashlib
from datetime import datetime, timedelta, timezone

import parser as price_parser

BEIJING_OFFSET = 8 * 3600  # 接口是北京时间口径，固定偏移，不看系统时区
BEIJING = timezone(timedelta(hours=8))


def beijing_day(timestamp: int) -> int:
    """Unix 秒 → 北京时间日历日编号（1970-01-01 为 0）。"""
    return (int(timestamp) + BEIJING_OFFSET) // 86400


def day_text(day: int, full: bool = False) -> str:
    """日历日编号 → "MM-DD" / "YYYY-MM-DD"。"""
    date = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
        days=int(day), hours=8
    )
    return date.strftime("%Y-%m-%d" if full else "%m-%d")


def day_of_label(label, captured_at: int) -> int | None:
    """官方 dateLabel（"11-24" / "2026-11-24"）→ 日历日编号。

    官方只给月日，不给年份：优先取不晚于抓取当天的最近一次同月同日，
    所以跨年后 1 月看到的「12-25」会归到上一年。
    """
    if not isinstance(label, str):
        return None
    text = label.strip()
    if not text:
        return None
    captured_day = beijing_day(captured_at)
    try:
        parts = [int(p) for p in text.replace("/", "-").split("-") if p]
    except ValueError:
        return None
    explicit_year = len(parts) == 3
    if explicit_year:
        year, month, day = parts
    elif len(parts) == 2:
        month, day = parts
        today = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
            days=captured_day, hours=8
        )
        year = today.year
    else:
        return None
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        candidate = datetime(year, month, day, tzinfo=BEIJING)
    except ValueError:
        return None
    day_number = (candidate.date() - datetime(1970, 1, 1).date()).days
    if day_number > captured_day:  # 月日口径下可能是去年的
        if explicit_year:
            return None  # 明确写了年份却还在未来，是坏数据，不能偷偷改成去年
        try:
            candidate = datetime(year - 1, month, day, tzinfo=BEIJING)
            day_number = (candidate.date() - datetime(1970, 1, 1).date()).days
        except ValueError:
            return None
    return day_number if day_number <= captured_day else None


def user_fingerprint(name: str, avatar: str) -> str:
    """用户名 + 头像 → 单向指纹。历史库只留这串，不留原始用户名和头像地址。"""
    raw = f"{name or ''}\0{avatar or ''}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:16]


def estimate_day(start: int, end: int) -> tuple[int | None, bool]:
    """成交时刻区间 → (推断日期, 是否确定落在同一天)。

    接口只给「N天前」这种整天粒度的相对时间，单个区间往往横跨午夜，
    给不出唯一日期；取区间中点所在的那天作为**推断**，并标明不确定。
    区间本身只落在一整天里时才算 exact。
    """
    if start is None or end is None or start > end:
        return None, False
    exact = beijing_day(start) == beijing_day(end)
    return beijing_day((start + end) // 2), exact


def observations(deals, captured_at: int) -> list:
    """完整成交列表 → 可比对观测：{u, p, s, e, seq}。

    s/e 是成交时刻的绝对区间（Unix 秒），由「N天前」加上抓取时刻换算；
    认不出相对时间的记录以抓取时刻当作一个点，日期只能是抓取当天。
    """
    out = []
    now = int(captured_at)
    for seq, deal in enumerate(deals or []):
        if not isinstance(deal, dict):
            continue
        price = price_parser.price_fen(deal.get("price"))
        if price is None:
            continue
        bounds = price_parser.age_bounds(deal.get("time"))
        if bounds:
            start = now - bounds[1]
            end = now - bounds[0]
        else:
            start = end = now
        out.append(
            {
                "u": user_fingerprint(deal.get("user_name"), deal.get("user_avatar")),
                "p": price,
                "s": start,
                "e": end,
                "seq": seq,
            }
        )
    return out


def official_points(points, captured_at: int) -> list:
    """官方 chartPoints → {day, avg_fen, volume}，按日期排序去重（后来者覆盖）。"""
    by_day = {}
    for point in points or []:
        if not isinstance(point, dict):
            continue
        day = day_of_label(point.get("date_label"), captured_at)
        avg = price_parser.price_fen(point.get("avg_price"))
        volume = point.get("volume")
        if day is None or avg is None or isinstance(volume, bool) \
                or not isinstance(volume, int) or volume < 0:
            continue
        by_day[day] = {"day": day, "avg_fen": avg, "volume": volume}
    return [by_day[day] for day in sorted(by_day)]


def _overlap(a_start, a_end, b_start, b_end) -> int:
    """两个闭区间的重叠秒数（按整点向下取整的口径留一小时宽限）。"""
    return min(a_end + 3600, b_end) - max(a_start - 3600, b_start)


def _score(old: dict, new: dict) -> int | None:
    """同一笔成交的匹配分数；认作不同笔返回 None。"""
    if old.get("p") != new.get("p"):
        return None
    overlap = _overlap(old["s"], old["e"], new["s"], new["e"])
    if overlap <= 0:
        return None
    if old.get("u") == new.get("u"):
        return 100 + min(overlap, 86400) // 86400
    # 头像/脱敏名偶尔会变，只有价格和时间大面积重合时才勉强认作同一笔
    return 10 if overlap >= 43200 else None


def match_deals(previous: list, current: list, captured_at: int,
                previous_at: int | None) -> dict:
    """把这次看到的成交与库里还没离场的记录做一对一认领。

    返回 matched（要更新的老记录，带新区间）/ fresh（新记录）/ finalized
    （离开列表的记录，聚合后删掉）/ incomplete（间隔太久或有截断嫌疑）。
    贪心按新列表顺序配：接口按成交先后排列，顺序本身是很强的线索。
    """
    taken = set()
    matched = []
    fresh = []
    order = []  # 当前列表的顺序：("m"|"f", 下标)，存进快照供下次一对一认领
    for new in current:
        best = None
        best_score = None
        for index, old in enumerate(previous):
            if index in taken:
                continue
            score = _score(old, new)
            if score is None:
                continue
            if best_score is None or score > best_score:
                best, best_score = (index, old), score
        if best is None:
            order.append(("f", len(fresh)))
            fresh.append(dict(new))
            continue
        index, old = best
        taken.add(index)
        start = max(old["s"], new["s"])
        end = min(old["e"], new["e"])
        if start > end:  # 宽限内靠上的边，保留老区间，别把区间弄空
            start, end = old["s"], old["e"]
        updated = dict(old)
        updated.update(
            {"s": start, "e": end, "seq": new["seq"], "last_seen": captured_at}
        )
        order.append(("m", len(matched)))
        matched.append(updated)

    finalized = [old for i, old in enumerate(previous) if i not in taken]
    gap = None if previous_at is None else int(captured_at) - int(previous_at)
    incomplete = bool(
        gap is not None and gap > 1800 and (fresh or len(current) >= 50)
    ) or len(fresh) > 10
    return {
        "matched": matched,
        "fresh": fresh,
        "finalized": finalized,
        "order": order,
        "incomplete": incomplete,
    }


def rounded_avg(sum_fen: int, count: int) -> int | None:
    """分总和 ÷ 笔数，四舍五入到分；没有成交返回 None。"""
    if not isinstance(count, int) or count <= 0 or not isinstance(sum_fen, int):
        return None
    return int(round(sum_fen / count))


def verified(local: dict | None, official: dict | None) -> bool:
    """本机逐日数据是否与官方对上：笔数一致、均价到分一致，且没有断档嫌疑。"""
    if not local or not official or local.get("complete") != 1:
        return False
    count = local.get("count")
    if not isinstance(count, int) or count != official.get("volume"):
        return False
    return rounded_avg(local.get("sum_fen", 0), count) == official.get("avg_fen")
