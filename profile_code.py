"""个人监控配置码 —— URL 编码(encode/decode)。

个人配置(勾选的条线、自定义关键词、关注实体、背景快讯开关)只活在
URL 配置码/书签/下载备份里,绝不写入仓库(公私边界见 DESIGN.md)。
格式: "p4." + base64url(zlib(紧凑 JSON)),版本前缀在压缩层外,
解码器不解压即可路由版本;旧书签在未来版本下永远可读。

紧凑 JSON 键(p4):
  v   schema 版本(冗余自校验)
  d   条线 id 列表           bg  背景快讯层开关(主流+通讯社)
  kw  自定义关键词 ≤12        ent 关注实体 ≤20

旧版 "p3." 码(2026-12-25 前)多两个键:r 区域档、s 专线信源类型。
解码时自动迁移到新条线体系(规则见 _migrate_p3),并给出提示。
"""

from __future__ import annotations

import base64
import json
import zlib

SCHEMA_VERSION = 4
PREFIX = f"p{SCHEMA_VERSION}."
LEGACY_PREFIX = "p3."               # 三层筛选流时代的码:只解不编,解码时迁移

MAX_KEYWORDS = 12
MAX_ENTITIES = 20
MAX_DECOMPRESSED = 64 * 1024        # zlib 炸弹护栏
MAX_TERM_LEN = 80                   # 单个关键词/实体长度护栏

# 旧版区域档(仅 p3 码迁移用)。2026-12-25 起区域层取消:中欧、中美改为条线。
REGIONS = {"cn", "cn-eu", "cn-us", "cn-de", "cn-fr", "cn-hk"}
REGION_NAMES = {"cn": "中国国内", "cn-eu": "中欧", "cn-us": "中美",
                "cn-de": "中德", "cn-fr": "中法", "cn-hk": "香港"}
# 旧区域 → 新条线(方案 A「叠加」,2026-12-25 用户选定):国际区域加对应国际条线,国内档不加
REGION_TO_BEAT = {"cn-eu": "china-eu", "cn-de": "china-eu", "cn-fr": "china-eu",
                  "cn-us": "china-us", "cn": None, "cn-hk": None}
INTL_BEAT_NAMES = {"china-eu": "中欧", "china-us": "中美"}

# 条线 id 从第一天冻结;UI 显示名可改,id 不可改(改名会撕掉所有旧配置码)
DOMAINS = {
    # P0
    "macro", "central-bank", "trade-tariff", "export-control",
    "semiconductor", "ai", "nev", "battery", "solar",
    "health", "education", "shipping-logistics", "diplomacy",
    # P0 补充(2026-08-08 用户点名:金融/财政;消费→互联网)
    "finance-markets", "fiscal", "platforms",
    # P2 恢复(2026-12-25:消费撤销并入互联网的别名;地产由预留转正)
    "consumer", "real-estate",
    # P2 新增(2026-12-25):中欧、中美由"区域"改为条线;源 = 注册表对应区域的源
    "china-eu", "china-us",
    # P1 预留
    "commodities", "defense", "climate", "oil-power",
}

SOURCE_TYPES = {"gov", "wechat-mirror", "industry", "thinktank"}

# 条线的历史沿革:旧配置码里的 id → 新 id;None = 已移除。
# 解码时静默换新并给出人话提示,绝不因死 id 整码作废。
ALIASES: dict[str, str | None] = {
    "espionage": None,          # 间谍线 2026-08-08 按用户裁定移除
    # consumer→platforms(2026-08-08 并入互联网)已于 2026-12-25 撤销:消费恢复为独立条线
}

# 压缩层内的短 token(仅为码长服务;对外 API 始终用完整 id)。
# token 一经发布同样冻结 —— 改它等于撕掉旧配置码。
_REGION_TOKENS = {"cn": "c", "cn-eu": "e", "cn-us": "u",
                  "cn-de": "d", "cn-fr": "f", "cn-hk": "h"}
_DOMAIN_TOKENS = {
    "macro": "ma", "central-bank": "cb", "trade-tariff": "tt",
    "export-control": "ec", "semiconductor": "se", "ai": "ai",
    "nev": "nv", "battery": "ba", "solar": "so", "health": "he",
    "education": "ed", "consumer": "co", "shipping-logistics": "sl",
    "diplomacy": "di", "finance-markets": "fm", "fiscal": "fs", "real-estate": "re",
    "commodities": "cm", "defense": "df", "platforms": "pl",
    "climate": "cl", "oil-power": "op",
    "china-eu": "eu", "china-us": "us",
}
_TYPE_TOKENS = {"gov": "g", "wechat-mirror": "w", "industry": "i", "thinktank": "t"}
_REGION_BACK = {v: k for k, v in _REGION_TOKENS.items()}
_DOMAIN_BACK = {v: k for k, v in _DOMAIN_TOKENS.items()}
_TYPE_BACK = {v: k for k, v in _TYPE_TOKENS.items()}


