"""history 的回归测试：北京时间归日、相对时间区间、成交认领与官方复核。

全部是纯逻辑测试：不碰数据库、不联网、不弹窗。基准时刻固定成整数时间戳，
免得用例跟着系统时钟漂移（1766400000 = 北京时间 2025-12-22 18:40）。
"""

from datetime import date, datetime

import pytest

import history


CAPTURED = 1766400000


def _day_number(year, month, day):
    """日历日编号，独立于 history.beijing_day 算，便于交叉验证。"""
    return (date(year, month, day) - date(1970, 1, 1)).days


def _beijing_noon(year, month, day):
    """北京时间某日 12:00 的 Unix 秒（归属该日，不会因时区偏移串到邻日）。"""
    return int(datetime(year, month, day, 12, tzinfo=history.BEIJING).timestamp())


def _obs(price=770, user="甲", start=0, end=0, seq=0):
    """直接造一条 observations 形态的观测，精准控制价格/用户/区间。"""
    return {
        "u": history.user_fingerprint(user, ""),
        "p": price,
        "s": start,
        "e": end,
        "seq": seq,
    }


# ---------------- beijing_day / day_text ----------------


def test_beijing_day_uses_fixed_utc8_offset():
    """接口是北京时间口径，固定偏移不看系统时区；UTC 零点还属于同一天。"""
    assert history.beijing_day(0) == 0                      # UTC 1970-01-01 00:00
    assert history.beijing_day(16 * 3600) == 1              # 北京 1970-01-02 00:00
    assert history.beijing_day(16 * 3600 - 1) == 0          # 差一秒仍是前一天
    assert history.beijing_day(CAPTURED) == _day_number(2025, 12, 22)


@pytest.mark.parametrize(
    "day, short, full",
    [
        (0, "01-01", "1970-01-01"),
        (1, "01-02", "1970-01-02"),
        (_day_number(2025, 12, 22), "12-22", "2025-12-22"),
        (_day_number(2026, 1, 1), "01-01", "2026-01-01"),  # 跨年后月日回卷
    ],
)
def test_day_text(day, short, full):
    """日编号 → MM-DD / YYYY-MM-DD，跨年时月日会回卷但全名不带错年份。"""
    assert history.day_text(day) == short
    assert history.day_text(day, full=True) == full


# ---------------- day_of_label ----------------


def test_day_of_label_full_and_month_day_forms():
    """带年份的完整日期直接用；只有月日时按抓取当天补年份。"""
    captured = _beijing_noon(2026, 11, 30)
    expected = _day_number(2026, 11, 24)
    assert history.day_of_label("2026-11-24", captured) == expected
    assert history.day_of_label("11-24", captured) == expected
    assert history.day_of_label(" 11/24 ", captured) == expected  # 斜杠与空白都容错


def test_day_of_label_crosses_year_backwards():
    """跨年后 1 月看到的「12-25」归到上一年，不会指到未来的 12 月。"""
    captured = _beijing_noon(2026, 1, 10)
    assert history.day_of_label("12-25", captured) == _day_number(2025, 12, 25)
    # 月日还没到（1/11 之后）才回溯，1/5 已经过去就留在今年
    assert history.day_of_label("01-15", captured) == _day_number(2025, 1, 15)
    assert history.day_of_label("01-05", captured) == _day_number(2026, 1, 5)


def test_day_of_label_full_past_year_not_rewritten():
    """明确给了年份时不去回溯上一年，哪怕日期离现在很近。"""
    captured = _beijing_noon(2026, 1, 10)
    assert history.day_of_label("2025-12-25", captured) == _day_number(2025, 12, 25)


def test_day_of_label_explicit_future_year_is_rejected_not_moved_back():
    """明确年份却在未来时不能当成「去年同一天」；否则明年的 1 月会混进今年曲线。"""
    captured = _beijing_noon(2026, 12, 30)
    assert history.day_of_label("2027-01-05", captured) is None


@pytest.mark.parametrize(
    "label",
    [
        None, 123, "", "   ", "abc", "11", "2026-11",
        "13-01", "11-32", "02-30", "2099-01-01", "x-y-z-1",
    ],
)
def test_day_of_label_rejects_bad_input(label):
    """类型不对、空、位数不对、越界、不存在的日子、仍是未来的年份一律 None。"""
    assert history.day_of_label(label, _beijing_noon(2026, 11, 30)) is None


