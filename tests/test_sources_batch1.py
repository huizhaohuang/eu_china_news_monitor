"""补源第一批(2026-12-28):6 个 RSSHub 源 + 11 处标签修正。只动注册表,不动匹配逻辑与词表。"""

import pytest

import beat_packs

# 四条线的专线源数(domain_supply = 定制页徽章 = resolve 的 specialist)
SUPPLY_BEFORE = {"consumer": 5, "real-estate": 5, "central-bank": 5, "diplomacy": 5}
SUPPLY_AFTER = {"consumer": 6, "real-estate": 7, "central-bank": 8, "diplomacy": 6}

NEW_SPECIALIST = {   # 新增源 → 作为专线进入的条线
    "rsshub:/gov/mfa/wjdt/fyrbt": "diplomacy",
    "rsshub:/gov/mfa/wjdt/wjbxw": "diplomacy",
    "rsshub:/gov/pbc/tradeAnnouncement": "central-bank",
    "rsshub:/cls/depth/1006": "real-estate",
}
NEW_GENERAL = ["rsshub:/cls/telegraph/red", "rsshub:/cls/depth/1000"]   # 泛源:进背景层
NOT_ADDED = ["rsshub:/gov/mohurd/policy"]                               # 实测 503、0 条


def reg() -> dict[str, dict]:
    return {s["value"]: s for s in beat_packs.load_registry()["sources"]}


def by_name(name: str) -> dict:
    hits = [s for s in beat_packs.load_registry()["sources"] if s["name"] == name]
    assert len(hits) == 1, name
    return hits[0]


def resolved(cfg: dict) -> dict[str, dict]:
    srcs, _, _ = beat_packs.resolve(cfg)
    return {s["value"]: s for s in srcs}


def test_supply_counts_after_batch1():
    supply = beat_packs.domain_supply()
    assert {b: supply.get(b, 0) for b in SUPPLY_AFTER} == SUPPLY_AFTER
    for b, n in SUPPLY_AFTER.items():
        _, _, stats = beat_packs.resolve({"domains": [b], "background": False})
        assert stats["specialist"] == n > SUPPLY_BEFORE[b]


@pytest.mark.parametrize("value, beat", NEW_SPECIALIST.items())
def test_new_source_selected_as_specialist(value, beat):
    r = reg()[value]
    assert r["enabled"] and r["origin"] == "rsshub" and r["outlet"] and r["filter"] == "none"
    got = resolved({"domains": [beat], "background": False})
    assert value in got and got[value]["outlet"] == r["outlet"]


@pytest.mark.parametrize("value", NEW_GENERAL)
def test_new_cls_general_feeds_are_background(value):
    """财联社加红电报/头条打了 general → 泛源,不算 finance-markets 专线;选国内条线且开背景时进来。"""
    r = reg()[value]
    assert r["outlet"] == "财联社" and beat_packs._is_general(r)
    assert value not in resolved({"domains": ["finance-markets"], "background": False})
    assert value in resolved({"domains": ["finance-markets"], "background": True})


def test_outlets_line_up_for_cross_pipe_dedup():
    """同一家媒体在各管道用同一个 outlet(跨管道去重和独立报道数都按它算)。"""
    r = reg()
    assert r["rsshub:/gov/pbc/tradeAnnouncement"]["outlet"] == r["rsshub:/gov/pbc/goutongjiaoliu"]["outlet"]
    assert {r[v]["outlet"] for v in ("rsshub:/cls/telegraph/red", "rsshub:/cls/depth/1000",
                                     "rsshub:/cls/depth/1006")} == {"财联社"}
    assert r["rsshub:/gov/mfa/wjdt/fyrbt"]["outlet"] == r["rsshub:/gov/mfa/wjdt/wjbxw"]["outlet"] == "外交部"
    assert by_name("财联社 (via GNews)")["enabled"]                    # 补旧稿管道保留


def test_failed_route_not_added():
    assert not set(NOT_ADDED) & set(reg())


@pytest.mark.parametrize("name", ["界面新闻 · 快报", "中新社 · 要闻"])
def test_domestic_wires_are_background_without_europe_gate(name):
    v = by_name(name)["value"]
    got = resolved({"domains": ["macro"], "background": True})
    assert v in got and got[v]["filter"] == "none"
    assert v not in resolved({"domains": ["macro"], "background": False})   # 背景层,不是专线


def test_label_fixes():
    assert by_name("中新社 · 国际")["filter"] == "none"
    nbs = by_name("国家统计局·最新发布(zh)")
    assert {"macro", "consumer", "real-estate"} <= set(nbs["domains"])
    fed, ecb = by_name("Federal Reserve · Press releases"), by_name("ECB · Press")
    assert fed["enabled"] and fed["region"] == "cross" and ecb["region"] == "cross"
    cb = resolved({"domains": ["central-bank"], "background": False})
    assert fed["value"] in cb and ecb["value"] in cb
    assert by_name("中新社英文 ECNS(前轮已验)")["domains"] == ["general"]
    assert by_name("中新社英文 ECNS(前轮已验)")["value"] not in resolved(
        {"domains": ["diplomacy"], "background": False})


@pytest.mark.parametrize("name", ["Global Times · Europe", "Xinhua EN · Europe", "CGTN · World"])
def test_europe_desks_moved_to_china_eu(name):
    s = by_name(name)
    assert s["region"] == "cn-eu"
    assert s["value"] in resolved({"domains": ["china-eu"], "background": True})
    assert s["value"] not in resolved({"domains": ["macro"], "background": True})
