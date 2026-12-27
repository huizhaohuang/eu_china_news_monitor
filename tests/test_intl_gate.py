"""中美/中欧收窄:强弱命中闸门(intl_gate + apply_intl_gate)。全部离线。

强命中直接进 tab:本线专线源 / 双边词 / 对方词 + 中国一方的词。
弱命中(泛源、只有对方的人物机构词、无中国一方的词):聚类独立报道数 ≥ weak_min_outlets 才进,
且不参与 ⚡重点。只命中地名、议题词:不进。一切判定都在抹掉 text_mask 之后的文本上做。
"""

import email.utils
import itertools
import json
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import pytest
from fake_feeds import Resp

import beat_packs
import profile_code
from test_ui_slim import _isolated, net, run_page  # noqa: F401  复用离线夹具(空缓存、堵联网口)

INTL = {"china-eu", "china-us"}
CFG = {"domains": ["china-us", "china-eu"], "background": True}
_seq = itertools.count()


def feed(entries: list[tuple[str, str]]) -> bytes:
    """entries: (标题, 摘要)。每条一小时前发布,链接唯一。"""
    now = email.utils.format_datetime(datetime.now(timezone.utc) - timedelta(hours=1))
    items = "".join(
        f"<item><title>{escape(t)}</title><link>https://pub.example/{next(_seq)}</link>"
        f"<description>{escape(d)}</description><pubDate>{now}</pubDate></item>"
        for t, d in entries)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>f</title>{items}</channel></rss>'.encode()


def bg_src(outlet: str) -> dict:
    """泛源(背景层):不带 intl 标记。"""
    return {"name": f"{outlet} · World", "type": "rss", "value": f"https://bg.example/{outlet}/{next(_seq)}",
            "lane": "wires", "lang": "en", "filter": "none", "enabled": True, "stype": "mainstream"}


def us_specialist() -> dict:
    """注册表里一个 cn-us 区域的非泛源(resolve 结果原样,带 intl=china-us、filter=none)。"""
    srcs, _, _ = beat_packs.resolve({"domains": ["china-us"], "background": False})
    return next(s for s in srcs if s.get("intl") == "china-us" and s["type"] == "rss"
                and s["filter"] == "none" and s["value"].startswith("http"))


def run(make_ns, net, plan: list[tuple[dict, list[tuple[str, str]]]]):
    """plan: [(源, [(标题, 摘要), ...])]。返回 (ns, 闸门后的聚类)。"""
    ns = make_ns()
    ns["apply_packs_config"](CFG)
    feeds = {s["value"]: feed(entries) for s, entries in plan}
    net.handler = lambda url, headers: Resp(feeds.get(url, feed([])))
    clusters, _, _ = ns["fetch_all"](json.dumps([s for s, _ in plan]), 24, f"t{next(_seq)}")
    return ns, ns["apply_intl_gate"](clusters)


def cluster_of(clusters, title):
    hits = [c for c in clusters if any(i["title"] == title for i in c["items"])]
    assert len(hits) == 1, (title, [c["rep"]["title"] for c in clusters])
    return hits[0]


def precondition(ns, title, summary, beat):
    """闸门之前,这条稿确实被本线词表命中 —— 否则"不进"就测不到闸门。"""
    cats, _ = ns["categorize"](ns["_norm"](title), ns["_norm"](summary) if summary else " ")
    assert beat in cats, (title, cats)


# ---------------------------------------------------------------- 1 家报道

NOT_IN = [
    ("美国加州山火蔓延 数万人撤离", "", "china-us"),
    ("巴黎时装周开幕", "", "china-eu"),
    ("欧洲杯预选赛 德国队大胜", "", "china-eu"),
    ("柏林电影节公布入围名单", "", "china-eu"),
    ("华盛顿邮报宣布裁员", "", "china-us"),
    ("特朗普宣布对所有进口汽车加征25%关税", "", "china-us"),        # 弱命中,1 家
    ("Macron unveils pension reform plan", "", "china-eu"),          # 弱命中,1 家
    ("中国同拉美国家贸易额再创新高", "", "china-us"),
    ("中美洲国家洪都拉斯总统访华", "", "china-us"),
    ("北京时间27日凌晨 美国加州山火蔓延", "", "china-us"),
    ("美国宣布退出发展中国家气候基金", "", "china-us"),
    ("巴黎时装周开幕", "来源：中国新闻网", "china-eu"),
    ("特朗普在华盛顿会见日本首相", "", "china-us"),                  # 在华盛顿 ≠ 在华
]

