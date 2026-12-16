"""parser 的回归测试：统一结果结构、价格格式化、成交截断与缩略图补全。"""

import pytest

import parser


def _base_response():
    """一份字段齐全的 cluster_info 响应。"""
    return {
        "success": True,
        "data": {
            "clusterBasicInfoFloorVO": {"clusterName": "测试商品"},
            "clusterPriceFloorVO": {"priceTag": {"firstPrice": 44.5}},
            "clusterRecentBuyFloorVO": {
                "avgPrice": 50,
                "recentDeals": [
                    {"dealPrice": 48, "dealTime": "3天前"},
                    {"dealPrice": 50, "dealTime": "5天前"},
                    {"dealPrice": 52, "dealTime": "1周前"},
                ],
            },
            "clusterHeaderFloorVO": {"clusterImgList": ["//i0.hdslb.com/x.jpg"]},
        },
    }


# ---------------- parse_error ----------------


def test_parse_error_structure():
    """parse_error 只填 error 字段，其余全部是空占位，供界面显示失败态。"""
    result = parser.parse_error(ValueError("boom"))
    assert result == {
        "ok": False,
        "error": "boom",
        "name": None,
        "price": None,
        "reference_price": None,
        "avg_price": None,
        "deals": [],
        "chart_points": [],
        "recent_deals_full": [],
        "image_url": None,
        "sold_out": False,
        "stock_count": None,
        "item_id": None,
        "self_hint": False,
    }


# ---------------- parse_cluster 完整响应 ----------------


def test_parse_cluster_full_response():
    """字段齐全时名称/价格/均价/成交/缩略图都能取到，且 ok 为 True。"""
    result = parser.parse_cluster(_base_response())
    assert result["ok"] is True
    assert result["error"] is None
    assert result["name"] == "测试商品"
    assert result["price"] == "¥44.5"
    assert result["avg_price"] == "¥50"
    assert result["deals"] == [
        {"price": "¥48", "time": "3天前", "age_seconds": 3 * 86400},
        {"price": "¥50", "time": "5天前", "age_seconds": 5 * 86400},
        {"price": "¥52", "time": "1周前", "age_seconds": 7 * 86400},
    ]
    assert result["image_url"] == "https://i0.hdslb.com/x.jpg"


def test_parse_cluster_truncates_deals_to_limit():
    """成交多于 RECENT_DEALS_COUNT 时只保留前几条，防界面被刷爆。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["recentDeals"] = [
        {"dealPrice": i, "dealTime": f"{i}天前"} for i in range(5)
    ]
    result = parser.parse_cluster(resp)
    assert len(result["deals"]) == parser.RECENT_DEALS_COUNT
    assert [d["price"] for d in result["deals"]] == ["¥0", "¥1", "¥2"]


def test_history_keeps_every_recent_deal_not_just_displayed_three():
    """表格只显示 3 条，但历史库要吃下接口给的整份近期成交（实测 50 条）。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["recentDeals"] = [
        {"dealPrice": i, "dealTime": f"{i}天前", "userName": f"u{i}"}
        for i in range(50)
    ]
    result = parser.parse_cluster(resp)
    assert len(result["deals"]) == parser.RECENT_DEALS_COUNT
    assert len(result["recent_deals_full"]) == 50
    assert result["recent_deals_full"][-1]["price"] == "¥49"


def test_parse_official_chart_accepts_string_volumes():
    """官方 chartPoints[].volume 实测是字符串 "2"，不能被当成坏点丢掉。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["chartData"] = {
        "chartPoints": [
            {"dateLabel": "11-20", "avgPrice": "¥7", "volume": "2"},
            {"dateLabel": "11-22", "avgPrice": "¥7.37", "volume": "3"},
            {"dateLabel": "11-24", "avgPrice": "¥8.67", "volume": 3},
            {"dateLabel": "11-25", "avgPrice": "¥8", "volume": "bad"},
            {"dateLabel": "11-26", "avgPrice": "¥8", "volume": "2.5"},
        ]
    }
    result = parser.parse_cluster(resp)
    assert result["chart_points"] == [
        {"date_label": "11-20", "avg_price": "¥7", "volume": 2},
        {"date_label": "11-22", "avg_price": "¥7.37", "volume": 3},
        {"date_label": "11-24", "avg_price": "¥8.67", "volume": 3},
    ]


def test_parse_cluster_filters_non_dict_deals():
    """recentDeals 混入非 dict 元素（None/字符串）时被过滤掉，不抛异常。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["recentDeals"] = [
        {"dealPrice": 1, "dealTime": "1天前"},
        None,
        "garbage",
    ]
    result = parser.parse_cluster(resp)
    # 源码先按条数截取再过滤非 dict，所以这里只剩第一条
    assert result["deals"] == [{"price": "¥1", "time": "1天前", "age_seconds": 86400}]


