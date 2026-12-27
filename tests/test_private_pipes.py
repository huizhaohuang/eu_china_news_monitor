"""私有管道(w2r 公众号实例、自建 RSSHub)的离线验收:全部 mock,不联网。

N3:任何错误信息、健康面板、请求计数里都搜不到主机名和密钥。
主机一律用带端口的假地址:requests 的报错里"带端口"和"不带端口"两种写法都会出现。
"""

import json

import pytest
import requests
import streamlit as st
from fake_feeds import FakeNet, Resp, rss, src

import event_merge
import fetch_state
import gnews_decoder
import stale_guard

W2R_HOST = "10.9.8.7:8080"
W2R_FORMS = ("10.9.8.7:8080", "10.9.8.7")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    st.cache_data.clear()
    fetch_state.reset()
    for k in ("W2R_HOST", "RSSHUB_HOST", "RSSHUB_KEY"):
        monkeypatch.delenv(k, raising=False)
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


def configure(ns: dict, **values) -> dict:
    """替换命名空间里的 _secret:测试只用这里给的值,不读本机 secrets.toml / 环境变量。"""
    ns["_secret"] = lambda name: values.get(name, "")
    return ns


class RealisticResp(Resp):
    """raise_for_status 的文字与 requests 一致:自带完整网址。"""

    def __init__(self, content: bytes, status: int, url: str):
        super().__init__(content, status)
        self.url = url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error: Not Found for url: {self.url}",
                                     response=self)


def leaky_handler(url, headers):
    """模拟真实报错:连接失败的文字带 host=/port=/路径,HTTP 错误的文字带完整网址。"""
    from urllib.parse import urlparse
    p = urlparse(url)
    if "/conn" in url:
        raise requests.ConnectionError(
            f"HTTPConnectionPool(host='{p.hostname}', port={p.port}): Max retries exceeded "
            f"with url: {p.path}?{p.query} (Caused by NewConnectionError('{p.netloc}'))")
    if "/notfound" in url:
        return RealisticResp(b"", 404, url)
    if "/boom" in url:
        return RealisticResp(b"", 500, url)
    return Resp(rss([("中欧贸易稿件 " + p.path, f"https://pub.example{p.path}", 1)]))


def assert_clean(text: str, forbidden) -> None:
    for f in forbidden:
        assert f not in text, f"泄露了 {f!r}: {text[:300]}"


def state_dump() -> str:
    """fetch_state 里所有会被展示的东西:失败文案 + 计数。"""
    return json.dumps([msg for _, msg in fetch_state._failed.values()], ensure_ascii=False) \
        + json.dumps(fetch_state.stats())


# ---------------------------------------------------------------- w2r(任务 1:修现有泄露)

def w2r(fid: str) -> dict:
    return src(fid, name=f"公众号 {fid}", value=f"w2r:{fid}")


def test_w2r_errors_never_show_host(make_ns, net):
    net.handler = leaky_handler
    ns = configure(make_ns(), W2R_HOST=W2R_HOST)
    sources = [w2r("conn"), w2r("notfound"), w2r("boom"), w2r("ok")]
    _, health, _ = ns["fetch_all"](json.dumps(sources), 24, "t")
    by = {h["name"]: h for h in health}
    assert net.total == 4                                   # 确实请求了私有实例
    assert by["公众号 ok"]["ok"]
    assert by["公众号 conn"]["error"] == "ConnectionError"
    assert by["公众号 notfound"]["error"] == "HTTPError: HTTP 404"
    assert by["公众号 boom"]["error"] == "HTTPError: HTTP 500"
    assert_clean(json.dumps(health, ensure_ascii=False), W2R_FORMS)
    assert_clean(state_dump(), W2R_FORMS)


def test_w2r_test_feed_never_shows_host(make_ns, net):
    net.handler = leaky_handler
    ns = configure(make_ns(), W2R_HOST=W2R_HOST)
    for fid in ("conn", "notfound"):
        ok, msg = ns["test_feed"]("rss", f"w2r:{fid}")
        assert not ok
        assert_clean(msg, W2R_FORMS)


