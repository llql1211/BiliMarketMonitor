"""history_store 的回归测试：建库、抓取并入、逐日聚合、清除与自愈降级。

只用 tmp_path 下的独立 history.db，绝不碰真实 data/；抓取结果走
parser.parse_cluster 构造，再显式设 ok/price，跟程序的真实调用口径一致。
"""

import sqlite3

import pytest

import history
import history_store
import parser


CAPTURED = 1766400000  # 北京时间 2025-12-22 18:40，固定在白天避免跨午夜抖动
TABLES = ("observed_low", "official_day", "local_day", "deal_record", "snapshot")


def _result(*, deals=None, points=None, sold_out=False, price="¥7.70"):
    """造一份经 parser 归一化的抓取结果，再按约定补上 ok / price。"""
    resp = {
        "success": True,
        "data": {
            "clusterBasicInfoFloorVO": {"clusterName": "测试商品"},
            "clusterPriceFloorVO": {"priceTag": {"firstPrice": 7.7}},
            "clusterPurchaseButton": {"buttonState": 2 if sold_out else 1},
            "clusterRecentBuyFloorVO": {
                "avgPrice": 7.7,
                "chartData": {"chartPoints": points or []},
                "recentDeals": deals or [],
            },
        },
    }
    p = parser.parse_cluster(resp)
    p["ok"] = True
    p["price"] = price
    return p


def _deal(price="7.70", time="刚刚", user="甲"):
    return {
        "dealPrice": price,
        "dealTime": time,
        "userName": user,
        "userAvatar": f"{user}_avatar",
    }


def _point(label, avg, volume):
    return {"dateLabel": label, "avgPrice": avg, "volume": volume}


def _rows(store, table, cluster_id="1001"):
    return [
        dict(row)
        for row in store.conn.execute(
            f"SELECT * FROM {table} WHERE cluster_id = ?", (cluster_id,)
        )
    ]


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "history.db")


@pytest.fixture
def store(db):
    st = history_store.HistoryStore(db)
    yield st
    st.close()


# ---------------- 建库 ----------------