# ---------------- estimate_day ----------------


def test_estimate_day_within_one_beijing_day_is_exact():
    """区间两端都落在同一个北京时间日内：日期确定。"""
    start = _beijing_noon(2026, 1, 10) - 3 * 3600   # 当天 09:00
    end = _beijing_noon(2026, 1, 10) + 11 * 3600    # 当天 23:00
    assert history.estimate_day(start, end) == (_day_number(2026, 1, 10), True)


def test_estimate_day_cross_midnight_is_inexact():
    """区间跨午夜：取中点归日，但必须标 exact=False。"""
    start = _beijing_noon(2026, 1, 10) + 11 * 3600  # 1/10 23:00
    end = _beijing_noon(2026, 1, 11) - 11 * 3600    # 1/11 01:00
    # 中点是 1/11 00:00，归到 1/11；exact 必须为 False
    assert history.estimate_day(start, end) == (_day_number(2026, 1, 11), False)


@pytest.mark.parametrize("start, end", [(None, 100), (100, None), (200, 100)])
def test_estimate_day_invalid_bounds(start, end):
    """缺端点或倒置区间给不出日期。"""
    assert history.estimate_day(start, end) == (None, False)


# ---------------- observations ----------------


def test_observations_convert_relative_age_to_absolute_interval():
    """「N天前」换成 [now-上界, now-下界] 的绝对闭区间；认不出的时间当成一点。"""
    deals = [
        {"price": "¥7.70", "time": "3天前", "user_name": "甲", "user_avatar": "a"},
        {"price": "¥8.00", "time": "刚刚", "user_name": "乙", "user_avatar": "b"},
        {"price": "¥9.00", "time": "昨天", "user_name": "丙", "user_avatar": "c"},
    ]
    obs = history.observations(deals, CAPTURED)
    assert len(obs) == 3

    assert obs[0]["p"] == 770
    # age_bounds("3天前") == (3*86400, 4*86400-1)
    assert obs[0]["s"] == CAPTURED - (4 * 86400 - 1)
    assert obs[0]["e"] == CAPTURED - 3 * 86400
    assert obs[0]["seq"] == 0
    assert obs[0]["u"] == history.user_fingerprint("甲", "a")

    assert obs[1]["p"] == 800
    assert obs[1]["s"] == CAPTURED - 60       # 刚刚 → age_bounds (0, 60)
    assert obs[1]["e"] == CAPTURED

    assert obs[2]["p"] == 900
    assert obs[2]["s"] == obs[2]["e"] == CAPTURED  # 时间认不出 → 抓取时刻这一点


def test_observations_skips_bad_deals_but_keeps_original_seq():
    """坏记录被跳过，seq 仍是原列表下标（认领顺序线索不能错位）。"""
    deals = [
        None,
        {"price": "面议", "time": "1天前"},
        {"price": "¥7.70", "time": "1天前", "user_name": "甲"},
        "garbage",
        {"price": "¥8.80", "time": None, "user_name": "乙"},
    ]
    obs = history.observations(deals, CAPTURED)
    assert [o["seq"] for o in obs] == [2, 4]
    assert [o["p"] for o in obs] == [770, 880]
    assert obs[1]["s"] == obs[1]["e"] == CAPTURED


@pytest.mark.parametrize("deals", [None, [], [None, {}, 42]])
def test_observations_empty(deals):
    """没有可用成交时返回空列表。"""
    assert history.observations(deals, CAPTURED) == []


def test_user_fingerprint_is_stable_and_anonymous():
    """指纹只由名字+头像决定，同样的输入永远同样的串，且不含原文。"""
    fp = history.user_fingerprint("甲", "avatar-a")
    assert fp == history.user_fingerprint("甲", "avatar-a")
    assert fp != history.user_fingerprint("乙", "avatar-a")
    assert len(fp) == 16
    assert "甲" not in fp and "avatar" not in fp


# ---------------- official_points ----------------