def test_w2r_unconfigured_fails_without_request(make_ns, net):
    ns = configure(make_ns())
    items, h = ns["fetch_one"](w2r("abc"), 24)
    assert (items, h["ok"], h["error"]) == ([], False, "未配置 W2R_HOST")
    assert ns["test_feed"]("rss", "w2r:abc") == (False, "抓取失败: 未配置 W2R_HOST")
    assert net.total == 0


def test_public_error_text_unchanged(make_ns, net):
    """公开源的错误原文照旧显示(排障要看网址),脱敏只针对私有实例。"""
    net.handler = leaky_handler
    ns = configure(make_ns(), W2R_HOST=W2R_HOST)
    _, h = ns["fetch_one"](src("x", value="https://feed.example/notfound"), 24)
    assert h["error"] == "HTTPError: 404 Client Error: Not Found for url: https://feed.example/notfound"


def test_scrub_hides_both_host_forms_and_route_codes(make_ns):
    ns = configure(make_ns(), W2R_HOST=W2R_HOST)
    text = "x 10.9.8.7:8080 y 10.9.8.7 z /a?code=0123456789abcdef0123456789ABCDEF"
    assert ns["_scrub"](text) == "x ‹hidden› y ‹hidden› z /a?code=‹hidden›"


# ---------------------------------------------------------------- rsshub:(任务 2)

RSSHUB_HOST = "http://10.1.2.3:1200"                     # 自建常见写法:http + IP + 端口
RSSHUB_KEY = "K3y-S3cret"


def md5(text: str) -> str:
    import hashlib
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def rh(route: str, **kw) -> dict:
    return src(route, **{"name": f"RSSHub {route}", "value": f"rsshub:{route}", **kw})


@pytest.mark.parametrize("cfg, value, expected", [
    # 带协议和端口:原样使用(不补 https、不丢端口);code = md5(编码后路径 + 密钥)
    ({"RSSHUB_HOST": RSSHUB_HOST, "RSSHUB_KEY": RSSHUB_KEY}, "rsshub:/caixin/latest",
     f"http://10.1.2.3:1200/caixin/latest?code={md5('/caixin/latest' + RSSHUB_KEY)}"),
    ({"RSSHUB_HOST": RSSHUB_HOST + "/"}, "rsshub:/caixin/latest", "http://10.1.2.3:1200/caixin/latest"),
    ({"RSSHUB_HOST": "rss.example.org"}, "rsshub:/yicai/latest", "https://rss.example.org/yicai/latest"),
    ({}, "rsshub:/caixin/latest", "https://rsshub-host-not-configured.invalid/caixin/latest"),
    ({"RSSHUB_KEY": RSSHUB_KEY}, "rsshub:/caixin/latest",          # 只配了密钥:不生成 code
     "https://rsshub-host-not-configured.invalid/caixin/latest"),
    ({"RSSHUB_HOST": RSSHUB_HOST, "RSSHUB_KEY": RSSHUB_KEY}, "rsshub:/21caijing/channel/热点",
     "http://10.1.2.3:1200/21caijing/channel/%E7%83%AD%E7%82%B9?code="
     + md5("/21caijing/channel/%E7%83%AD%E7%82%B9" + RSSHUB_KEY)),
    ({"RSSHUB_HOST": RSSHUB_HOST, "RSSHUB_KEY": RSSHUB_KEY}, "rsshub:/nbd?limit=5",
     f"http://10.1.2.3:1200/nbd?limit=5&code={md5('/nbd' + RSSHUB_KEY)}"),
])
def test_rsshub_url_expansion(make_ns, cfg, value, expected):
    ns = configure(make_ns(), **cfg)
    assert ns["_source_url"]({"type": "rss", "value": value}, 24) == expected


