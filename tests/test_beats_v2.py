"""P2 条线体系改版的离线验收:全部 mock,不联网。"""

import base64
import json
import zlib

import pytest

import profile_code as pc


def legacy_code(obj: dict) -> str:
    """手工构造旧版 p3 码(与旧编码器同一格式:紧凑 JSON → zlib → base64url)。"""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
    return "p3." + base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode().rstrip("=")


# ---------------------------------------------------------------- 消费、地产恢复;交通物流改名

def test_consumer_is_its_own_beat_again():
    cfg, notes = pc.decode(legacy_code({"v": 3, "r": ["c"], "d": ["co", "nv"]}))
    assert "consumer" in cfg["domains"] and "platforms" not in cfg["domains"]
    assert not any("并入" in n for n in notes)


def test_transport_logistics_renamed_id_kept():
    import beat_packs
    p = {x["id"]: x for x in beat_packs.load_packs()["packs"]}["shipping-logistics"]
    assert p["zh"] == "交通物流"


@pytest.mark.parametrize("beat", ["consumer", "real-estate"])
def test_restored_beat_has_pack_and_sources(make_ns, beat):
    ns = make_ns()
    sources, _ = ns["apply_packs_config"]({"domains": [beat], "background": False})
    assert sources
    assert [c["id"] for c in ns["CATEGORIES"]] == [beat]


@pytest.mark.parametrize("title, beat, hit", [
    ("10月社会消费品零售总额同比增长3%", "consumer", True),
    ("蜜雪冰城门店突破4万家", "consumer", True),
    ("China boosts consumption with new trade-in subsidies", "consumer", True),
    ("China's trade in October beats forecasts", "consumer", False),
    ("Germany's energy consumption falls to record low", "consumer", False),
    ("Beijing recalls ambassador after summit row", "consumer", False),
    ("住建部:推进城中村改造", "real-estate", True),
    ("万科获深铁新一笔借款", "real-estate", True),
    ("China home prices fall for 30th month", "real-estate", True),
    ("一季度重大项目新开工超千个", "real-estate", False),
])
def test_new_vocab_hits_and_misses(make_ns, title, beat, hit):
    ns = make_ns()
    ns["apply_packs_config"]({"domains": ["consumer", "real-estate"], "background": False})
    cats, _ = ns["categorize"](ns["_norm"](title), " ")
    assert (beat in cats) is hit, (title, cats)


# ---------------------------------------------------------------- 中欧、中美改为条线

def test_beat_ids_and_tokens_never_collide():
    toks = pc._DOMAIN_TOKENS
    assert len(set(toks.values())) == len(toks)                       # token 两两不同
    assert not set(toks.values()) & (set(toks) - {"ai"}), "token 不得等于别的条线 id(ai 的 token 即其 id)"
    assert {"china-eu", "china-us"} <= pc.DOMAINS
    assert toks["china-eu"] == "eu" and toks["china-us"] == "us"
    assert not {"china-eu", "china-us"} & pc.REGIONS


def _enabled():
    import beat_packs
    return [s for s in beat_packs.load_registry()["sources"] if s.get("enabled", True)]


@pytest.mark.parametrize("beat, regions", [("china-eu", {"cn-eu", "cn-de", "cn-fr"}), ("china-us", {"cn-us"})])
def test_intl_beat_takes_its_regions_sources(beat, regions):
    import beat_packs
    srcs, cats, stats = beat_packs.resolve({"domains": [beat]})
    got = {s["value"] for s in srcs}
    want = {s["value"] for s in _enabled() if s["region"] in regions}
    cross_bg = {s["value"] for s in _enabled() if s["region"] == "cross" and beat_packs._is_general(s)}
    assert want <= got and got - want <= cross_bg                      # 该区域全部源 + 跨区域背景
    assert [c["id"] for c in cats] == [beat]


def test_plain_beat_takes_domestic_and_cross_only():
    import beat_packs
    srcs, _, _ = beat_packs.resolve({"domains": ["semiconductor"]})
    regions = {s["region"] for s in _enabled() if s["value"] in {x["value"] for x in srcs}}
    assert regions and regions <= beat_packs.DOMESTIC_REGIONS


@pytest.mark.parametrize("beat", ["consumer", "real-estate", "china-eu", "china-us"])
def test_p2_3_beat_alone_has_sources_and_tab(beat):
    import beat_packs
    _, _, stats = beat_packs.resolve({"domains": [beat]})
    assert stats["specialist"] > 0
    assert beat_packs.domain_supply()[beat] == stats["specialist"]


@pytest.mark.parametrize("title, beat, hit", [
    ("欧盟对华电动车反补贴调查进入新阶段", "china-eu", True),
    ("Merz reist nach Peking: Kanzleramt bereitet Besuch vor", "china-eu", True),
    ("Von der Leyen warns Beijing over rare earths", "china-eu", True),
    ("中欧基金发布三季度报告", "china-eu", False),
    ("U.S. adds Chinese chipmakers to export blacklist", "china-us", True),
    ("中美经贸磋商在日内瓦举行", "china-us", True),
    ("Preise steigen bis zu zehn Prozent", "china-us", False),
    ("Taiwan Strait tensions rise after drills", "diplomacy", True),
    ("Xinjiang cotton ban widens", "diplomacy", True),
    ("Ukraine peace talks: China sends envoy", "diplomacy", True),
    ("Xiaomi unveils new phone", "diplomacy", False),
])
def test_intl_and_diplomacy_vocab(make_ns, title, beat, hit):
    ns = make_ns()
    ns["apply_packs_config"]({"domains": ["china-eu", "china-us", "diplomacy"], "background": False})
    cats, _ = ns["categorize"](ns["_norm"](title), " ")
    assert (beat in cats) is hit, (title, cats)


