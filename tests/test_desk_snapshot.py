"""P2-5:原中欧默认台在改版后(?desk=cn-eu)与改版前输出一致。

desk_snapshot.json 在改版前的代码上生成(当时默认台 = 不带参数的首页),之后只许读不许改。
全部 mock,不联网;标题按 URL 的 sha1 从一组中欧题材标题里挑,让归类与聚类真的跑起来。
"""

import hashlib
import json
from pathlib import Path

import pytest
import requests
import streamlit as st
from fake_feeds import FakeNet, Resp, rss

import digest_push
import event_merge
import fetch_state
import gnews_decoder
import stale_guard

REPO = Path(__file__).resolve().parent.parent
SNAPSHOT = Path(__file__).with_name("data") / "desk_snapshot.json"
DESK_QP: dict[str, str] = {}            # 改版前默认台在首页;C5 起改为 {"desk": "cn-eu"}

HEADLINES = [
    "EU and China resume talks on tariffs for Chinese electric vehicles",
    "Merz travels to Beijing with Volkswagen and BASF executives",
    "Macron and Xi discuss trade at Elysee meeting",
    "China tightens rare earth export controls, German industry warns",
    "Nexperia chip dispute escalates between the Netherlands and China",
    "European solar makers urge Brussels to curb Chinese panel imports",
    "China GDP growth slows as deflation pressure persists",
    "BYD opens battery plant in Hungary amid EU subsidy probe",
    "Bundesregierung prüft chinesische Beteiligung am Hamburger Hafen",
    "Wang Yi meets EU foreign policy chief Kallas in Brussels",
]


def _handler(url, headers):
    h = int(hashlib.sha1(url.encode()).hexdigest(), 16)
    title = HEADLINES[h % len(HEADLINES)]
    return Resp(rss([(title, f"https://pub.example/{h % 10**12}", 1 + h % 5)]))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    st.cache_data.clear()
    fetch_state.reset()
    monkeypatch.delenv("ADMIN_CODE", raising=False)
    monkeypatch.setattr(requests, "get", FakeNet(_handler).get)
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


def _titles(container) -> list[str]:
    """卡片标题(去掉 🔴/🆕 徽章和链接:徽章随访问基线变化,不属于输出本身)。"""
    out = []
    for m in container.markdown:
        if "**[" in m.value:
            out.append(m.value.split("**[", 1)[1].split("](", 1)[0])
    return sorted(out)


def desk_snapshot() -> dict:
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(digest_push.APP), default_timeout=60)
    at.secrets["ADMIN_CODE"] = ""
    for k, v in DESK_QP.items():
        at.query_params[k] = v
    at.run()
    assert not at.exception, at.exception
    lanes = [m for m in at.sidebar.multiselect if m.label == "来源类型"]
    return {
        "title": at.title[0].value,
        "tabs": [t.label for t in at.tabs],
        "cards_by_tab": {t.label: _titles(t) for t in at.tabs},
        "sources": at.session_state["sources"],
        "lane_options": list(lanes[0].options) if lanes else None,
    }


def test_p2_5_desk_output_unchanged():
    got = desk_snapshot()
    assert sum(len(v) for v in got["cards_by_tab"].values()) > 10     # 归类真的分进了多个 tab
    assert got == json.loads(SNAPSHOT.read_text(encoding="utf-8"))