def test_n1_rsshub_unconfigured_is_a_failed_source_without_requests(make_ns, net):
    ns = configure(make_ns())
    sources = [rh("/caixin/latest"), rh("/yicai/latest"), src(1)]
    clusters, health, _ = ns["fetch_all"](json.dumps(sources), 24, "t")
    by = {h["name"]: h for h in health}
    for name in ("RSSHub /caixin/latest", "RSSHub /yicai/latest"):
        assert (by[name]["ok"], by[name]["error"]) == (False, "未配置 RSSHUB_HOST")
    assert by["S1"]["ok"] and clusters                       # 其他源不受影响
    assert set(net.calls) == {"https://feed.example/1"}       # 没有向 .invalid 发请求
    assert ns["test_feed"]("rss", "rsshub:/caixin/latest") == (False, "抓取失败: 未配置 RSSHUB_HOST")


def test_n3_rsshub_errors_counter_and_test_feed_never_show_host_or_key(make_ns, net):
    net.handler = leaky_handler
    ns = configure(make_ns(), RSSHUB_HOST=RSSHUB_HOST, RSSHUB_KEY=RSSHUB_KEY, W2R_HOST=W2R_HOST)
    routes = ["/conn/a", "/notfound/b", "/boom/c", "/ok/d"]
    sources = [rh(r) for r in routes] + [w2r("conn")]
    _, health, _ = ns["fetch_all"](json.dumps(sources), 24, "t")
    codes = [md5(r + RSSHUB_KEY) for r in routes]
    forbidden = ("10.1.2.3:1200", "10.1.2.3", RSSHUB_KEY, *codes, *W2R_FORMS)
    assert sum(not h["ok"] for h in health) == 4
    assert {h["error"] for h in health if not h["ok"]} == {"ConnectionError", "HTTPError: HTTP 404",
                                                           "HTTPError: HTTP 500"}
    assert_clean(json.dumps(health, ensure_ascii=False), forbidden)
    assert_clean(state_dump(), forbidden)
    for r in routes[:2]:
        ok, msg = ns["test_feed"]("rss", f"rsshub:{r}")
        assert not ok
        assert_clean(msg, forbidden)
    # 密钥原文从不进入任何请求网址(只有按路由算出的 code)
    assert net.calls and all(RSSHUB_KEY not in u for u in net.calls)
    assert any(codes[3] in u for u in net.calls)


# ---------------------------------------------------------------- 源级 outlet / fallback(任务 3)

def chinanews(primary="https://news.example/boom", **kw) -> dict:
    return src("cn", name="中新社 · 即时新闻", value=primary, fallback="rsshub:/chinanews",
               outlet="中国新闻网", lang="zh", **kw)


def test_fallback_used_when_primary_fails(make_ns, net):
    net.handler = leaky_handler
    ns = configure(make_ns(), RSSHUB_HOST=RSSHUB_HOST)
    items, h = ns["fetch_one"](chinanews(), 24)
    assert h["ok"] and h["fallback"] is True and h["error"] == ""
    assert items and {i["outlet"] for i in items} == {"中国新闻网"}
    assert set(net.calls) == {"https://news.example/boom", "http://10.1.2.3:1200/chinanews"}


def test_fallback_not_requested_when_primary_works(make_ns, net):
    net.handler = leaky_handler
    ns = configure(make_ns(), RSSHUB_HOST=RSSHUB_HOST)
    items, h = ns["fetch_one"](chinanews("https://news.example/ok"), 24)
    assert h["ok"] and "fallback" not in h and items
    assert set(net.calls) == {"https://news.example/ok"}


def test_primary_not_hammered_during_negative_cache(make_ns, net):
    net.handler = leaky_handler
    ns = configure(make_ns(), RSSHUB_HOST=RSSHUB_HOST)
    for _ in range(3):
        _, h = ns["fetch_one"](chinanews(), 24)
        assert h["fallback"] is True
    assert net.calls["https://news.example/boom"] == 1       # 60 秒内只撞一次主地址
    assert net.calls["http://10.1.2.3:1200/chinanews"] == 1  # 备用的成功响应走共享缓存