# ---------------- 价格格式化（经 firstPrice 路径） ----------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        (44, "¥44"),
        (44.5, "¥44.5"),
        ("¥205", "¥205"),
        ("￥205", "￥205"),  # 全角 ¥ 也原样保留
        ("205", "¥205"),
        (" 205 ", "¥205"),  # 先 str().strip() 再拼前缀
        (None, None),
        ("", None),
        ("   ", None),  # 纯空白串按「没抓到」处理，不再产出孤零零的 "¥"
        (True, None),   # bool 是 int 的子类，不能被当成价格
        (float("inf"), None),  # inf/nan 会让 "¥{value:g}" 变成 ¥inf / ¥nan
        (float("nan"), None),
        ({"a": 1}, None),  # 类型完全不对时也不再 str() 一下塞进表格
    ],
)
def test_price_formats(raw, expected):
    """各种价格形态经 firstPrice 路径后的展示值，防止格式化回归。"""
    resp = _base_response()
    resp["data"]["clusterPriceFloorVO"]["priceTag"]["firstPrice"] = raw
    assert parser.parse_cluster(resp)["price"] == expected


# ---------------- 原价（划线价）与售罄 ----------------


@pytest.mark.parametrize(
    "tag, expected",
    [
        ({"price": "110", "priceSymbol": "¥"}, "¥110"),
        ({"price": 110, "priceSymbol": "¥"}, "¥110"),
        ({"price": "110"}, "¥110"),          # 没有 priceSymbol 时退回 ¥
        ({"price": "¥110", "priceSymbol": "¥"}, "¥110"),  # 价格自带符号，别拼成 ¥¥110
        ({"price": "110", "priceSymbol": "$"}, "$110"),   # 符号以接口为准
        ({"price": None, "priceSymbol": "¥"}, None),      # 售罄时整组不返回
        ({"priceSymbol": "¥"}, None),
        ({"price": ""}, None),
        ({"price": "   "}, None),
        ({"price": {"a": 1}}, None),
        (None, None),
        ("not-a-dict", None),
    ],
)
def test_reference_price_from_price_tag(tag, expected):
    """原价取 priceTag.price 并带上接口给的货币符号（实测是 "¥"）。"""
    resp = _base_response()
    resp["data"]["clusterPriceFloorVO"]["priceTag"] = tag
    assert parser.parse_cluster(resp)["reference_price"] == expected


def test_parse_cluster_full_response_has_reference_price():
    """字段齐全时原价也跟着出来，界面才有「现价 / 原价」两列可比。"""
    resp = _base_response()
    resp["data"]["clusterPriceFloorVO"]["priceTag"] = {
        "firstPrice": "44",
        "firstPriceSymbol": "¥",
        "price": "110",
        "priceSymbol": "¥",
    }
    result = parser.parse_cluster(resp)
    assert result["price"] == "¥44"
    assert result["reference_price"] == "¥110"
    assert result["sold_out"] is False


@pytest.mark.parametrize(
    "button, expected",
    [
        ({"buttonState": 2, "buttonText": "已售罄"}, True),
        ({"buttonState": 1, "buttonText": "最低价仅1件"}, False),
        ({"buttonState": 3}, False),   # 已下架：没见过实例，先不当售罄
        ({"buttonState": 4}, False),   # 未开始
        ({"buttonText": "已售罄"}, False),  # 没有 buttonState 时不猜
        ({"buttonState": "2"}, False),
        ({"buttonState": True}, False),  # bool 是 int 的子类，别被当成 2
        ({"buttonState": None}, False),
        (None, False),
        ("not-a-dict", False),
    ],
)
def test_sold_out_follows_button_state(button, expected):
    """售罄只认 buttonState == 2；认不出来的一律当在售。"""
    resp = _base_response()
    if button is None:
        resp["data"].pop("clusterPurchaseButton", None)
    else:
        resp["data"]["clusterPurchaseButton"] = button
    assert parser.parse_cluster(resp)["sold_out"] is expected


