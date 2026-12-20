"""源抓取的进程内共享状态:失败负缓存 + 每个 URL 的上次成功时间。

为什么单独成模块:Streamlit 每次 rerun 都把主脚本从头执行一遍,主脚本里的
模块级变量随之重置、也不跨会话共享;被 import 的模块只加载一次,状态才真正全站共享
(与 gnews_decoder / stale_guard 的缓存同理)。

为什么要负缓存:st.cache_data 不缓存异常,而同一 URL 的并发调用者按锁排队 ——
不记失败的话,每个等待者都会把同一个超时重新等一遍。
"""

from __future__ import annotations

import threading
import time

FAIL_TTL = 60.0          # 失败记 60 秒:够挡住并发重试,又不会把一次超时锁死 10 分钟

_lock = threading.Lock()
_failed: dict[str, tuple[float, str]] = {}   # url -> (失败时刻, 错误文案)
_fetched_at: dict[str, float] = {}           # url -> 上次成功时刻


class FetchFailed(Exception):
    """抓取失败;str() 即健康面板显示的错误文案。"""


def now() -> float:
    return time.monotonic()


def check_recent_failure(url: str) -> None:
    """该 URL 在 FAIL_TTL 内失败过 → 直接抛 FetchFailed,不再发请求。"""
    with _lock:
        rec = _failed.get(url)
        if rec is None:
            return
        if now() - rec[0] < FAIL_TTL:
            raise FetchFailed(rec[1])
        del _failed[url]


def record_failure(url: str, msg: str) -> None:
    with _lock:
        _failed[url] = (now(), msg)


def record_success(url: str) -> None:
    with _lock:
        _failed.pop(url, None)
        _fetched_at[url] = now()


def seconds_since_success(url: str) -> float | None:
    with _lock:
        t = _fetched_at.get(url)
    return None if t is None else now() - t


def clear_failures() -> None:
    """忘掉所有失败记录(早报脚本等网络就绪后的整体重试用)。"""
    with _lock:
        _failed.clear()


def reset() -> None:
    """清空全部状态(测试用)。"""
    with _lock:
        _failed.clear()
        _fetched_at.clear()