def test_official_points_sorts_dedups_and_drops_bad_rows():
    """官方日线：按日期升序、同日后来者覆盖，坏数据（volume/价格/日期）丢弃。"""
    captured = _beijing_noon(2026, 11, 30)
    points = [
        {"date_label": "11-24", "avg_price": "¥7.70", "volume": 10},
        {"date_label": "2026-11-22", "avg_price": "¥8.00", "volume": 20},
        {"date_label": "11-24", "avg_price": "¥7.75", "volume": 12},  # 覆盖前一条
        {"date_label": "11-25", "avg_price": "¥7.60", "volume": -1},  # 负笔数
        {"date_label": "11-26", "avg_price": "面议", "volume": 5},    # 价格坏
        {"date_label": "bad-date", "avg_price": "¥7.70", "volume": 5},
        None,
        {"date_label": "11-27", "avg_price": "¥7.50", "volume": True},  # bool 不是 int
        {"date_label": "11-28", "avg_price": "¥7.40", "volume": "5"},  # 字符串笔数
    ]
    out = history.official_points(points, captured)
    assert out == [
        {"day": _day_number(2026, 11, 22), "avg_fen": 800, "volume": 20},
        {"day": _day_number(2026, 11, 24), "avg_fen": 775, "volume": 12},
    ]


def test_official_points_cross_year_label():
    """官方只给月日时，跨年的「12-25」同样归到上一年。"""
    captured = _beijing_noon(2026, 1, 10)
    out = history.official_points(
        [{"date_label": "12-25", "avg_price": "¥7.70", "volume": 3}], captured
    )
    assert out == [{"day": _day_number(2025, 12, 25), "avg_fen": 770, "volume": 3}]


@pytest.mark.parametrize("points", [None, [], [None, "x"]])
def test_official_points_empty(points):
    assert history.official_points(points, CAPTURED) == []


# ---------------- match_deals ----------------


def test_match_deals_same_deal_aging_is_claimed_once():
    """同一笔过一天从「3天前」变成「4天前」，仍只认领一次，不当新成交。"""
    previous = history.observations(
        [{"price": "¥7.70", "time": "3天前", "user_name": "甲", "user_avatar": "a"}],
        CAPTURED,
    )
    later = CAPTURED + 86400
    current = history.observations(
        [{"price": "¥7.70", "time": "4天前", "user_name": "甲", "user_avatar": "a"}],
        later,
    )
    out = history.match_deals(previous, current, later, CAPTURED)
    assert len(out["matched"]) == 1
    assert out["fresh"] == []
    assert out["finalized"] == []
    assert out["order"] == [("m", 0)]
    assert out["matched"][0]["last_seen"] == later
    assert out["matched"][0]["s"] == current[0]["s"]
    assert out["matched"][0]["e"] == current[0]["e"]
    # 一天间隔虽然久，但列表没变、也没有新成交，不算断档
    assert out["incomplete"] is False


def test_match_deals_aging_narrows_to_intersection():
    """时间往前挪了一点、区间仍有重叠时认领成功，且区间收窄到交集。"""
    old = _obs(start=CAPTURED - 14399, end=CAPTURED - 10800, seq=0)  # 3小时前的区间
    new = _obs(start=CAPTURED - 12599, end=CAPTURED - 9000, seq=0)   # 1800s 后同格
    out = history.match_deals([old], [new], CAPTURED + 1800, CAPTURED)
    assert len(out["matched"]) == 1
    assert out["matched"][0]["s"] == CAPTURED - 12599
    assert out["matched"][0]["e"] == CAPTURED - 10800


def test_match_deals_different_users_same_price_not_mistaken():
    """同价但用户不同、成交时刻也相隔很远：不能把两笔认成同一笔。"""
    previous = [_obs(price=770, user="甲", start=CAPTURED - 11 * 86400,
                     end=CAPTURED - 10 * 86400, seq=0)]
    current = [_obs(price=770, user="乙", start=CAPTURED - 3 * 86400 + 1,
                    end=CAPTURED - 2 * 86400, seq=0)]
    out = history.match_deals(previous, current, CAPTURED, CAPTURED)
    assert out["matched"] == []
    assert len(out["fresh"]) == 1 and out["fresh"][0]["u"] == current[0]["u"]
    assert len(out["finalized"]) == 1
    assert out["finalized"][0]["u"] == previous[0]["u"]