DIRECT_IN = [
    ("美国商务部将多家中国企业列入实体清单", "china-us"),
    ("Trump says he will visit Beijing in April", "china-us"),
    ("White House weighs new curbs on Huawei", "china-us"),
    ("德国总理默茨下月访华", "china-eu"),
    ("欧盟对华电动车最低限价谈判", "china-eu"),
    ("BYD opens Hungary plant as EU tariffs bite", "china-eu"),
    ("鲁比奥抵达北京", "china-us"),                                  # 中文"北京"仍算中国一方
    ("欧盟拟限制中国企业参与公共采购", "china-eu"),
]


@pytest.mark.parametrize("title, summary, beat", NOT_IN)
def test_single_outlet_not_in(make_ns, net, title, summary, beat):
    ns, clusters = run(make_ns, net, [(bg_src("A"), [(title, summary)])])
    precondition(ns, title, summary, beat)
    assert beat not in cluster_of(clusters, title)["cats"]


@pytest.mark.parametrize("title, beat", DIRECT_IN)
def test_single_outlet_direct_in(make_ns, net, title, beat):
    _, clusters = run(make_ns, net, [(bg_src("A"), [(title, "")])])
    cl = cluster_of(clusters, title)
    assert beat in cl["cats"] and not cl.get("weak_cats")


# ---------------------------------------------------------------- 3 家独立报道

THREE = {
    "trump_tariff": (["特朗普宣布对所有进口汽车加征25%关税", "快讯 特朗普宣布对所有进口汽车加征25%关税",
                      "特朗普宣布对所有进口汽车加征25%关税 下月生效"], "china-us", True),
    "macron_pension": (["Macron unveils pension reform plan", "Macron unveils pension reform plan amid protests",
                        "Macron unveils pension reform plan to parliament"], "china-eu", True),
    "wildfire": (["美国加州山火蔓延 数万人撤离", "快讯 美国加州山火蔓延 数万人撤离",
                  "美国加州山火蔓延 数万人撤离 州长发布紧急状态"], "china-us", False),
    "eu_climate": (["EU agrees 2040 climate target", "EU agrees 2040 climate target after talks",
                    "EU agrees 2040 climate target in late-night deal"], "china-eu", False),
}


@pytest.mark.parametrize("case", THREE)
def test_three_independent_outlets(make_ns, net, case):
    titles, beat, expect_in = THREE[case]
    ns, clusters = run(make_ns, net, [(bg_src(o), [(t, "")]) for o, t in zip("ABC", titles)])
    precondition(ns, titles[0], "", beat)
    cl = cluster_of(clusters, titles[0])
    assert cl["diversity"] == 3, [i["title"] for i in cl["items"]]   # 三条确实聚成一类
    assert (beat in cl["cats"]) is expect_in
    if expect_in:
        assert cl["weak_cats"] == {beat}                              # 弱命中放行,带标记


def test_threshold_lives_in_packs_json(make_ns, net):
    """阈值 weak_min_outlets 从 packs.json 读:调到 4,3 家报道就不再放行。"""
    titles = THREE["trump_tariff"][0]
    ns = make_ns()
    ns["apply_packs_config"](CFG)
    ns["CAT_BY_ID"]["china-us"]["gate"]["min_outlets"] = 4
    feeds = {}
    plan = [(bg_src(o), [(t, "")]) for o, t in zip("ABC", titles)]
    for s, e in plan:
        feeds[s["value"]] = feed(e)
    net.handler = lambda url, headers: Resp(feeds.get(url, feed([])))
    clusters, _, _ = ns["fetch_all"](json.dumps([s for s, _ in plan]), 24, "thr4")
    cl = cluster_of(ns["apply_intl_gate"](clusters), titles[0])
    assert cl["diversity"] == 3 and "china-us" not in cl["cats"]


# ---------------------------------------------------------------- 专线源不受限

def test_specialist_source_is_exempt(make_ns, net):
    title = "Washington weighs new chip export rules"       # 只有地名,无中国一方的词
    sp = us_specialist()
    ns, clusters = run(make_ns, net, [(bg_src("A"), [(title, "")])])
    precondition(ns, title, "", "china-us")
    assert "china-us" not in cluster_of(clusters, title)["cats"]
    _, clusters = run(make_ns, net, [(sp, [(title, "")])])
    assert "china-us" in cluster_of(clusters, title)["cats"]


def test_specialist_mark_only_for_its_own_beat():
    """intl 标记 = 该源所属的国际条线;普通条线的源与泛源都不带。"""
    srcs, _, _ = beat_packs.resolve({"domains": ["china-eu", "china-us", "macro"], "background": True})
    reg = {s["value"]: s for s in beat_packs.load_registry()["sources"]}
    for s in srcs:
        r = reg[s["value"]]
        if s.get("intl"):
            assert r["region"] in beat_packs.INTL_BEATS[s["intl"]] and not beat_packs._is_general(r)
        else:
            assert r["region"] not in {"cn-eu", "cn-de", "cn-fr", "cn-us"} or beat_packs._is_general(r)
    assert {s["intl"] for s in srcs if s.get("intl")} == INTL


