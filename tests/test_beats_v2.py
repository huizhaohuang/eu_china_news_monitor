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