def test_match_deals_new_deal_beside_matched_one():
    """老成交被认领，同时冒出的另一笔记成新成交，顺序里两种标记都在。"""
    old = _obs(price=770, user="甲", start=CAPTURED - 60, end=CAPTURED, seq=0)
    new = _obs(price=880, user="乙", start=CAPTURED - 60, end=CAPTURED, seq=1)
    out = history.match_deals([old], [old, new], CAPTURED, CAPTURED)
    assert len(out["matched"]) == 1
    assert len(out["fresh"]) == 1 and out["fresh"][0]["p"] == 880
    assert out["finalized"] == []
    assert out["order"] == [("m", 0), ("f", 0)]


def test_match_deals_finalizes_deals_that_left_the_list():
    """前一版有两条、这版只剩一条：没被认领的那条进入 finalized。"""
    a = _obs(price=770, user="甲", start=CAPTURED - 60, end=CAPTURED, seq=0)
    b = _obs(price=880, user="乙", start=CAPTURED - 60, end=CAPTURED, seq=1)
    out = history.match_deals([a, b], [a], CAPTURED, CAPTURED)
    assert len(out["matched"]) == 1 and out["matched"][0]["u"] == a["u"]
    assert out["fresh"] == []
    assert len(out["finalized"]) == 1 and out["finalized"][0]["u"] == b["u"]


def test_match_deals_incomplete_needs_long_gap_and_change():
    """断档 = 间隔超过 1800s 且列表有变动；间隔短或列表没变都不算。"""
    old = _obs(price=770, user="甲", start=CAPTURED - 60, end=CAPTURED, seq=0)
    fresh = _obs(price=880, user="乙", start=CAPTURED - 60, end=CAPTURED, seq=1)
    current = [old, fresh]
    assert history.match_deals([old], current, CAPTURED + 600, CAPTURED)["incomplete"] is False
    assert history.match_deals([old], current, CAPTURED + 3600, CAPTURED)["incomplete"] is True
    # 隔得久但一条没变，也没有新成交 → 不算断档
    assert history.match_deals([old], [old], CAPTURED + 3600, CAPTURED)["incomplete"] is False
    # 没有上一版快照（首次抓取）→ 无从判断间隔
    assert history.match_deals([], current, CAPTURED, None)["incomplete"] is False


def test_match_deals_too_many_fresh_is_incomplete():
    """一次冒出超过 10 条新成交，即便没有历史基准也按截断/断档处理。"""
    current = [
        _obs(price=770 + i, user=f"用户{i}", start=CAPTURED - i - 1,
             end=CAPTURED - i, seq=i)
        for i in range(11)
    ]
    out = history.match_deals([], current, CAPTURED, None)
    assert len(out["fresh"]) == 11
    assert out["incomplete"] is True


# ---------------- rounded_avg / verified ----------------


@pytest.mark.parametrize(
    "sum_fen, count, expected",
    [
        (770, 1, 770),
        (2310, 3, 770),
        (2311, 3, 770),   # 770.33 → 770
        (2312, 3, 771),   # 770.67 → 771
        (1550, 2, 775),
        (0, 0, None),
        (770, 0, None),
        (770, -1, None),
        (770, 1.5, None),
        (1.5, 2, None),
    ],
)
def test_rounded_avg(sum_fen, count, expected):
    """按分求平均并四舍五入到分；笔数非法或为 0 返回 None。"""
    assert history.rounded_avg(sum_fen, count) == expected


def test_verified_requires_complete_matching_count_and_avg():
    """笔数一致、均价到分一致、且 complete=1 才算和官方对上。"""
    local = {"count": 3, "sum_fen": 2312, "complete": 1}  # 均价 771 分
    official = {"volume": 3, "avg_fen": 771}
    assert history.verified(local, official) is True
    assert history.verified({**local, "complete": 0}, official) is False  # 断档
    assert history.verified({**local, "count": 2}, official) is False     # 笔数不符
    assert history.verified({**local, "sum_fen": 2310}, official) is False  # 差一分
    assert history.verified(local, {**official, "avg_fen": 770}) is False
    assert history.verified(None, official) is False
    assert history.verified(local, None) is False
    assert history.verified({}, official) is False