def _clean_terms(raw, cap: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for t in raw if isinstance(raw, list) else []:
        if not isinstance(t, str):
            continue
        t = t.strip()[:MAX_TERM_LEN]
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
        if len(out) >= cap:
            break
    return out


def encode(cfg: dict) -> str:
    """配置 dict → "p4.xxx" 配置码。入参键同 decode 返回;缺省键省略以缩短码长。
    regions / source_types 即使传入也不编码(新体系已无这两层)。"""
    compact: dict = {"v": SCHEMA_VERSION}
    if cfg.get("domains"):
        compact["d"] = sorted(_DOMAIN_TOKENS[d] for d in set(cfg["domains"]) & DOMAINS)
    if not cfg.get("background", True):
        compact["bg"] = 0               # 只有关掉背景层才占字节(默认开)
    kw = _clean_terms(cfg.get("keywords", []), MAX_KEYWORDS)
    ent = _clean_terms(cfg.get("entities", []), MAX_ENTITIES)
    if kw:
        compact["kw"] = kw
    if ent:
        compact["ent"] = ent
    raw = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode()
    packed = base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode().rstrip("=")
    return PREFIX + packed


def _unpack(payload: str) -> dict | None:
    try:
        packed = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        raw = zlib.decompressobj().decompress(packed, MAX_DECOMPRESSED)
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _domains(obj: dict, warnings: list[str]) -> list[str]:
    """短 token → 完整 id(同时接受完整 id,便于手写/调试);走别名表,死 id 带提示去掉。"""
    domains: list[str] = []
    for d in obj.get("d", []):
        if not isinstance(d, str):
            continue
        d = _DOMAIN_BACK.get(d, d)
        if d in ALIASES:
            new = ALIASES[d]
            if new is None:
                warnings.append(f"条线「{d}」已从系统中移除,已自动去掉。")
            else:
                warnings.append(f"条线「{d}」已并入「{new}」,已自动更新。")
                if new not in domains:
                    domains.append(new)
            continue
        if d not in DOMAINS:
            warnings.append(f"条线「{d}」不存在,已忽略。")
            continue
        if d not in domains:
            domains.append(d)
    return domains


def _migrate_p3(obj: dict, domains: list[str], warnings: list[str]) -> list[str]:
    """旧 p3 码的区域/口径 → 新体系(方案 A「叠加」):
    原条线全保留;cn-eu/cn-de/cn-fr 加「中欧」,cn-us 加「中美」,cn/cn-hk 不加;
    旧码没选区域(= 旧版看全部区域)则中欧、中美都加。口径一律丢弃(新体系全开)。"""
    regions = [_REGION_BACK.get(r, r) for r in obj.get("r", []) if isinstance(r, str)]
    regions = [r for r in regions if r in REGIONS]
    added = (["china-eu", "china-us"] if not regions
             else [REGION_TO_BEAT[r] for r in regions if REGION_TO_BEAT[r]])
    out = list(domains)
    for b in added:
        if b not in out:
            out.append(b)
    changes: list[str] = []
    if regions:
        for r in regions:
            beat = REGION_TO_BEAT[r]
            changes.append(f"区域「{REGION_NAMES[r]}」→ " + (f"条线「{INTL_BEAT_NAMES[beat]}」" if beat else "已是默认范围"))
    else:
        changes.append("原配置未限定区域 → 加上「中欧」「中美」两条线")
    if obj.get("s"):
        changes.append("口径不再在配置里选,已全部打开(页面内可按口径筛选)")
    warnings.insert(0, "此链接来自旧版条线体系,配置已按新条线自动转换:" + ";".join(dict.fromkeys(changes)) + "。")
    return out


def decode(code: str) -> tuple[dict | None, list[str]]:
    """"p4.xxx"(或旧版 "p3.xxx")→ (配置 dict, 提示列表)。任何解不开的情况返回
    (None, [原因]),调用方落回选条线页,绝不抛异常、绝不崩页面。"""
    warnings: list[str] = []
    code = (code or "").strip()
    if "." not in code or not code.startswith("p"):
        return None, ["配置码格式不对(应以 p4. 开头)。请粘贴完整链接或重新选条线。"]
    ver, _, payload = code.partition(".")
    if f"{ver}." not in (PREFIX, LEGACY_PREFIX):
        return None, [f"配置码版本 {ver} 不受当前应用支持。请重新选一次条线(旧配置无法自动迁移)。"]
    obj = _unpack(payload)
    if obj is None:
        return None, ["配置码无法解析(可能被截断或篡改)。请粘贴完整链接或重新选条线。"]

    domains = _domains(obj, warnings)
    if f"{ver}." == LEGACY_PREFIX:
        domains = _migrate_p3(obj, domains, warnings)
    cfg = {
        "domains": domains,
        "background": bool(obj.get("bg", 1)),
        "keywords": _clean_terms(obj.get("kw", []), MAX_KEYWORDS),
        "entities": _clean_terms(obj.get("ent", []), MAX_ENTITIES),
    }
    return cfg, warnings