def test_sold_out_response_holds_the_reference_price_as_first_price():
    """售罄商品的实测形状：priceTag 里没有 price，firstPrice 装的是原价。

    拿真实响应（10000001660）改的：同款在售时划线价 138，售罄后 firstPrice
    就是 138——所以这时候的「现价」必须由界面标成售罄，不能冒充市集现价。
    """
    resp = _base_response()
    resp["data"]["clusterPriceFloorVO"]["priceTag"] = {
        "firstPriceType": 3,
        "firstPrice": "138",
        "firstPricePrefix": "",
        "firstPriceSymbol": "¥",
    }
    resp["data"]["clusterPurchaseButton"] = {
        "buttonState": 2,
        "buttonText": "已售罄",
        "buttonDisabled": True,
    }
    result = parser.parse_cluster(resp)
    assert result["price"] == "¥138"
    assert result["reference_price"] is None  # 接口没给，界面显示 "—"
    assert result["sold_out"] is True


# ---------------- 剩余件数 ----------------


@pytest.mark.parametrize(
    "button, expected",
    [
        # 实测就这几种文案，件数只在货少时才报
        ({"buttonState": 1, "buttonText": "最低价仅1件"}, 1),
        ({"buttonState": 1, "buttonText": "最低价仅2件"}, 2),
        ({"buttonState": 1, "buttonText": "最低价仅3件"}, 3),
        ({"buttonState": 1, "buttonText": "当前最低价"}, None),
        ({"buttonState": 2, "buttonText": "已售罄"}, None),
        # 认不出来的形状一律当"没有件数"：不编数字，也不抛异常
        ({"buttonState": 1}, None),
        ({"buttonState": 1, "buttonText": ""}, None),
        ({"buttonState": 1, "buttonText": None}, None),
        ({"buttonState": 1, "buttonText": 123}, None),
        ({"buttonState": 1, "buttonText": "仅剩 0 件"}, None),
        (None, None),
        ("not-a-dict", None),
    ],
)
def test_stock_count_follows_button_text(button, expected):
    """剩余件数只从按钮文案里认「仅N件」；另外两种文案都没有数字可报。"""
    resp = _base_response()
    if button is None:
        resp["data"].pop("clusterPurchaseButton", None)
    else:
        resp["data"]["clusterPurchaseButton"] = button
    assert parser.parse_cluster(resp)["stock_count"] == expected


# ---------------- 缺成交字段 ----------------


@pytest.mark.parametrize("payload", [None, "not-a-dict", 42])
def test_missing_or_invalid_recent_vo(payload):
    """clusterRecentBuyFloorVO 缺失或不是 dict 时均价为空、成交列表为空。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"] = payload
    result = parser.parse_cluster(resp)
    assert result["ok"] is True  # 名称和价格还在，商品本身有效
    assert result["avg_price"] is None
    assert result["deals"] == []


# ---------------- data 字段异常 ----------------


def test_data_not_dict_reports_missing_data():
    """data 不是 dict 时按「缺少 data 字段」失败，不能抛异常。"""
    result = parser.parse_cluster({"success": True, "data": "oops"})
    assert result["ok"] is False
    assert result["error"] == "响应缺少 data 字段"


def test_data_missing_falls_into_invalid_cluster_path():
    """现状：data 整个缺失时被 or 成空 dict，走的是「clusterId 失效」分支。"""
    result = parser.parse_cluster({"success": True})
    assert result["ok"] is False
    assert "clusterId" in result["error"]


# ---------------- 失效 clusterId ----------------


def test_empty_data_is_invalid_cluster_id():
    """data 里只有 clusterId（商品已失效）时明确标失败，提示里带 clusterId。"""
    result = parser.parse_cluster({"success": True, "data": {"clusterId": "123"}})
    assert result["ok"] is False
    assert "clusterId" in result["error"]


@pytest.mark.parametrize(
    "patch_key, patch_value",
    [
        ("clusterBasicInfoFloorVO", {"clusterName": "有名字"}),
        ("clusterPriceFloorVO", {"priceTag": {"firstPrice": 1}}),
        ("clusterHeaderFloorVO", {"clusterImgList": ["//i0.hdslb.com/a.jpg"]}),
    ],
)
def test_any_single_field_keeps_ok(patch_key, patch_value):
    """名称/价格/缩略图只要有其一就算有效，防止误判成失效。"""
    resp = {"success": True, "data": {"clusterId": "123", patch_key: patch_value}}
    result = parser.parse_cluster(resp)
    assert result["ok"] is True


# ---------------- 缩略图补全 ----------------


@pytest.mark.parametrize(
    "img_list, expected",
    [
        (["//i0.hdslb.com/x.jpg"], "https://i0.hdslb.com/x.jpg"),
        (["i0.hdslb.com/x.jpg"], "https://i0.hdslb.com/x.jpg"),
        (["https://i0.hdslb.com/x.jpg"], "https://i0.hdslb.com/x.jpg"),
        ([], None),
        ([""], None),
        ([123], None),
        (None, None),
    ],
)
def test_thumbnail_url_normalization(img_list, expected):
    """缩略图地址统一补全成 https:// 开头，异常输入一律落到 None。"""
    resp = _base_response()
    resp["data"]["clusterHeaderFloorVO"]["clusterImgList"] = img_list
    assert parser.parse_cluster(resp)["image_url"] == expected


