"""P1 界面瘦身(PRODUCT_SPEC §12)的离线验收:全部 mock,不联网。

P1-1 普通模式看不到维护功能;P1-2 ?debug=1(或 ADMIN_CODE 口令)才出现;
P1-3 个人页源列表只读、无国别筛选;P1-4 时间按读者时区;P1-5 旧链接照常打开。
"""

import re
from pathlib import Path

import pytest
import requests
import streamlit as st
from fake_feeds import FakeNet

import digest_push
import event_merge
import fetch_state
import gnews_decoder
import profile_code
import stale_guard

REPO = Path(__file__).resolve().parent.parent
P3_CFG = {"regions": ["cn-eu"], "domains": ["trade-tariff"], "source_types": ["gov"], "background": False}
# 覆盖 5 种口径、含德/法媒 lane 的宽配置:只读分组与"无国别标签"的断言才有意义
P3_WIDE = {"regions": ["cn-eu", "cn"], "domains": ["trade-tariff", "semiconductor"],
           "source_types": ["gov", "industry", "thinktank"], "background": True}
ADD_SOURCE = "➕ 添加监控源"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """同 test_fetch_cache:空缓存起步,解码/核验/LLM 三个联网口堵死。
    另外:默认台会写本机访问基线,测完原样还原;本机若有 ADMIN_CODE 环境变量也屏蔽掉。"""
    st.cache_data.clear()
    fetch_state.reset()
    monkeypatch.delenv("ADMIN_CODE", raising=False)
    monkeypatch.setattr(gnews_decoder, "resolve_batch", lambda urls, **k: {})
    monkeypatch.setattr(stale_guard, "filter_stale", lambda items, cutoff: (items, 0))
    monkeypatch.setattr(event_merge, "_call_llm", lambda pairs: [False] * len(pairs))
    keep = {p: (p.read_bytes() if p.exists() else None)
            for p in (REPO / "monitor_state.json", REPO / "sources.json")}
    yield
    for p, b in keep.items():
        if b is None:
            p.unlink(missing_ok=True)
        else:
            p.write_bytes(b)
    st.cache_data.clear()
    fetch_state.reset()


@pytest.fixture
def net(monkeypatch):
    n = FakeNet()
    monkeypatch.setattr(requests, "get", n.get)
    return n


def run_page(*, p3: bool = True, cfg: dict = P3_CFG, debug: str | None = None, admin: str = "", **qp):
    """打开页面。admin 显式传进 at.secrets:测试不读本机 secrets.toml 里的 ADMIN_CODE。"""
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(digest_push.APP), default_timeout=60)
    at.secrets["ADMIN_CODE"] = admin
    if p3:
        at.query_params["profile"] = profile_code.encode(cfg)
    elif "profile" not in qp:
        at.query_params["desk"] = "cn-eu"                    # P2 起默认台在 ?desk=cn-eu
    if debug is not None:
        at.query_params["debug"] = debug
    for k, v in qp.items():
        at.query_params[k] = v
    at.run()
    assert not at.exception, at.exception
    return at


def maint_controls(at) -> dict[str, bool]:
    """维护界面的五类控件各自是否出现(🕰 只在拦截过陈年新闻时才显示,不纳入)。"""
    sb = at.sidebar
    caps = [c.value for c in sb.caption]
    return {
        "toggle": any(str(c.key).startswith("en_") for c in sb.checkbox),
        "delete": any(str(b.key).startswith("del_") for b in sb.button),
        "add": any(e.label == ADD_SOURCE for e in sb.expander),
        "status": any(e.label.startswith("📡") for e in sb.expander),
        "stats": any(c.startswith("📶") for c in caps) and any(c.startswith("🔗") for c in caps),
    }


# ---------------------------------------------------------------- debug_allowed 真值表

@pytest.mark.parametrize("param, admin, expected", [
    (None, None, False),
    (None, "s3cret", False),
    ("", "s3cret", False),
    ("", None, False),
    ("1", None, True),
    ("1", "", True),
    ("1", "s3cret", False),
    ("s3cret", "s3cret", True),
    ("s3cre", "s3cret", False),
    ("x", None, False),
])
def test_debug_allowed_truth_table(head_ns, param, admin, expected):
    assert head_ns["debug_allowed"](param, admin) is expected


# ---------------------------------------------------------------- P1-1 / P1-2

@pytest.mark.parametrize("p3", [True, False], ids=["p3", "default_desk"])
def test_p1_1_normal_mode_hides_maintenance(net, p3):
    at = run_page(p3=p3)
    assert net.total > 1                                    # 页面真的抓了(mock)源,不是空跑
    assert not any(maint_controls(at).values()), maint_controls(at)
    assert not any("🕰" in c.value for c in at.sidebar.caption)


