"""离线假网络:替换 requests.get,按 URL 返回固定 RSS,并记录每次真实调用。"""

import email.utils
from collections import Counter
from datetime import datetime, timedelta, timezone
from threading import Lock
from xml.sax.saxutils import escape

import requests


class Resp:
    def __init__(self, content: bytes, status: int = 200):
        self.content, self.status_code = content, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error")


def rss(entries: list[tuple[str, str, float]]) -> bytes:
    """entries: (标题, 链接, 几小时前)。"""
    now = datetime.now(timezone.utc)
    items = "".join(
        f"<item><title>{escape(t)}</title><link>{escape(link)}</link>"
        f"<pubDate>{email.utils.format_datetime(now - timedelta(hours=ago))}</pubDate></item>"
        for t, link, ago in entries)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>f</title>{items}</channel></rss>'.encode()


class FakeNet:
    """handler(url, headers) -> Resp(或抛异常);calls 统计每个 URL 被真实请求的次数。"""

    def __init__(self, handler=None):
        self.handler = handler or self._default
        self.calls: Counter = Counter()
        self._lock = Lock()

    @staticmethod
    def _default(url, headers):
        return Resp(rss([(f"China Europe trade story {url}", f"https://pub.example/{abs(hash(url))}", 1)]))

    def get(self, url, headers=None, timeout=None, **_kw):
        with self._lock:
            self.calls[url] += 1
        return self.handler(url, headers or {})

    @property
    def total(self) -> int:
        return sum(self.calls.values())


def src(n, **kw) -> dict:
    return {"name": f"S{n}", "type": "rss", "value": f"https://feed.example/{n}", "lane": "wires",
            "lang": "en", "filter": "none", "enabled": True, **kw}
