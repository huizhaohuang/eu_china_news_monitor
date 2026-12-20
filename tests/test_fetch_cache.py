"""按源缓存(SPEC 阶段 A)的离线验收:全部 mock requests.get,不联网。

两个 make_ns() 命名空间 = 两个会话的 rerun:主脚本模块级变量不共享,
所以这里能抓到"缓存误放进主脚本 dict"这类只在多用户下才暴露的错误。
"""

import json
from pathlib import Path

import pytest
import requests
import streamlit as st
from fake_feeds import FakeNet, Resp, rss, src

import event_merge
import gnews_decoder
import stale_guard

GOLDEN = Path(__file__).with_name("data") / "golden_fetch_all.json"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """每个测试从空缓存开始;抓取之外的三个联网口(解码/核验/LLM)全部堵死。"""
    st.cache_data.clear()
    monkeypatch.setattr(gnews_decoder, "resolve_batch", lambda urls, **k: {})
    monkeypatch.setattr(stale_guard, "filter_stale", lambda items, cutoff: (items, 0))
    monkeypatch.setattr(event_merge, "_call_llm", lambda pairs: [False] * len(pairs))
    yield
    st.cache_data.clear()


@pytest.fixture
def net(monkeypatch):
    n = FakeNet()
    monkeypatch.setattr(requests, "get", n.get)
    return n


# ---------------------------------------------------------------- 验收标准 A1–A4

@pytest.mark.xfail(strict=True, reason="任务 2 实现 _fetch_raw 后去掉")
def test_a1_overlapping_profiles_fetch_each_url_once(make_ns, net):
    a, b = make_ns(), make_ns()
    a["fetch_all"](json.dumps([src(i) for i in range(10)]), 24, "profile-a")
    _, health, _ = b["fetch_all"](json.dumps([src(i) for i in range(2, 12)]), 24, "profile-b")
    assert all(h["ok"] and h["total"] == 1 for h in health)
    assert len(net.calls) == 12
    assert set(net.calls.values()) == {1}, net.calls


@pytest.mark.xfail(strict=True, reason="任务 2 实现 _fetch_raw 后去掉")
def test_a2_windows_share_queries_that_already_cover_them(make_ns, net):
    wide = src("w", type="gnews", value="site:a.example China when:2d")
    narrow = src("n", type="gnews", value="site:b.example China when:1d")
    for hours in (24, 48):
        make_ns()["fetch_all"](json.dumps([wide, narrow]), hours, "p")
    by_site = {site: sorted(c for u, c in net.calls.items() if site in u)
               for site in ("a.example", "b.example")}
    assert by_site["a.example"] == [1]       # when:2d 覆盖两种窗口 → 同一 URL,只抓一次
    assert by_site["b.example"] == [1, 1]    # when:1d 在 48h 下被改写 → 确实是两个 URL


@pytest.mark.xfail(strict=True, reason="任务 3 实现 refresh_sources 后去掉")
def test_a3_refresh_leaves_other_users_sources_cached(make_ns, net, monkeypatch):
    import fetch_state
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