@pytest.mark.parametrize("p3", [True, False], ids=["p3", "default_desk"])
def test_p1_2_debug_param_shows_maintenance(net, p3):
    at = run_page(p3=p3, debug="1")
    assert all(maint_controls(at).values()), maint_controls(at)
    assert at.sidebar.caption[0].value.startswith("🛠")


def test_p1_2_admin_code_replaces_debug_1(net):
    assert not any(maint_controls(run_page(debug="1", admin="s3cret")).values())
    assert all(maint_controls(run_page(debug="s3cret", admin="s3cret")).values())


# ---------------------------------------------------------------- P1-3 只读源列表

def readonly_list(at):
    exps = [e for e in at.sidebar.expander if e.label.startswith("本页在用的")]
    assert len(exps) == 1, [e.label for e in at.sidebar.expander]
    exp = exps[0]
    groups = {m.value.split("**")[1] for m in exp.markdown if m.value.startswith("**")}
    return exp, groups


def test_p1_3_p3_readonly_list_groups_by_stype(net, head_ns):
    at = run_page(cfg=P3_WIDE)
    exp, groups = readonly_list(at)
    assert exp.proto.expanded is False                      # 默认折叠
    stypes = {s["stype"] for s in at.session_state["sources"] if s.get("enabled", True)}
    assert len(stypes) >= 4
    assert groups == {head_ns["STYPE_LABELS"][t] for t in stypes}
    country = {head_ns["LANE_LABELS"][k] for k in ("de-media", "fr-media", "eu-brussels", "cn-media")}
    assert not groups & country                             # 不按国别分组("🎓 智库"两套共用,不算)
    assert any("📮" in c.value for c in exp.caption)
    n_on = sum(1 for s in at.session_state["sources"] if s.get("enabled", True))
    assert exp.label == f"本页在用的 {n_on} 个源"


def test_p1_3_default_desk_readonly_list_groups_by_lane(net, head_ns):
    at = run_page(p3=False)
    _, groups = readonly_list(at)
    lanes = {s.get("lane", "custom") for s in at.session_state["sources"] if s.get("enabled", True)}
    assert groups == {head_ns["LANE_LABELS"][l] for l in lanes}


def test_p1_3_debug_shows_manager_not_readonly_list(net):
    at = run_page(debug="1")
    assert not any(e.label.startswith("本页在用的") for e in at.sidebar.expander)


# ---------------------------------------------------------------- P1-3 个人页无国别筛选

def test_p1_3_p3_has_no_lane_multiselect(net, head_ns):
    at = run_page(cfg=P3_WIDE)
    assert not [m for m in at.sidebar.multiselect if m.label == "来源类型"]
    lane_labels = set(head_ns["LANE_LABELS"].values())
    sidebar_text = [e.label for e in at.sidebar.expander] + [m.label for m in at.sidebar.multiselect] \
        + [c.value for kind in ("caption", "markdown") for c in getattr(at.sidebar, kind)]
    # "🎓 智库"两套标签共用(只读列表里的口径组名),不算国别
    leaked = {lab for lab in lane_labels - set(head_ns["STYPE_LABELS"].values())
              for txt in sidebar_text if lab in txt}
    assert not leaked, leaked


def test_p1_3_default_desk_keeps_lane_multiselect(net):
    at = run_page(p3=False)
    assert [m for m in at.sidebar.multiselect if m.label == "来源类型"]


# ---------------------------------------------------------------- P1-5 旧书签照常打开

# 2026-12-24 用 profile_code.encode 生成后写死:模拟改版前存下的书签,不随编码器变化
OLD_BOOKMARK = "p3.eNqrVipTsjLWUSpSsopWSlWK1VFKAbFSMpV0lEpKQPxiED8dxEpKV7IyqAUARhQM7w"


def test_p1_5_old_p3_bookmark_still_opens(net, make_ns):
    at = run_page(p3=False, profile=OLD_BOOKMARK)
    assert "我的条线" in at.title[0].value
    ns = make_ns()
    cfg, notices = profile_code.decode(OLD_BOOKMARK)
    assert cfg is not None and notices[0].startswith("此链接来自旧版条线体系")   # P2 起旧码会迁移
    assert any(i.value.startswith("此链接来自旧版条线体系") for i in at.sidebar.info)
    ns["apply_packs_config"](cfg)
    expected = ["⚡"] + [f"{c['emoji']} {c['zh']}" for c in ns["CATEGORIES"]]
    got = [re.sub(r" \d+$", "", t.label) for t in at.tabs]
    assert got[0].startswith("⚡") and got[1:len(expected)] == expected[1:], got
    assert any("贸易" in g for g in got) and any("外交" in g for g in got)