# ---------------------------------------------------------------- 页面(mock 网络)

from test_ui_slim import _isolated, net, run_page  # noqa: E402,F401  复用 P1 的离线页面夹具


@pytest.mark.parametrize("beat", ["consumer", "real-estate", "china-eu", "china-us"])
def test_p2_3_page_opens_with_beat_tab(net, beat):
    import beat_packs
    p = {x["id"]: x for x in beat_packs.load_packs()["packs"]}[beat]
    at = run_page(cfg={"domains": [beat]})
    labels = [t.label for t in at.tabs]
    assert any(l.startswith(f"{p['emoji']} {p['zh']} ") for l in labels), labels
    assert net.total > 0


# ---------------------------------------------------------------- P2-4 旧 p3 码迁移(方案 A「叠加」)

# 2026-12-25 按旧编码器格式生成后写死(第一个即 P1 的旧书签,与旧 encode 输出逐字相同)
LEGACY = {
    "only_cn_eu": "p3.eNqrVipTsjLWUSpSsopWSlWK1VFKAbFSMpV0lEpKQPxiED8dxEpKV7IyqAUARhQM7w",
    "only_domestic": "p3.eNqrVipTsjLWUSpSsopWSlaK1VFKAbOSlHSUchOVYmsBjsIIqA",
    "with_consumer": "p3.eNqrVipTsjLWUSpSsopWSlaK1VFKAbPylXSU8sqUYmsBj5AIyw",
    "sub_region_cn_de": "p3.eNqrVipTsjLWUSpSsopWSlGK1QESQFZSopKOUl4ZiF8M4mcCuSVKsbUAHqAMIw",
    "removed_beat": "p3.eNqrVipTsjLWUSpSsopWSlbSUSpVitVRSgHxUosLMvPzEtNTgaLFqSDh7HKQ-PMVDU_nzFeKrQUAAQMTRA",
}
EXPECTED = {  # (条线集合, 背景快讯, 关键词, 提示里必须出现的片段)
    "only_cn_eu": ({"diplomacy", "trade-tariff", "china-eu"}, False, [], ["区域「中欧」→ 条线「中欧」", "口径"]),
    "only_domestic": ({"macro", "central-bank"}, True, [], ["区域「中国国内」→ 已是默认范围"]),
    "with_consumer": ({"consumer", "nev"}, True, [], ["区域「中国国内」"]),
    "sub_region_cn_de": ({"nev", "battery", "china-eu"}, True, [], ["区域「中德」→ 条线「中欧」", "口径"]),
    "removed_beat": ({"semiconductor", "china-us"}, True, ["稀土"], ["区域「中美」→ 条线「中美」", "espionage"]),
}


@pytest.mark.parametrize("name", list(LEGACY))
def test_p2_4_legacy_code_decodes_per_rule_a(name):
    beats, bg, kw, must = EXPECTED[name]
    cfg, notes = pc.decode(LEGACY[name])
    assert cfg is not None
    assert set(cfg["domains"]) == beats and len(cfg["domains"]) == len(beats)
    assert cfg["background"] is bg and cfg["keywords"] == kw
    assert set(cfg) == {"domains", "background", "keywords", "entities"}       # 区域、口径都不再出现
    assert notes[0].startswith("此链接来自旧版条线体系,配置已按新条线自动转换")
    for frag in must:
        assert any(frag in n for n in notes), (frag, notes)
    if name == "with_consumer":
        assert not any("并入" in n for n in notes)


def test_p2_4_legacy_code_without_regions_gets_both_intl_beats():
    cfg, notes = pc.decode(legacy_code({"v": 3, "d": ["ma"]}))
    assert cfg["domains"] == ["macro", "china-eu", "china-us"]
    assert "未限定区域" in notes[0]


@pytest.mark.parametrize("name", list(LEGACY))
def test_p2_4_legacy_code_page_opens(net, make_ns, name):
    import re
    at = run_page(p3=False, profile=LEGACY[name])
    assert "我的条线" in at.title[0].value
    cfg, _ = pc.decode(LEGACY[name])
    ns = make_ns()
    ns["apply_packs_config"](cfg)
    want = [f"{c['emoji']} {c['zh']}" for c in ns["CATEGORIES"]]
    got = [re.sub(r" \d+$", "", t.label) for t in at.tabs]
    assert got[0].startswith("⚡") and got[1:-1] == want and got[-1].startswith("📋"), got
    infos = [i.value for i in at.sidebar.info]
    assert any(v.startswith("此链接来自旧版条线体系") for v in infos), infos
    link = next(v for v in infos if "?profile=p4." in v)                       # 附新链接,方便更新书签
    new_code = re.search(r"\?profile=(p4\.[\w-]+)", link).group(1)
    new_cfg = pc.decode(new_code)[0]
    assert set(new_cfg.pop("domains")) == set(cfg["domains"])
    assert new_cfg == {k: v for k, v in cfg.items() if k != "domains"}