def test_init_creates_all_tables(store):
    """新库建齐五张表，缺一张后续读写都会出错。"""
    names = {
        row[0]
        for row in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert set(TABLES) <= names
    assert store.notes == []


def test_reopen_same_db_keeps_history(db):
    """同一个文件重开（模拟重启）后数据和快照都还在。"""
    st = history_store.HistoryStore(db)
    st.record_fetch("1001", _result(deals=[_deal()]), CAPTURED)
    st.close()

    st2 = history_store.HistoryStore(db)
    assert len(_rows(st2, "local_day")) == 1
    assert len(_rows(st2, "deal_record")) == 1
    assert st2.series("1001")
    st2.close()


def test_size_bytes_reflects_file(store):
    """落盘库有实际大小（内存库另说）。"""
    assert store.size_bytes() > 0


# ---------------- 本机最低价 ----------------


def test_record_fetch_observed_low_only_decreases(store):
    """在售最低价只降不升：更贵的那轮不覆盖，更便宜的才写入。"""
    assert store.record_fetch("1001", _result(price="¥7.70"), CAPTURED) is True
    store.record_fetch("1001", _result(price="¥8.00"), CAPTURED + 60)
    assert _rows(store, "observed_low")[0]["low_fen"] == 770
    store.record_fetch("1001", _result(price="¥7.50"), CAPTURED + 120)
    rows = _rows(store, "observed_low")
    assert len(rows) == 1
    assert rows[0]["low_fen"] == 750
    assert rows[0]["day"] == history.beijing_day(CAPTURED)


def test_record_fetch_sold_out_does_not_record_low(store):
    """售罄那轮没有市集现价，不记最低价，也不改动已有的更低记录。"""
    store.record_fetch("1001", _result(price="¥7.70", sold_out=True), CAPTURED)
    assert _rows(store, "observed_low") == []

    store.record_fetch("1001", _result(price="¥7.70"), CAPTURED)
    store.record_fetch("1001", _result(price="¥8.00", sold_out=True), CAPTURED + 60)
    rows = _rows(store, "observed_low")
    assert len(rows) == 1 and rows[0]["low_fen"] == 770


# ---------------- 官方日线 ----------------


def test_record_fetch_official_day_later_overrides(db):
    """官方日线按抓取时刻判新旧：后抓到的覆盖，倒序送来的旧值不许回滚。"""
    st = history_store.HistoryStore(db)
    label = history.day_text(history.beijing_day(CAPTURED))
    st.record_fetch("1001", _result(points=[_point(label, "¥7.70", 5)]), CAPTURED)
    rows = _rows(st, "official_day")
    assert len(rows) == 1
    assert (rows[0]["avg_fen"], rows[0]["volume"]) == (770, 5)

    st.record_fetch("1001", _result(points=[_point(label, "¥7.75", 6)]), CAPTURED + 60)
    rows = _rows(st, "official_day")
    assert len(rows) == 1
    assert (rows[0]["avg_fen"], rows[0]["volume"]) == (775, 6)

    # 旧时刻的修订值送到时，不能把较新的数据盖回去
    st.record_fetch("1001", _result(points=[_point(label, "¥7.70", 5)]), CAPTURED)
    rows = _rows(st, "official_day")
    assert (rows[0]["avg_fen"], rows[0]["volume"]) == (775, 6)
    st.close()


# ---------------- 成交认领与逐日聚合 ----------------


def test_record_fetch_repeated_same_deal_not_double_counted(store):
    """同一批成交反复抓到只认领、不重复计数。"""
    result = _result(deals=[_deal()])
    assert store.record_fetch("1001", result, CAPTURED) is True
    assert _rows(store, "local_day")[0]["count"] == 1

    store.record_fetch("1001", result, CAPTURED + 60)
    rows = _rows(store, "local_day")
    assert len(rows) == 1
    assert rows[0]["count"] == 1 and rows[0]["sum_fen"] == 770
    assert len(_rows(store, "deal_record")) == 1


def test_record_fetch_aged_deal_not_double_counted_after_restart(db):
    """重启后再抓、成交原文从「刚刚」变老，依旧接着认领而不是记第二笔。"""
    st1 = history_store.HistoryStore(db)
    st1.record_fetch(
        "1001", _result(deals=[_deal(time="3小时前")]), CAPTURED
    )
    st1.close()

    st2 = history_store.HistoryStore(db)
    st2.record_fetch(
        "1001", _result(deals=[_deal(time="4小时前")]), CAPTURED + 3600
    )
    rows = _rows(st2, "local_day")
    assert len(rows) == 1
    assert rows[0]["count"] == 1 and rows[0]["sum_fen"] == 770
    assert len(_rows(st2, "deal_record")) == 1
    st2.close()


def test_record_fetch_finalized_deal_keeps_daily_aggregate(store):
    """成交离开近期列表后删掉记录，但已经并入的逐日聚合要保留。"""
    store.record_fetch("1001", _result(deals=[_deal()]), CAPTURED)
    assert len(_rows(store, "deal_record")) == 1
    before = _rows(store, "local_day")
    assert before[0]["count"] == 1 and before[0]["sum_fen"] == 770

    store.record_fetch("1001", _result(deals=[]), CAPTURED + 60)
    assert _rows(store, "deal_record") == []
    assert _rows(store, "local_day") == before  # 聚合原封不动


def test_record_fetch_exactness_is_tracked(store):
    """区间落在同一天的成交记 exact_count，跨午夜的不记。"""
    store.record_fetch("1001", _result(deals=[_deal(time="刚刚")]), CAPTURED)
    assert _rows(store, "local_day")[0]["exact_count"] == 1

    store.clear_item("1001")
    store.record_fetch("1001", _result(deals=[_deal(time="3天前")]), CAPTURED)
    row = _rows(store, "local_day")[0]
    assert row["exact_count"] == 0
    assert row["count"] == 1


def test_record_fetch_incomplete_marks_day_complete_zero(store):
    """间隔过久又有新成交时，受影响的日本地聚合标成 complete=0。"""
    store.record_fetch("1001", _result(deals=[_deal(time="3小时前")]), CAPTURED)
    assert _rows(store, "local_day")[0]["complete"] == 1

    # 隔了 1 小时，老成交变老（仍认领）且又冒出一笔新成交 → 有断档嫌疑
    store.record_fetch(
        "1001",
        _result(
            deals=[
                _deal(time="4小时前"),
                _deal(price="8.00", user="乙"),
            ]
        ),
        CAPTURED + 3600,
    )
    assert _rows(store, "local_day")[0]["complete"] == 0
    assert _rows(store, "local_day")[0]["count"] == 2


# ---------------- series ----------------


def test_series_does_not_fill_missing_categories_with_zero(store):
    """只有官方日线那天，其余类别给 None，不补零、不编造。"""
    label = history.day_text(history.beijing_day(CAPTURED))
    result = _result(points=[_point(label, "¥7.70", 3)])
    result["price"] = None  # 这轮没有在售报价，observed_low 不该出现
    store.record_fetch("1001", result, CAPTURED)

    out = store.series("1001")
    assert len(out) == 1
    row = out[0]
    assert row["day"] == history.beijing_day(CAPTURED)
    assert row["label"] == label
    assert row["avg_fen"] == 770 and row["volume"] == 3
    for field in ("low_fen", "observed_at", "count", "sum_fen", "exact_count", "complete"):
        # 缺的那类数据根本不出现在结果里，更不会被填成 0
        assert field not in row, field
        assert row.get(field) is None, field
    assert row["verified"] is False


def test_series_merges_sources_and_computes_verified(store):
    """同一天三类数据都在时合并成一行，笔数+均价对上则 verified=True。"""
    label = history.day_text(history.beijing_day(CAPTURED))
    store.record_fetch(
        "1001",
        _result(deals=[_deal()], points=[_point(label, "¥7.70", 1)]),
        CAPTURED,
    )
    out = store.series("1001")
    assert len(out) == 1
    row = out[0]
    assert row["low_fen"] == 770
    assert row["avg_fen"] == 770 and row["volume"] == 1
    assert row["count"] == 1 and row["sum_fen"] == 770
    assert row["exact_count"] == 1 and row["complete"] == 1
    assert row["verified"] is True


def test_series_verified_false_when_official_disagrees(store):
    """官方笔数/均价与本机对不上时 verified=False。"""
    label = history.day_text(history.beijing_day(CAPTURED))
    store.record_fetch(
        "1001",
        _result(deals=[_deal()], points=[_point(label, "¥7.71", 2)]),
        CAPTURED,
    )
    assert store.series("1001")[0]["verified"] is False


def test_series_unknown_cluster_is_empty(store):
    assert store.series("不存在的商品") == []
    assert store.series(None) == []


# ---------------- 清除 ----------------


def test_clear_item_removes_only_that_cluster(store):
    """清除单商品时五张表里该 id 的行全没，别的商品不受影响。"""
    label = history.day_text(history.beijing_day(CAPTURED))
    store.record_fetch(
        "1001",
        _result(deals=[_deal()], points=[_point(label, "¥7.70", 1)]),
        CAPTURED,
    )
    store.record_fetch("1002", _result(price="¥9.90"), CAPTURED)
    assert all(_rows(store, t) for t in TABLES)

    assert store.clear_item("1001") is True
    for table in TABLES:
        assert _rows(store, table, "1001") == []
    assert _rows(store, "observed_low", "1002")[0]["low_fen"] == 990


def test_clear_all_empties_every_table(store):
    """清空全库保留表结构，之后还能继续写入。"""
    label = history.day_text(history.beijing_day(CAPTURED))
    store.record_fetch(
        "1001",
        _result(deals=[_deal()], points=[_point(label, "¥7.70", 1)]),
        CAPTURED,
    )
    assert store.clear_all() is True
    for table in TABLES:
        assert list(store.conn.execute(f"SELECT * FROM {table}")) == []

    assert store.record_fetch("1002", _result(price="¥9.90"), CAPTURED) is True
    assert len(_rows(store, "observed_low", "1002")) == 1


# ---------------- 自愈降级与无效输入 ----------------


def test_corrupt_db_is_backed_up_and_rebuilt(tmp_path, db):
    """库损坏 → 改名备份、重建空库、记 notes，本轮照常可用。"""
    st = history_store.HistoryStore(db)
    st.record_fetch("1001", _result(price="¥7.70"), CAPTURED)
    st.close()

    with open(db, "wb") as fh:
        fh.write(b"this is definitely not a sqlite database" * 64)

    st2 = history_store.HistoryStore(db)
    assert st2.conn is not None
    assert st2.notes and any("损坏" in n and "备份" in n for n in st2.notes)
    assert list(tmp_path.glob("history.db.bad-*"))
    assert st2.series("1001") == []
    assert st2.record_fetch("1001", _result(price="¥7.70"), CAPTURED) is True
    st2.close()


def test_os_error_falls_back_to_memory(tmp_path, monkeypatch):
    """连文件都开不了（模拟权限问题）时退到内存库，notes 留痕。"""
    real_connect = sqlite3.connect

    def _blocked(path, *args, **kwargs):
        if path != ":memory:":
            raise OSError("模拟文件系统不可用")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(history_store.sqlite3, "connect", _blocked)
    st = history_store.HistoryStore(str(tmp_path / "history.db"))
    assert st.notes and any("不可用" in n for n in st.notes)
    assert st.size_bytes() == 0
    assert st.series("1001") == []
    assert st.record_fetch("1001", _result(price="¥7.70"), CAPTURED) is True
    assert st.series("1001")[0]["low_fen"] == 770
    st.close()


@pytest.mark.parametrize(
    "cluster_id, result",
    [
        (None, _result()),
        ("", _result()),
        (True, _result()),
        ("1001", None),
        ("1001", {}),
        ("1001", {"ok": False}),
    ],
)
def test_record_fetch_invalid_inputs(store, cluster_id, result):
    """clusterId 或结果无效时返回 False，一个字节都不写。"""
    assert store.record_fetch(cluster_id, result, CAPTURED) is False
    for table in TABLES:
        assert list(store.conn.execute(f"SELECT * FROM {table}")) == []


def test_record_fetch_bad_captured_at_falls_back_to_now(store):
    """captured_at 类型不对时退回当前时间，不抛异常、仍能落库。"""
    assert store.record_fetch("1001", _result(price="¥7.70"), "不是时间戳") is True
    rows = _rows(store, "observed_low")
    assert len(rows) == 1 and rows[0]["low_fen"] == 770


@pytest.mark.parametrize("cluster_id", [None, "", True])
def test_clear_item_invalid_input(store, cluster_id):
    assert store.clear_item(cluster_id) is False