@pytest.mark.parametrize(
    "url", ["http://i0.hdslb.com/x.jpg", "https://i0.hdslb.com/x.jpg"]
)
def test_thumbnail_url_with_scheme_not_double_prefixed(url):
    """已经带了 scheme 的地址原样保留，不能拼成 https://https://…（http 尤其要注意）。"""
    resp = _base_response()
    resp["data"]["clusterHeaderFloorVO"]["clusterImgList"] = [url]
    assert parser.parse_cluster(resp)["image_url"] == url


# ---------------- 调用方保证不了的情况 ----------------


@pytest.mark.parametrize("resp", [None, [], 42, "not-a-dict", {"data": []}])
def test_non_dict_response_is_a_failure_not_a_crash(resp):
    """响应本身不是 dict（列表/数字/None）时按失败处理，绝不抛异常。"""
    result = parser.parse_cluster(resp)
    assert result["ok"] is False
    assert result["error"]


@pytest.mark.parametrize(
    "resp",
    [
        None,
        [],
        {"success": True},
        {"success": True, "data": {"clusterId": "1"}},
        _base_response(),
        _base_response()["data"],
    ],
)
def test_result_structure_is_always_the_same(resp):
    """不管喂进去什么，出口都是固定那几个键 + 固定类型，界面层不用再判空。"""
    result = parser.parse_cluster(resp)
    assert set(result) == {
        "ok", "error", "name", "price", "reference_price", "avg_price",
        "deals", "chart_points", "recent_deals_full", "image_url",
        "sold_out", "stock_count", "item_id", "self_hint",
    }
    assert isinstance(result["ok"], bool)
    assert isinstance(result["sold_out"], bool)
    # 剩余件数要么没有，要么是个正整数
    assert result["stock_count"] is None or (
        isinstance(result["stock_count"], int)
        and not isinstance(result["stock_count"], bool)
        and result["stock_count"] > 0
    )
    for key in ("error", "name", "price", "reference_price", "avg_price", "image_url"):
        assert result[key] is None or isinstance(result[key], str)
    assert isinstance(result["deals"], list)
    for deal in result["deals"]:
        assert set(deal) == {"price", "time", "age_seconds"}
        assert isinstance(deal["price"], str) and deal["price"]
        assert isinstance(deal["time"], str)
        # 时间认不出来时给 None（界面据此不上色），认出来的必须是整数秒
        assert deal["age_seconds"] is None or (
            isinstance(deal["age_seconds"], int)
            and not isinstance(deal["age_seconds"], bool)
        )


@pytest.mark.parametrize("error", [ValueError("boom"), ValueError(""), Exception()])
def test_parse_error_always_has_a_reason(error):
    """失败结果必须有 error 文案：异常本身没消息时给一句兜底，不留 None。"""
    result = parser.parse_error(error)
    assert result["ok"] is False
    assert isinstance(result["error"], str) and result["error"]


