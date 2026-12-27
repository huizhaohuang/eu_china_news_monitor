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
    # 词表修订(2026-12-27):子串误中的反例 + 改写后应命中的正例
    ("C罗加盟利雅得胜利", "consumer", False),
    ("美国伊利诺伊州发生枪击事件", "consumer", False),
    ("After months of bickering, coalition agrees budget", "consumer", False),
    ("招商银行零售贷款不良率上升", "consumer", False),
    ("A股三大指数开盘集体上涨", "real-estate", False),
    ("本周逾500亿元限售股解禁", "real-estate", False),
    ("又一只公募基金清盘", "real-estate", False),
    ("Xiaomi YU7 presale orders top 200,000", "real-estate", False),
    ("蜜雪冰城开放东南亚加盟商招募", "consumer", True),
    ("伊利股份三季度净利润增长", "consumer", True),
    ("Kering names new Gucci chief", "consumer", True),
    ("广州全面取消限售", "real-estate", True),
    ("恒大被香港法院颁令清盘", "real-estate", True),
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
    # 词表修订(2026-12-27)
    ("China's industrial profits rise 5% in November", "china-us", False),
    ("Australia bans Chinese cameras", "china-us", False),
    ("China uses AI to track fishing fleets", "china-us", False),
    ("Airbus China delivers 800th A320", "china-us", False),
    ("人民币对美元汇率中间价上调35个基点", "china-us", False),
    ("人民币对欧元汇率小幅走低", "china-eu", False),
    ("China's exports rose 17.1% in November", "china-eu", False),
    ("Net profit up 16.1% at CATL", "diplomacy", False),
    ("MERICS report maps China's subsidies", "diplomacy", False),
    ("US chip curbs hit Chinese AI firms", "china-us", True),
    ("US and China agree to extend truce", "china-us", True),
    ("China, US hold trade talks in Madrid", "china-us", True),
    ("USTR opens new Section 301 probe", "china-us", True),
    ("中国对美出口连续三个月下降", "china-us", True),
    ("美驻华大使庞德伟到任", "china-us", True),
    ("中国—中东欧国家合作峰会举行", "china-eu", True),
    ("中国对欧出口增长12%", "china-eu", True),
    ("Außenminister Wadephul kritisiert Chinapolitik", "china-eu", True),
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


# ---------------------------------------------------------------- 选条线页:一步、两级(P2-1 / P2-2)

GROUPS = {
    "宏观经济": ["macro", "central-bank", "fiscal"],
    "金融": ["finance-markets"],
    "产业": ["nev", "battery", "solar", "semiconductor", "ai", "platforms", "consumer", "real-estate",
             "shipping-logistics"],
    "政经与外交": ["diplomacy", "trade-tariff", "export-control"],
    "社会": ["education", "health"],
    "国际": ["china-eu", "china-us"],
}
PICKER_QP: dict[str, str] = {}        # 首页即选条线页(?setup=1 同页,另测)


def picker(net=None, **qp):
    from streamlit.testing.v1 import AppTest
    import digest_push
    at = AppTest.from_file(str(digest_push.APP), default_timeout=60)
    at.secrets["ADMIN_CODE"] = ""
    for k, v in {**PICKER_QP, **qp}.items():
        at.query_params[k] = v
    at.run()
    assert not at.exception, at.exception
    return at


def beat_pills(at):
    return [b for b in at.button_group if str(b.key).startswith("bp_dom_")]


def test_two_level_beat_table_matches_spec():
    import beat_packs
    groups = beat_packs._group_of(beat_packs.load_packs())
    assert {g: [p["id"] for p in ps] for g, ps in groups.items()} == GROUPS
    assert list(groups) == list(GROUPS)


def test_p2_2_picker_has_no_region_or_source_type_step(net):
    at = picker()
    assert [b.label for b in beat_pills(at)] == list(GROUPS)              # 一级 = 分组标题
    assert len(beat_pills(at)) == len(at.button_group) - 1                # 其余只有语言切换
    texts = ([b.label for b in at.button_group] + [h.value for h in at.subheader]
             + [m.value for m in at.markdown] + [c.value for c in at.caption]
             + [e.label for e in at.expander] + [t.label for t in at.toggle] + [t.label for t in at.text_input])
    for banned in ("① 区域", "区域(可多选)", "细分", "③ 口径", "领域专线", "中国国内", "官方网站"):
        assert not any(banned in t for t in texts), banned
    adv = at.expander[0]
    assert adv.label.startswith("⚙️ 高级选项")
    assert [t.label for t in adv.toggle] == ["背景快讯(主流媒体 + 通讯社)"]
    assert len(adv.text_input) == 2                                       # 关键词、关注实体
    assert net.total == 0                                                 # 选条线页不抓取


def test_p2_2_prefill_from_code(net):
    code = pc.encode({"domains": ["consumer", "china-us"], "keywords": ["茅台"]})
    at = picker(setup="1", profile=code)                                   # 个人页侧栏"调整我的监控"入口
    vals = {b.label: list(b.value) for b in beat_pills(at)}
    assert vals["产业"] == ["consumer"] and vals["国际"] == ["china-us"]
    assert at.text_input(key="bp_kw").value == "茅台"
    assert any("?profile=" + code in m.value for m in at.markdown)        # 返回我的监控


def test_p2_1_pick_two_beats_then_open_page(net):
    import re
    at = picker()
    assert any("至少选一条线" in w.value for w in at.warning)
    at.button_group(key="bp_dom_宏观经济").set_value(["central-bank"]).run()
    at.button_group(key="bp_dom_社会").set_value(["health"]).run()
    assert not at.exception
    link = next(m.value for m in at.markdown if "?profile=p4." in m.value)
    code = re.search(r"\?profile=(p4\.[\w-]+)", link).group(1)
    assert set(pc.decode(code)[0]["domains"]) == {"central-bank", "health"}
    page = run_page(p3=False, profile=code)
    labels = [re.sub(r" \d+$", "", t.label) for t in page.tabs]
    assert "我的条线" in page.title[0].value
    assert labels[1:3] == ["🏦 央行", "🏥 医疗"], labels                   # tab 按两级条线表顺序


# ---------------------------------------------------------------- 首页路由(任务 6)

@pytest.mark.parametrize("qp", [{}, {"lang": "zh"}, {"debug": "1"}, {"desk": "nope"}, {"setup": "1"}],
                         ids=["bare", "lang", "debug", "unknown_desk", "setup"])
def test_p2_1_landing_is_beat_picker(net, qp):
    at = picker(**qp)
    assert "选条线" in at.title[0].value
    assert [b.label for b in beat_pills(at)] == list(GROUPS)
    assert not at.tabs and net.total == 0                                 # 不再落到中欧默认台抓取
    assert any("?desk=cn-eu" in c.value for c in at.caption)              # 原默认台入口


def test_desk_route_opens_original_desk(net):
    at = run_page(p3=False)                                               # run_page 默认台走 ?desk=cn-eu
    assert at.title[0].value == "📰 News Monitor!"
    assert [m for m in at.sidebar.multiselect if m.label == "来源类型"]
    assert net.total > 1