def test_both_fail_reports_both_without_leaking(make_ns, net):
    net.handler = leaky_handler
    ns = configure(make_ns(), RSSHUB_HOST=RSSHUB_HOST, RSSHUB_KEY=RSSHUB_KEY)
    bad = dict(chinanews(), fallback="rsshub:/conn/chinanews")
    _, h = ns["fetch_one"](bad, 24)
    assert not h["ok"]
    assert h["error"].startswith("HTTPError: 500 Client Error")       # 公开主地址:原文
    assert h["error"].endswith(";备用源也失败:ConnectionError")     # 私有备用:只给类型
    assert_clean(h["error"], ("10.1.2.3", RSSHUB_KEY))
    ns2 = configure(make_ns())
    _, h2 = ns2["fetch_one"](chinanews(), 24)
    assert h2["error"].endswith(";备用源也失败:未配置 RSSHUB_HOST")


def test_refresh_clears_fallback_url_too(make_ns, net, monkeypatch):
    net.handler = leaky_handler
    ns = configure(make_ns(), RSSHUB_HOST=RSSHUB_HOST)
    t = [fetch_state.now()]
    monkeypatch.setattr(fetch_state, "now", lambda: t[0])
    ns["fetch_one"](chinanews(), 24)                          # 用了备用 → 备用地址有成功记录
    t[0] += 301
    ns["refresh_sources"]([chinanews()], 24, "t")
    fetch_state.clear_failures()
    ns["fetch_one"](chinanews(), 24)
    assert net.calls["http://10.1.2.3:1200/chinanews"] == 2  # 刷新后备用地址确实重抓


def test_outlet_field_overrides_name_derived_outlet(make_ns, net):
    ns = configure(make_ns())
    items, _ = ns["fetch_one"](src(1, name="澎湃 · 要闻(RSSHub)", outlet="ThePaper.cn"), 24)
    assert {i["outlet"] for i in items} == {"ThePaper.cn"}
    items, _ = ns["fetch_one"](src(2, name="澎湃 · 要闻(RSSHub)"), 24)
    assert {i["outlet"] for i in items} == {"澎湃"}           # 未设 outlet:原逻辑不变


def test_beat_packs_resolve_carries_outlet_and_fallback(monkeypatch):
    import beat_packs
    reg = {"sources": [
        {"name": "中新社 · 即时新闻", "type": "rss", "value": "https://news.example/x", "lang": "zh",
         "filter": "none", "region": "cn", "source_type": "mainstream", "domains": ["general"],
         "tier": "core", "enabled": True, "outlet": "中国新闻网", "fallback": "rsshub:/chinanews"},
        {"name": "普通源", "type": "rss", "value": "https://plain.example/x", "lang": "zh",
         "filter": "none", "region": "cn", "source_type": "mainstream", "domains": ["general"],
         "tier": "core", "enabled": True}]}
    monkeypatch.setattr(beat_packs, "load_registry", lambda: reg)
    sources, _, _ = beat_packs.resolve({"domains": ["macro"], "background": True})   # 国内背景层
    by = {s["name"]: s for s in sources}
    assert by["中新社 · 即时新闻"]["outlet"] == "中国新闻网"
    assert by["中新社 · 即时新闻"]["fallback"] == "rsshub:/chinanews"
    assert "outlet" not in by["普通源"] and "fallback" not in by["普通源"]


# ---------------------------------------------------------------- N2:跨管道同稿只出一张卡(任务 4)

STORY = "央行宣布下调存款准备金率0.5个百分点 释放长期资金约1万亿元"
DIRECT = "https://www.caixin.com/2026-12-24/102001.html"
GLINK = "https://news.google.com/rss/articles/CBMiTWINS"
PIPES = [rh("/caixin/latest", name="财新 · 最新(RSSHub)", outlet="财新", lang="zh"),
         {"name": "财新中文 (via GNews)", "type": "gnews", "value": "site:caixin.com when:2d",
          "gnews_locale": "zh", "lang": "zh", "lane": "cn-media", "filter": "none", "enabled": True}]


