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
    return src(route, name=f"RSSHub {route}", value=f"rsshub:{route}", **kw)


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
