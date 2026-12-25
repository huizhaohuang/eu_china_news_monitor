"""按源缓存(SPEC 阶段 A)的离线验收:全部 mock requests.get,不联网。

两个 make_ns() 命名空间 = 两个会话的 rerun:主脚本模块级变量不共享,
所以这里能抓到"缓存误放进主脚本 dict"这类只在多用户下才暴露的错误。
"""

import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import requests
import streamlit as st
from fake_feeds import FakeNet, Resp, rss, src

import digest_push
import event_merge
import fetch_state
import gnews_decoder
import profile_code
import stale_guard

GOLDEN = Path(__file__).with_name("data") / "golden_fetch_all.json"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """每个测试从空缓存开始;抓取之外的三个联网口(解码/核验/LLM)全部堵死。"""
    st.cache_data.clear()
    fetch_state.reset()
    monkeypatch.setattr(gnews_decoder, "resolve_batch", lambda urls, **k: {})
    monkeypatch.setattr(stale_guard, "filter_stale", lambda items, cutoff: (items, 0))
    monkeypatch.setattr(event_merge, "_call_llm", lambda pairs: [False] * len(pairs))
    yield
    st.cache_data.clear()
    fetch_state.reset()


@pytest.fixture
def net(monkeypatch):
    n = FakeNet()
    monkeypatch.setattr(requests, "get", n.get)
    return n


# ---------------------------------------------------------------- 验收标准 A1–A4

def test_a1_overlapping_profiles_fetch_each_url_once(make_ns, net):
    a, b = make_ns(), make_ns()
    a["fetch_all"](json.dumps([src(i) for i in range(10)]), 24, "profile-a")
    _, health, _ = b["fetch_all"](json.dumps([src(i) for i in range(2, 12)]), 24, "profile-b")
    assert all(h["ok"] and h["total"] == 1 for h in health)
    assert len(net.calls) == 12
    assert set(net.calls.values()) == {1}, net.calls


def test_a2_windows_share_queries_that_already_cover_them(make_ns, net):
    wide = src("w", type="gnews", value="site:a.example China when:2d")
    narrow = src("n", type="gnews", value="site:b.example China when:1d")
    for hours in (24, 48):
        make_ns()["fetch_all"](json.dumps([wide, narrow]), hours, "p")
    by_site = {site: sorted(c for u, c in net.calls.items() if site in u)
               for site in ("a.example", "b.example")}
    assert by_site["a.example"] == [1]       # when:2d 覆盖两种窗口 → 同一 URL,只抓一次
    assert by_site["b.example"] == [1, 1]    # when:1d 在 48h 下被改写 → 确实是两个 URL


def test_a3_refresh_leaves_other_users_sources_cached(make_ns, net, monkeypatch):
    a, b = make_ns(), make_ns()
    mine, theirs = [src(1), src(2)], [src(2), src(3)]
    a["fetch_all"](json.dumps(mine), 24, "a")
    b["fetch_all"](json.dumps(theirs), 24, "b")
    real = fetch_state.now
    monkeypatch.setattr(fetch_state, "now", lambda: real() + 301)  # 过了 5 分钟保护期
    a["refresh_sources"](mine, 24, "a")
    # 直接查原始层:走 b 的 fetch_all 会被外层缓存挡住,测不出东西
    b["_fetch_raw"](src(3)["value"])
    assert net.calls[src(3)["value"]] == 1
    a["fetch_all"](json.dumps(mine), 24, "a")
    assert net.calls[src(1)["value"]] == 2   # 对照:本人的源确实重抓了


def golden_handler(url, headers):
    """覆盖:同题合并、跨语言、闸门、突发、去重、超窗、坏 feed、HTTP 错误。"""
    feeds = {
        "1": [("EU imposes tariffs on Chinese electric vehicles after BYD probe", "https://a.example/1", 2),
              ("Germany and China agree new rare earth export licences", "https://a.example/2", 3.1),
              ("Local football club wins the regional cup final", "https://a.example/3", 4.2)],
        "2": [("EU imposes tariffs on Chinese electric vehicles following BYD probe", "https://b.example/1", 2.5),
              ("Nexperia chip exports to Europe resume as Beijing lifts curbs", "https://b.example/2", 5.3),
              ("Chinese solar makers face new EU subsidy investigation", "https://b.example/3", 30)],
        "3": [("欧盟对中国电动汽车加征关税 比亚迪回应", "https://c.example/1", 1.7),
              ("商务部回应欧盟对华贸易限制措施", "https://c.example/2", 6.4)],
        "4": [("China steel output falls 23.6% in November on weak demand - Example Wire",
               "https://d.example/1", 7.5),
              ("EU imposes tariffs on Chinese electric vehicles after BYD probe - Example Wire",
               "https://www.a.example/1?utm_source=x", 2)],
    }
    key = url.rsplit("/", 1)[-1]
    if key == "500":
        return Resp(b"", 500)
    if key == "junk":
        return Resp(b"<html>not a feed")
    return Resp(rss(feeds["4" if "news.google" in url else key]))