def two_pipes(gtitle: str = STORY + " - 财新"):
    """同一篇稿子:RSSHub 给直达链接,Google News 给跳转链接(标题带 " - 媒体名")。"""
    def handler(url, headers):
        if "news.google.com" in url:
            return Resp(rss([(gtitle, GLINK, 1.2)]))
        if "/caixin/latest" in url:
            return Resp(rss([(STORY, DIRECT, 1.0)]))
        return Resp(rss([]))
    return handler


def run_pipes(make_ns, net, monkeypatch, gtitle=STORY + " - 财新", mapping=None):
    asked: list[str] = []

    def resolve(urls, **k):
        asked.extend(urls)
        return mapping or {}
    monkeypatch.setattr(gnews_decoder, "resolve_batch", resolve)
    net.handler = two_pipes(gtitle)
    ns = configure(make_ns(), RSSHUB_HOST=RSSHUB_HOST)
    clusters, health, n = ns["fetch_all"](json.dumps(PIPES), 24, "t")
    assert all(h["ok"] for h in health)
    return clusters, n, asked


def test_n2_decoded_link_dedups_by_url(make_ns, net, monkeypatch):
    clusters, n, _ = run_pipes(make_ns, net, monkeypatch, mapping={GLINK: DIRECT})
    assert (len(clusters), n, clusters[0]["diversity"]) == (1, 1, 1)
    assert clusters[0]["rep"]["link"] == DIRECT


def test_n2_undecoded_twin_dropped_before_spending_decode_budget(make_ns, net, monkeypatch):
    """解码预算为 0(本轮一个都没解出):靠"同媒体 + 同标题"丢掉 Google 版。"""
    clusters, n, asked = run_pipes(make_ns, net, monkeypatch)
    assert (len(clusters), n, clusters[0]["diversity"]) == (1, 1, 1)
    assert clusters[0]["rep"]["link"] == DIRECT
    assert GLINK not in asked                                 # 重复的 Google 版不占解码预算


def test_n2_truncated_google_title_still_one_card(make_ns, net, monkeypatch):
    clusters, n, _ = run_pipes(make_ns, net, monkeypatch, gtitle=STORY[:28] + "... - 财新")
    assert n == 2                                             # 标题不同,第 ② 层不动
    assert (len(clusters), clusters[0]["n"], clusters[0]["diversity"]) == (1, 2, 1)


def test_n2_control_other_outlet_same_title_is_kept(make_ns, net, monkeypatch):
    """对照:别家媒体的同题稿不是"同一条",第 ② 层不能丢(由聚类合并、计入报道数)。"""
    clusters, n, _ = run_pipes(make_ns, net, monkeypatch, gtitle=STORY + " - 新浪财经")
    assert n == 2
    assert (len(clusters), clusters[0]["n"]) == (1, 2)


def test_n2_page_shows_one_card(net, monkeypatch):
    """整页:同一篇稿子分别从 rsshub 源和 gnews 源进来,每个 tab 里最多一张卡,且确实出现。"""
    from streamlit.testing.v1 import AppTest
    import beat_packs
    import digest_push
    import profile_code
    meta = {"region": "cn", "source_type": "mainstream", "domains": ["general"], "tier": "core"}
    monkeypatch.setattr(beat_packs, "load_registry", lambda: {"sources": [
        {**PIPES[0], **meta}, {**PIPES[1], **meta}]})
    monkeypatch.setenv("RSSHUB_HOST", RSSHUB_HOST)
    net.handler = two_pipes()
    at = AppTest.from_file(str(digest_push.APP), default_timeout=60)
    at.query_params["profile"] = profile_code.encode(
        {"regions": ["cn"], "domains": ["macro"], "source_types": ["gov"], "background": True})
    at.run()
    assert not at.exception, at.exception
    assert any("/caixin/latest" in u for u in net.calls) and any("news.google.com" in u for u in net.calls)
    card = f"**[{STORY}]("
    per_tab = [sum(card in m.value for m in tab.markdown) for tab in at.tabs]
    assert max(per_tab) == 1 and sum(per_tab) >= 1, per_tab


# ---------------------------------------------------------------- 注册表与整页(任务 5)

def registry_sources() -> list[dict]:
    from pathlib import Path
    reg = Path(__file__).resolve().parent.parent / "source_registry.json"
    return json.loads(reg.read_text(encoding="utf-8"))["sources"]