# ---------------- 成交记录里的脏数据 ----------------


def test_deals_without_price_are_dropped():
    """没有 dealPrice 的成交记录直接丢掉，不能渲染成「None · 8天前」。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["recentDeals"] = [
        {"dealPrice": 48, "dealTime": "3天前"},
        {"dealTime": "8天前"},  # 缺价格
        {"dealPrice": None, "dealTime": "9天前"},
        {"dealPrice": "", "dealTime": "10天前"},
    ]
    result = parser.parse_cluster(resp)
    assert result["deals"] == [{"price": "¥48", "time": "3天前", "age_seconds": 259200}]


@pytest.mark.parametrize(
    "deal_time, expected",
    [
        (None, ""),      # 缺失 → 空串（界面按「只有价格」展示，不再是 "· None"）
        ("", ""),
        ("   ", ""),
        ({"a": 1}, ""),  # 认不出来的类型 → 空串
        (123, "123"),    # 数字会被字符串化，至少不是 None
        (4.5, "4.5"),
        ("3天前", "3天前"),
    ],
)
def test_deal_time_is_normalized_to_string(deal_time, expected):
    """dealTime 统一成字符串：缺失/类型不对时是空串，绝不把 None 渲染到表格里。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["recentDeals"] = [
        {"dealPrice": 48, "dealTime": deal_time}
    ]
    # 只取 price/time 两项比对：本用例管的是时间文本本身，
    # 成交记录还有别的键（age_seconds，另有专门的用例），不该绊在这里
    deals = parser.parse_cluster(resp)["deals"]
    assert [(d["price"], d["time"]) for d in deals] == [("¥48", expected)]


def test_deals_filtered_before_truncating():
    """先滤掉脏记录再截断，前几条是垃圾时不会白白占掉 3 个展示位。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["recentDeals"] = [
        None,
        "garbage",
        {"dealPrice": 1, "dealTime": "1天前"},
        {"dealPrice": 2, "dealTime": "2天前"},
        {"dealPrice": 3, "dealTime": "3天前"},
        {"dealPrice": 4, "dealTime": "4天前"},
    ]
    result = parser.parse_cluster(resp)
    assert [d["price"] for d in result["deals"]] == ["¥1", "¥2", "¥3"]


@pytest.mark.parametrize("recent_deals", [{"a": 1}, "garbage", 42])
def test_recent_deals_not_a_list(recent_deals):
    """recentDeals 不是列表时当没有成交处理，不抛异常。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["recentDeals"] = recent_deals
    assert parser.parse_cluster(resp)["deals"] == []


def test_only_avg_price_still_counts_as_valid():
    """只有均价也算接口返回了数据，不该误判成「clusterId 已失效」。"""
    resp = {"success": True, "data": {"clusterRecentBuyFloorVO": {"avgPrice": 50}}}
    result = parser.parse_cluster(resp)
    assert result["ok"] is True
    assert result["avg_price"] == "¥50"


# ---------------- 相对时间 -> 秒数（成交新鲜度） ----------------
#
# 接口给的 dealTime 是「9小时前」这样的人话，界面拿它判断要不要高亮，
# 所以得先换算成秒。认不出来的格式必须是 None（= 不高亮），不能瞎猜。


@pytest.mark.parametrize(
    "text, expected",
    [
        ("刚刚", 0),
        ("刚才", 0),
        ("5秒前", 5),
        ("30分钟前", 1800),
        ("9小时前", 9 * 3600),
        ("1天前", 86400),
        ("33天前", 33 * 86400),
        ("1周前", 7 * 86400),
        ("2星期前", 14 * 86400),
        ("2个月前", 60 * 86400),
        ("3月前", 90 * 86400),   # 「月」和「个月」都要认
        ("1年前", 365 * 86400),
        (" 9小时前 ", 9 * 3600),  # 两端空白先剥掉
        ("1.5小时前", 5400),      # 半个钟头也得算得出来
    ],
)
def test_parse_relative_time(text, expected):
    """常见相对时间都能换算成秒数。"""
    assert parser.parse_relative_time(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "   ",
        42,              # 不是字符串
        {"a": 1},
        "很久以前",       # 没有数字
        "9个钟头前",      # 数字认得出，单位认不出
        "前",            # 只有后缀
        "3天",           # 缺「前」字
        "2026-08-01",    # 绝对日期：宁可不高亮，也不要猜
        "3天前（约）",    # 不是干净的相对时间
    ],
)
def test_parse_relative_time_unknown_format(text):
    """认不出来的格式一律 None——界面据此不上色，照旧显示原文。"""
    assert parser.parse_relative_time(text) is None