def golden_snapshot(ns) -> dict:
    sources = [src(1, filter="china"), src(2), src(3, lang="zh", filter="europe"),
               src(4, type="gnews", value="site:d.example China when:1d"),
               src(500), src("junk"), src(1, name="off", enabled=False)]
    clusters, health, n = ns["fetch_all"](json.dumps(sources), 24, "golden")
    return {
        "n_items": n,
        "clusters": [{"rep": c["rep"]["title"], "primary": c["rep"]["primary"],
                      "items": [[i["title"], i["link"], i["outlet"], sorted(i["cats"])] for i in c["items"]],
                      "diversity": c["diversity"], "langs": sorted(c["langs"]),
                      "cats": c["cats"], "breaking": c["breaking"]} for c in clusters],
        "health": [{k: h[k] for k in ("name", "ok", "kept", "total", "error")} for h in health],
    }


def test_a4_output_identical_to_pre_cache_code(make_ns, net):
    """黄金样本由阶段 A 改动前的代码生成;缓存层不得改变任何输出(含错误文案)。"""
    net.handler = golden_handler
    assert golden_snapshot(make_ns()) == json.loads(GOLDEN.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 失败处理

def _clock(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(fetch_state, "now", lambda: t[0])
    return t


def test_failure_is_negative_cached_for_60s_only(make_ns, net, monkeypatch):
    t = _clock(monkeypatch)
    net.handler = lambda url, headers: Resp(b"", 500)
    ns, s = make_ns(), src(1)
    for _ in range(3):
        _, health = ns["fetch_one"](s, 24)
        assert health["error"] == "HTTPError: 500 Error"   # 负缓存命中时文案也不变
    assert net.total == 1
    t[0] += 59
    ns["fetch_one"](s, 24)
    assert net.total == 1
    t[0] += 1
    net.handler = FakeNet._default                          # 源恢复
    items, health = ns["fetch_one"](s, 24)
    assert health["ok"] and len(items) == 1 and net.total == 2


def test_concurrent_callers_do_not_queue_through_the_same_timeout(make_ns, net):
    def slow_fail(url, headers):
        time.sleep(0.2)
        raise requests.ConnectTimeout("slow")

    net.handler = slow_fail
    ns = make_ns()
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda _: ns["fetch_one"](src(1), 24)[1]["error"], range(8)))
    assert net.total == 1
    assert set(results) == {"ConnectTimeout: slow"}


def test_403_falls_back_to_reader_ua_and_is_cached(make_ns, net):
    def handler(url, headers):
        if "Mozilla" in headers["User-Agent"]:
            return Resp(b"", 403)
        return FakeNet._default(url, headers)

    net.handler = handler
    ns = make_ns()
    for _ in range(2):
        assert ns["fetch_one"](src(1), 24)[1]["ok"]
    assert net.total == 2                                   # 浏览器 UA + 阅读器 UA,第二轮全命中


# ---------------------------------------------------------------- 手动刷新与启停源

def test_refresh_wait_boundaries(head_ns):
    wait = head_ns["refresh_wait"]
    assert wait(None, 1000) == 0
    assert wait(1000, 1000) == 300
    assert wait(1000, 1299.5) == 1
    assert wait(1000, 1300) == 0
    # 回归(CI 抓到):时钟带小数时浮点误差曾让 300 秒向上取整成 301(显示 5:01)
    clocks = [i * 0.0137 + 431.7 for i in range(5000)]
    assert {wait(c, c) for c in clocks} == {300}
    assert {wait(c, c + 300) for c in clocks} == {0}


def test_refresh_skips_urls_fetched_within_5_minutes(make_ns, net, monkeypatch):
    t = _clock(monkeypatch)
    ns, old, fresh = make_ns(), src("old"), src("fresh")
    ns["fetch_all"](json.dumps([old]), 24, "p")
    t[0] += 200
    ns["fetch_all"](json.dumps([fresh]), 24, "p")           # 别人刚抓过的源
    t[0] += 100                                             # old=300s, fresh=100s
    both = [old, fresh]
    ns["refresh_sources"](both, 24, "p")
    ns["fetch_all"](json.dumps(both), 24, "p")
    assert net.calls[old["value"]] == 2
    assert net.calls[fresh["value"]] == 1


def test_no_site_wide_cache_clear_left():
    code = (Path(digest_push.APP)).read_text(encoding="utf-8")
    calls = [ln for ln in code.splitlines() if ln.strip() == "st.cache_data.clear()"]
    assert not calls