def test_registry_private_values_carry_no_host():
    srcs = registry_sources()
    rsshub = [s for s in srcs if s["value"].startswith("rsshub:")]
    assert len(rsshub) == 12                    # 补源第一批(2026-12-28)前为 6
    assert all(s["value"].startswith("rsshub:/") and s.get("outlet") for s in rsshub)
    for s in srcs:
        if s.get("fallback"):
            assert s["fallback"].startswith(("rsshub:/", "w2r:")), s["name"]
        assert "rsshub" not in s["value"].lower() or s["value"].startswith("rsshub:/"), s["name"]


def test_n1_page_ok_and_rsshub_sources_shown_failed_when_unconfigured(net):
    """未配置 RSSHUB_HOST:真实注册表、国内区域档案,页面正常,rsshub 源显示为失败。"""
    from streamlit.testing.v1 import AppTest
    import digest_push
    import profile_code
    at = AppTest.from_file(str(digest_push.APP), default_timeout=60)
    at.query_params["profile"] = profile_code.encode(
        {"regions": ["cn"], "domains": ["macro", "central-bank"], "source_types": ["gov"], "background": True})
    at.query_params["debug"] = "1"                          # 健康面板只在维护模式出现
    at.run()
    assert not at.exception, at.exception
    lines = [c.value for c in at.sidebar.caption if "(RSSHub)" in c.value]
    assert len(lines) == 9, lines               # 补源第一批:+央行公开市场公告、财联社加红电报/头条(背景层)
    assert all(l.startswith("🔴") and l.endswith("未配置 RSSHUB_HOST") for l in lines)
    assert not any(".invalid" in u for u in net.calls)
    assert any("chinanews.com.cn/rss/scroll-news.xml" in u for u in net.calls)   # 直连源照常抓


def test_n3_page_never_shows_host_or_key(net, monkeypatch):
    """整页:私有实例全部报错(错误文字自带网址),侧边栏健康面板、计数、正文都搜不到主机和密钥。"""
    from urllib.parse import urlparse
    from streamlit.testing.v1 import AppTest
    import digest_push
    import profile_code
    monkeypatch.setenv("RSSHUB_HOST", RSSHUB_HOST)
    monkeypatch.setenv("RSSHUB_KEY", RSSHUB_KEY)
    monkeypatch.setenv("W2R_HOST", W2R_HOST)

    def handler(url, headers):
        p = urlparse(url)
        if p.hostname in ("10.1.2.3", "10.9.8.7"):
            raise requests.ConnectionError(f"HTTPConnectionPool(host='{p.hostname}', port={p.port}): "
                                           f"Max retries exceeded with url: {p.path}?{p.query}")
        return FakeNet._default(url, headers)
    net.handler = handler
    at = AppTest.from_file(str(digest_push.APP), default_timeout=60)
    at.query_params["profile"] = profile_code.encode(
        {"regions": ["cn"], "domains": ["macro", "central-bank"], "source_types": ["gov"], "background": True})
    at.query_params["debug"] = "1"                          # 健康面板只在维护模式出现
    at.run()
    assert not at.exception, at.exception
    private_calls = [u for u in net.calls if "10.1.2.3" in u]
    assert len(private_calls) == 9                            # 9 个 rsshub 源确实请求了私有实例(补源第一批前为 6)
    codes = [urlparse(u).query.split("code=")[1] for u in private_calls]
    lines = [c.value for c in at.sidebar.caption if "(RSSHub)" in c.value]
    assert len(lines) == 9 and all(l.endswith("ConnectionError") for l in lines), lines
    page = json.dumps([e.value for kind in ("caption", "markdown", "error", "warning", "info", "text")
                       for e in getattr(at, kind)]
                      + [e.value for kind in ("caption", "markdown") for e in getattr(at.sidebar, kind)],
                      ensure_ascii=False, default=str)
    assert_clean(page, ("10.1.2.3", RSSHUB_KEY, *codes, *W2R_FORMS))