# ---------------------------------------------------------------- P1-4 读者时区

@pytest.mark.parametrize("name", [None, "", "Mars/Olympus", "../etc/passwd"])
def test_reader_tz_falls_back_to_beijing(head_ns, name):
    assert head_ns["reader_tz"](name).key == "Asia/Shanghai"


def test_reader_tz_accepts_valid_zone(head_ns):
    assert head_ns["reader_tz"]("Europe/Berlin").key == "Europe/Berlin"


@pytest.mark.parametrize("key, city", [
    ("Asia/Shanghai", None), ("Asia/Chongqing", None), ("Asia/Harbin", None), ("PRC", None),
    ("Europe/Berlin", "Berlin"), ("America/New_York", "New York"), ("UTC", "UTC"),
    ("Asia/Hong_Kong", "Hong Kong"),
])
def test_tz_city(head_ns, key, city):
    from zoneinfo import ZoneInfo
    assert head_ns["tz_city"](ZoneInfo(key)) == city



def _fixed_story_net(net):
    """所有源都返回同一篇稿子(同链接 → 聚成一张卡),发布时间取整到分钟、在 24h 窗内。"""
    import email.utils
    from datetime import datetime, timedelta, timezone
    from fake_feeds import Resp
    t0 = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(second=0, microsecond=0)
    body = ('<?xml version="1.0"?><rss version="2.0"><channel><title>f</title>'
            '<item><title>China and EU resume trade talks on tariffs</title>'
            '<link>https://pub.example/fixed-story</link>'
            f'<pubDate>{email.utils.format_datetime(t0)}</pubDate></item></channel></rss>').encode()
    net.handler = lambda url, headers: Resp(body)
    return t0


def _set_browser_tz(monkeypatch, name):
    monkeypatch.setattr(type(st.context), "timezone", property(lambda self: name))


def _cards(at) -> list[str]:
    return sorted(m.value for m in at.markdown if "**[" in m.value)


@pytest.mark.parametrize("browser_tz, zone, label", [
    ("Asia/Shanghai", "Asia/Shanghai", "北京时间"),
    ("Europe/Berlin", "Europe/Berlin", "Berlin"),
    (None, "Asia/Shanghai", "北京时间"),
])
def test_p1_4_card_time_in_reader_zone(net, monkeypatch, browser_tz, zone, label):
    from zoneinfo import ZoneInfo
    t0 = _fixed_story_net(net)
    _set_browser_tz(monkeypatch, browser_tz)
    at = run_page()
    want = f"{t0.astimezone(ZoneInfo(zone)):%a %d %b %H:%M} {label}"
    metas = [c.value for c in at.caption if want in c.value]
    assert metas, (want, [c.value for c in at.caption])
    summary = at.caption[0].value
    assert re.search(rf"更新于 \d\d:\d\d {label}( ·|$)", summary) and "缓存" not in summary, summary


def test_p1_4_timezone_not_in_cache_key(net, monkeypatch):
    _fixed_story_net(net)
    _set_browser_tz(monkeypatch, "Asia/Shanghai")
    first = run_page()
    before = net.total
    assert before > 0
    _set_browser_tz(monkeypatch, "Europe/Berlin")
    second = run_page()
    assert net.total == before                              # 换时区不重抓
    assert _cards(first) == _cards(second) and _cards(first)


def test_p1_4_digest_push_output_still_berlin():
    """digest_push 调 build_digest(clusters, hours):默认参数仍是柏林,推送输出不变。"""
    from datetime import datetime, timedelta, timezone
    ns = digest_push.load_monitor_logic()
    now = datetime.now(timezone.utc)
    item = {"title": "t", "link": "https://x.example/1", "outlet": "X", "time": now - timedelta(hours=1),
            "primary": ns["CATEGORIES"][0]["id"]}
    cl = {"rep": item, "items": [item], "n": 1, "breaking": False, "diversity": 1}
    md = ns["build_digest"]([cl], 24)
    first = md.splitlines()[0]
    assert first.startswith("# 中欧监测早报 · ") and first.endswith(" (Berlin)"), first
    berlin = item["time"].astimezone(ns["BERLIN"])
    assert f"**{berlin:%d日%H:%M}**" in md