def test_deal_age_follows_the_displayed_time():
    """age_seconds 必须和格子里显示的时间文本对得上，否则颜色会骗人。"""
    resp = _base_response()
    resp["data"]["clusterRecentBuyFloorVO"]["recentDeals"] = [
        {"dealPrice": 48, "dealTime": "9小时前"},
        {"dealPrice": 50, "dealTime": "最近"},  # 认不出来的时间
    ]
    deals = parser.parse_cluster(resp)["deals"]
    assert [(d["time"], d["age_seconds"]) for d in deals] == [
        ("9小时前", 9 * 3600),
        ("最近", None),
    ]


# ---------------- 秒数 -> 相对时间说法（显示缓存里的成交用） ----------------
#
# parse_relative_time 的反方向：缓存里存的相对时间是抓取那一刻说的话，隔一天
# 再显示就成了谎话，得按"又过了多久"重算一遍（见 app._reaged_deals）。


@pytest.mark.parametrize(
    "seconds, expected",
    [
        (0, "刚刚"),
        (59, "刚刚"),          # 不满一分钟，凑不出「0分钟前」这种说法
        (60, "1分钟前"),
        (3599, "59分钟前"),
        (3600, "1小时前"),
        (36000, "10小时前"),
        (86399, "23小时前"),    # 差一秒满一天，就还不算「1天前」
        (86400, "1天前"),
        (3 * 86400, "3天前"),
        (7 * 86400, "7天前"),     # 市集不说「周」，满七天还是「7天前」
        (30 * 86400, "30天前"),   # 也不说「个月」
        (365 * 86400, "365天前"),
        (90.5, "1分钟前"),      # 小数按整单位往下取
    ],
)
def test_format_age(seconds, expected):
    """秒数换成相对说法。"""
    assert parser.format_age(seconds) == expected


@pytest.mark.parametrize("seconds", [None, "", "60", -1, float("inf"), True])
def test_format_age_unknown_input(seconds):
    """认不出的输入一律 None——宁可不说，也不要编一句时间出来。"""
    assert parser.format_age(seconds) is None


@pytest.mark.parametrize("seconds", [0, 60, 3600, 7200, 5 * 86400, 365 * 86400])
def test_format_age_reads_back_as_the_same_seconds(seconds):
    """写出来的说法得能被自己读回同一个秒数（界面上显示的和判定用的年龄对得上）。"""
    assert parser.parse_relative_time(parser.format_age(seconds)) == seconds


# ---------------- 价格文本 -> 数字（算涨跌用） ----------------
#
# 缓存和结果里存的都是「¥44」这样的展示文本，要算涨跌得先把数字抠出来。
# 抠不出来的必须是 None：界面据此不显示涨跌，不能把「面议」当成 0。


@pytest.mark.parametrize(
    "text, expected",
    [
        ("¥44", 44.0),
        ("￥44", 44.0),
        ("44", 44.0),
        ("¥44.5", 44.5),
        ("¥1,299.50", 1299.5),   # 千分位逗号要脱掉，否则只能读到 1
        ("¥1，299.50", 1299.5),  # 全角逗号同理
        ("  ¥44  ", 44.0),
        ("¥138元", 138.0),       # 数字后面跟文字不影响取值
        (44, 44.0),              # 数字原样接受
        (44.5, 44.5),
        ("已售罄 ¥138", 138.0),  # 展示文本里混着前缀也能抠出来
    ],
)
def test_price_number(text, expected):
    """常见的价格形态都能还原成数字。"""
    assert parser.price_number(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "   ",
        "面议",          # 没有数字
        "¥",             # 只有符号
        True,            # bool 是 int 的子类，不能被当成 1
        False,
        {"a": 1},
        [44],
        float("nan"),
        float("inf"),
    ],
)
def test_price_number_unknown(text):
    """认不出来的价格一律 None——界面据此不显示涨跌。"""
    assert parser.price_number(text) is None