@pytest.fixture
def app(net):
    """完整页面(p3 配置码 = 零落盘),网络全部 mock。"""
    from streamlit.testing.v1 import AppTest
    code = profile_code.encode({"regions": ["cn-eu"], "domains": ["trade-tariff"],
                                "source_types": ["gov"], "background": False})
    at = AppTest.from_file(str(digest_push.APP), default_timeout=60)
    at.query_params["profile"] = code
    at.query_params["debug"] = "1"                          # 勾选框与 📶 计数只在维护模式出现
    at.run()
    assert not at.exception, at.exception
    assert net.total > 1
    return at


def test_refresh_button_works_once_then_cools_down(app, net, monkeypatch):
    first = net.total
    assert app.button(key="refresh").label == "🔄 刷新"
    t = [float(math.ceil(fetch_state.now())) + 301]         # 取整秒,让下面的 299/300 边界精确
    monkeypatch.setattr(fetch_state, "now", lambda: t[0])
    app.button(key="refresh").click().run()
    assert not app.exception
    assert net.total == 2 * first
    assert app.button(key="refresh").label == "🔄 5:00 后可刷新"
    t[0] += 299
    app.button(key="refresh").click().run()                 # 冷却期内:不重抓
    assert net.total == 2 * first
    t[0] += 1                                               # 到点后第一次点击就生效(文字变了也不丢)
    app.button(key="refresh").click().run()
    assert net.total == 3 * first


def test_toggling_a_source_refetches_nothing(app, net):
    before = net.total
    box = next(c for c in app.sidebar.checkbox if str(c.key).startswith("en_") and c.value)
    box.uncheck().run()
    assert not app.exception
    assert net.total == before


# ---------------------------------------------------------------- 请求计数器

def test_counter_counts_real_requests_only(make_ns, net, monkeypatch):
    t = _clock(monkeypatch)
    net.handler = lambda url, headers: (Resp(b"", 403) if "Mozilla" in headers["User-Agent"]
                                        and url.endswith("/1") else FakeNet._default(url, headers))
    ns = make_ns()
    for s in (src(1), src(2), src(1), src(2)):              # 后两次命中缓存
        ns["fetch_one"](s, 24)
    assert fetch_state.stats() == {"requests": 3, "urls": 2, "ua_retries": 1}
    assert net.total == 3
    t[0] += 600                                             # 滚出窗口
    assert fetch_state.stats() == {"requests": 0, "urls": 0, "ua_retries": 0}


def test_a5_five_profiles_stay_within_unique_source_count(make_ns, net):
    """A5 的离线替代:真实注册表上的 5 个不同档案连续访问(网络 mock)。"""
    expected, naive = set(), 0
    for domains in (["trade-tariff"], ["semiconductor"], ["ai"], ["diplomacy"], ["trade-tariff", "ai"]):
        ns = make_ns()
        sources, _ = ns["apply_packs_config"]({
            "regions": ["cn-eu"], "domains": domains, "source_types": ["gov", "industry", "thinktank"],
            "background": True, "keywords": [], "entities": []})
        ns["fetch_all"](json.dumps(sources), 24, ns["TAXONOMY_FP"])
        urls = {ns["_source_url"](s, 24) for s in sources if s.get("enabled", True)}
        urls = {u for u in urls if ".invalid" not in u}    # 未配置的私有实例:按设计不发请求(N1)
        expected |= urls
        naive += len(urls)
    assert naive > 2 * len(expected)                        # 档案确实大量重叠,测试才有意义
    assert set(net.calls) == expected
    assert fetch_state.stats() == {"requests": len(expected), "urls": len(expected), "ua_retries": 0}


def test_sidebar_shows_counter(app, net):
    line = next(c.value for c in app.sidebar.caption if c.value.startswith("📶"))
    assert line == f"📶 近 10 分钟全站抓取请求 {net.total} 次 · 去重源 {net.total} 个 · 403 重试 0 次"


# ---------------------------------------------------------------- 早报脚本(剥掉缓存装饰器运行)

def test_digest_retry_really_refetches_after_total_failure(net, monkeypatch, tmp_path):
    """首轮全失败 → 等网络就绪 → 重试必须真发请求,不能被 60 秒负缓存吃掉。"""
    online = []

    def handler(url, headers):
        if not online:
            raise requests.ConnectionError("offline")
        return FakeNet._default(url, headers)

    net.handler = handler
    logic = digest_push.load_monitor_logic()
    logic["load_sources"] = lambda: [src(1), src(2)]
    monkeypatch.setattr(digest_push, "load_monitor_logic", lambda: logic)
    monkeypatch.setattr(digest_push, "DIGEST_DIR", tmp_path)
    monkeypatch.setattr(digest_push, "notify", lambda *a: None)
    monkeypatch.setattr(digest_push.time, "sleep", lambda s: online.append(s))
    monkeypatch.setattr(sys, "argv", ["digest_push.py", "--no-open"])
    assert digest_push.main() == 0
    assert online == [25]
    assert set(net.calls.values()) == {2}
    assert "China Europe trade story" in next(tmp_path.glob("*.md")).read_text(encoding="utf-8")