def test_intl_mark_not_in_raw_cache_key(make_ns, net):
    """_fetch_raw 只按 URL 缓存:同一 URL 带不带 intl 标记,原始响应都只请求一次。"""
    sp = us_specialist()
    plain = {k: v for k, v in sp.items() if k != "intl"}
    ns = make_ns()
    ns["apply_packs_config"](CFG)
    ns["fetch_all"](json.dumps([sp]), 24, "k1")
    ns["fetch_all"](json.dumps([plain]), 24, "k2")
    assert net.calls[sp["value"]] == 1


# ---------------------------------------------------------------- 其他条线、默认台不受影响

def test_other_beats_untouched(make_ns, net):
    """贸易关税等普通条线没有 gate:地名-only 的稿照样按词表入类。"""
    ns = make_ns()
    ns["apply_packs_config"]({"domains": ["trade-tariff", "china-us"], "background": True})
    title = "特朗普宣布对所有进口汽车加征25%关税"
    feeds = {}
    s = bg_src("A")
    feeds[s["value"]] = feed([(title, "")])
    net.handler = lambda url, headers: Resp(feeds.get(url, feed([])))
    clusters, _, _ = ns["fetch_all"](json.dumps([s]), 24, "other")
    cl = cluster_of(ns["apply_intl_gate"](clusters), title)
    assert "trade-tariff" in cl["cats"] and "china-us" not in cl["cats"]


def test_default_desk_has_no_gate(make_ns):
    ns = make_ns()
    assert not any(c.get("gate") for c in ns["CATEGORIES"])
    cl = [{"items": [], "cats": ["germany-china"], "diversity": 1}]
    assert ns["apply_intl_gate"](cl) is cl


# ---------------------------------------------------------------- packs.json 结构

def test_gate_partitions_vocab():
    packs = beat_packs.load_packs()
    for p in packs["packs"]:
        if p["id"] not in INTL:
            assert "gate" not in p, p["id"]
            continue
        g = p["gate"]
        cls = [g["bilateral"], g["actors"], g["places"]]
        flat = [w for c in cls for w in c]
        assert len(flat) == len(set(flat)), p["id"]                   # 三类互不重叠
        assert set(flat) == set(p["kw"]) | set(p["entities"]), p["id"]  # 恰好覆盖词表
        assert isinstance(g["weak_min_outlets"], int) and g["weak_min_outlets"] >= 1
    common = packs["intl_gate"]
    assert {"对华", "涉华", "访华", "在华", "驻华", "中企", "中资", "中国", "中方"} <= set(common["china_side_extra"])
    for w in ("17 1", "16 1", "对美", "对欧"):
        assert all(w != x.strip() for p in packs["packs"] if p["id"] in INTL for x in p["gate"]["bilateral"])


# ---------------------------------------------------------------- 页面:⚡重点与卡片标签

def test_page_weak_cluster_in_tab_not_in_hot(net):
    """3 家报道的弱命中聚类进中美 tab、带"对方国内"标签,但不进 ⚡;2 家报道的强命中聚类进 ⚡。"""
    cfg = {"domains": ["china-us"], "background": True}
    srcs, _, _ = beat_packs.resolve(cfg)
    bg = [s for s in srcs if "intl" not in s and s["type"] == "rss" and s["filter"] == "none"
          and s["value"].startswith("http")][:3]
    assert len(bg) == 3
    weak = THREE["trump_tariff"][0]
    strong = ["White House weighs new curbs on Huawei", "White House weighs fresh curbs on Huawei chips"]
    feeds = {s["value"]: feed([(weak[k], "")] + ([(strong[k], "")] if k < 2 else []))
             for k, s in enumerate(bg)}
    net.handler = lambda url, headers: Resp(feeds.get(url, feed([])))
    at = run_page(cfg=cfg)
    tabs = {t.label.rsplit(" ", 1)[0]: t for t in at.tabs}

    def titles(tab):
        return [m.value.split("**[", 1)[1].split("](", 1)[0] for m in tab.markdown if "**[" in m.value]

    hot = titles(tabs["⚡ 重点"])
    us = titles(tabs["🇺🇸 中美"])
    assert any(t in us for t in weak) and not any(t in hot for t in weak)
    assert any(t in hot for t in strong) and any(t in us for t in strong)
    caps = [c.value for c in tabs["🇺🇸 中美"].caption]
    assert any("对方国内 · 3 家报道" in c for c in caps)


def test_weak_tag_has_both_languages():
    import i18n
    zh, en = i18n._TR["intl_weak_tag"]
    assert "{n}" in zh and "{n}" in en and zh != en