# ---------------- 年龄区间（判两条成交是不是同一条要用） ----------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("5秒前", (5, 5)),                # 「秒」是最细的一格，区间就一个点
        ("30分钟前", (1800, 1859)),
        ("9小时前", (32400, 35999)),
        ("1天前", (86400, 172799)),
        ("1周前", (604800, 1209599)),
        ("刚刚", (0, 60)),                # 没给数字，按一分钟算
        (" 9小时前 ", (32400, 35999)),    # 两端空白先剥掉
        ("1.5小时前", (5400, 8999)),
    ],
)
def test_age_bounds(text, expected):
    """区间是闭的：界面显示「9小时前」当且仅当真实年龄落在这个范围里。"""
    assert parser.age_bounds(text) == expected


def test_age_bounds_lower_edge_matches_parse_relative_time():
    """下界和 parse_relative_time 是同一个数——两处口径不能走岔。"""
    for text in ("5秒前", "30分钟前", "9小时前", "3天前", "刚刚"):
        assert parser.age_bounds(text)[0] == parser.parse_relative_time(text)


@pytest.mark.parametrize(
    "text",
    [None, "", "   ", 42, {"a": 1}, "很久以前", "9个钟头前", "3天", "2026-08-01"],
)
def test_age_bounds_unknown_format(text):
    """认不出年龄一律 None：调用方据此退回原文比对，而不是瞎猜一个数。"""
    assert parser.age_bounds(text) is None


def test_age_bounds_covers_a_whole_bucket():
    """上界必须盖满整格，差一秒就会把同一条成交判成新的。"""
    lower, upper = parser.age_bounds("9小时前")
    assert upper - lower == 3600 - 1  # 小时这一格整整 3600 秒，闭区间少 1


# ---------------- item_id 与店铺 ----------------

# 这几条口径全部来自实测（见 dev_notes/261101_市集店铺信息调查.md）：
#   merchantId == 0 -> 会员购自营；!= 0 -> shopInfoVO.shopName；
#   shopVO.shopName 是「会员购 」这个壳，selfSold 恒 true，两个都不能用


def _item_response(merchant_id=0, shop_name=None, code=0):
    data = {
        "shopVO": {"shopId": 2233, "shopName": "会员购 ", "purchaseSaleMode": 4},
        "merchantId": merchant_id,
        "selfSold": True,  # 实测恒为 true，不能用来判自营
        "brandName": "Vsinger",
    }
    if shop_name is not None:
        data["shopInfoVO"] = {"shopName": shop_name, "shopFace": "//x.test/s.png"}
    return {"success": code == 0, "data": data if code == 0 else None,
            "code": code, "message": "商品不存在或被删除" if code else "0"}


def test_cluster_response_carries_the_item_id():
    """店铺只能靠 reportParams.item_id 再查一次，解析时得把它带出来。"""
    resp = _base_response()
    resp["data"]["reportParams"] = {"item_id": "13662015", "sku_id": "1020064708"}
    assert parser.parse_cluster(resp)["item_id"] == "13662015"

    # 数字和字符串都要认（同一个字段接口两种写法都出现过），空/非法当没有
    for value, expected in ((13662015, "13662015"), (" 13662015 ", "13662015"), ("", None)):
        resp = _base_response()
        resp["data"]["reportParams"] = {"item_id": value}
        assert parser.parse_cluster(resp)["item_id"] == expected


def test_parse_item_shop_self_sold():
    """merchantId == 0 就是会员购自营：没有店名，也不该把「会员购 」当成店名。"""
    result = parser.parse_item_shop(_item_response(merchant_id=0))
    assert result["ok"] is True
    assert result["self_sold"] is True
    assert result["shop"] is None
    assert result["gone"] is False


def test_parse_item_shop_merchant_name():
    """商家商品：店名只认 shopInfoVO.shopName（shopVO 那个恒为「会员购 」）。"""
    result = parser.parse_item_shop(_item_response(merchant_id=4141564, shop_name="Vsinger官方旗舰店"))
    assert result["ok"] is True
    assert result["self_sold"] is False
    assert result["shop"] == "Vsinger官方旗舰店"

    # "0" 也是自营（字符串和数字两种写法都见过）
    assert parser.parse_item_shop(_item_response(merchant_id="0"))["self_sold"] is True


def test_parse_item_shop_gone_is_an_answer():
    """商品被删除是确定答案（不再是"没问到"），调用方据此记一笔就不再问。"""
    result = parser.parse_item_shop(_item_response(code=81100001))
    assert result["ok"] is True
    assert result["gone"] is True
    assert result["shop"] is None and result["self_sold"] is None
    assert result["error"] == "商品不存在或被删除"


def test_parse_item_shop_other_errors_are_retryable():
    """认不出来的错误码不算问出结果：下轮还得再试。"""
    result = parser.parse_item_shop(_item_response(code=81103006))
    assert result["ok"] is False
    assert result["error"] and "81103006" in result["error"]


@pytest.mark.parametrize("resp", [None, [], 42, {"code": 0}, {"code": 0, "data": []}])
def test_parse_item_shop_bad_response(resp):
    """响应坏掉时返回失败而不是抛异常，界面层照常跑。"""
    result = parser.parse_item_shop(resp)
    assert result["ok"] is False
    assert result["error"]
    assert set(result) == {"ok", "error", "shop", "self_sold", "gone"}


def test_parse_item_shop_strips_and_drops_blank_names():
    """店名两端的空白要剥掉（接口给过「会员购 」这种带尾随空格的），空白只算没有。"""
    assert parser.parse_item_shop(_item_response(123, " Vsinger官方旗舰店 "))["shop"] == "Vsinger官方旗舰店"
    blank = parser.parse_item_shop(_item_response(123, "   "))
    assert blank["ok"] is True and blank["shop"] is None


def test_parse_item_shop_without_merchant_id_falls_back_to_the_name():
    """merchantId 缺失时只能看店名：有店名按商家算，什么都没有就当"没看出来"。"""
    with_shop = _item_response(merchant_id=None, shop_name="幻梦模玩")
    result = parser.parse_item_shop(with_shop)
    assert result["self_sold"] is False and result["shop"] == "幻梦模玩"

    empty = parser.parse_item_shop(_item_response(merchant_id=None))
    assert empty["ok"] is True
    assert empty["shop"] is None and empty["self_sold"] is None


# ---------------- 服务标签「自营 / 官仓直发」 ----------------

SELF_SERVICES = [
    {"type": "self", "name": "自营", "style": 1},
    {"type": "authentic", "name": "正品保障", "style": 1},
    {"type": "direct", "name": "官仓直发", "style": 1},
    {"type": "fresh", "name": "全新一手", "style": 1},
]


def _with_services(services):
    resp = _base_response()
    if services is not None:
        resp["data"]["clusterServiceFloorVO"] = {"services": services}
    return resp


def test_cluster_self_hint_comes_from_the_service_tags():
    """主商品查不到时，cluster 自己的服务标签是唯一还能说明"谁卖的"的东西。"""
    assert parser.parse_cluster(_with_services(SELF_SERVICES))["self_hint"] is True

    # 只有单项标签也要认；不认识的标签、空列表、整个 floor 不返回都当没有
    assert parser.parse_cluster(
        _with_services([{"type": "self", "name": "自营", "style": 1}])
    )["self_hint"] is True
    assert parser.parse_cluster(
        _with_services([{"type": "authentic", "name": "正品保障", "style": 1}])
    )["self_hint"] is False
    assert parser.parse_cluster(_with_services([]))["self_hint"] is False
    assert parser.parse_cluster(_with_services(None))["self_hint"] is False


def test_self_hint_does_not_look_at_the_name_alone():
    """标签是按 type 认的，名字里出现「自营」两个字也算——但别的字样不算。"""
    assert parser.parse_cluster(
        _with_services([{"type": "x", "name": "会员购自营", "style": 1}])
    )["self_hint"] is True
    assert parser.parse_cluster(
        _with_services([{"type": "x", "name": "商家发货", "style": 1}])
    )["self_hint"] is False
    # 标签列表里混进脏数据（字符串、None）不该炸
    assert parser.parse_cluster(
        _with_services(["自营", None, 42, {"type": "self"}])
    )["self_hint"] is True
