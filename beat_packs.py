"""🎯 选条线 —— 记者自助定制(一步:两级条线多选;关键词/实体/背景快讯在高级选项)。

数据资产:
  source_registry.json  源注册表(region × source_type × domains 三维打标)
  packs.json            条线词表模块,按一级分组(group)与显示顺序排列(id 冻结,见 profile_code.DOMAINS)

原则(DESIGN.md):
  - 个人配置只活在 URL 配置码里(profile_code.encode),零落盘、零 PR、零维护者;
  - 选条线页(首页 / ?setup=1)不触发任何抓取;
  - 供给徽章诚实:某条线没有专线源,就明说"兜底",不假装。
"""

from __future__ import annotations

import json
from pathlib import Path

import streamlit as st

import i18n
import profile_code

REPO_DIR = Path(__file__).resolve().parent

# 专线四类 vs 背景层(主流+通讯社,总开关)——依据:实测 97% 的主流/通讯社源是泛源。
# 定制时不再选口径(默认全开,页面内按口径筛);resolve 仍接受 source_types 以便测试直接传配置
SPECIALIST_TYPES = ("gov", "wechat-mirror", "industry", "thinktank")

# 国际条线(2026-12-25 由区域改为条线):源 = 注册表里这些区域的全部启用源(中德/中法并入中欧)
INTL_BEATS = {"china-eu": {"cn-eu", "cn-de", "cn-fr"}, "china-us": {"cn-us"}}
# 其余条线默认的源范围:国内(香港一直算在国内档里)+ 跨区域
DOMESTIC_REGIONS = {"cn", "cn-hk", "cross"}


def _is_general(src: dict) -> bool:
    """泛源 = 主流/通讯社里打了 general 的综合流(归背景层,不算任何条线的专线)。"""
    return "general" in src.get("domains", []) and src["source_type"] in ("mainstream", "wires")


# 注册表 source_type → 应用现有 lane(必须落在 LANE_LABELS 里,
# 否则条目抓到了、归类了、就是不显示且不报错 —— 已知陷阱)
_TYPE_TO_LANE = {"gov": "gov", "wires": "wires", "thinktank": "thinktank",
                 "industry": "industry", "wechat-mirror": "cn-media"}


@st.cache_data(ttl=600)
def _load_json(path: str, mtime: float) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_registry() -> dict:
    p = REPO_DIR / "source_registry.json"
    return _load_json(str(p), p.stat().st_mtime)


def load_packs() -> dict:
    p = REPO_DIR / "packs.json"
    return _load_json(str(p), p.stat().st_mtime)


def _lane_for(src: dict) -> str:
    if src["source_type"] == "mainstream":
        return {"de": "de-media", "fr": "fr-media", "zh": "cn-media"}.get(src["lang"], "wires")
    return _TYPE_TO_LANE.get(src["source_type"], "custom")


def resolve(cfg: dict) -> tuple[list[dict], list[dict], dict]:
    """配置 → (应用源列表, 原始词表模块列表, 统计)。纯选择逻辑,不做规范化
    (词表规范化 _ntl 由主脚本在换词表时执行)。"""
    registry, packs = load_registry(), load_packs()
    domains = set(cfg.get("domains", []))
    intl = {r for b in domains & set(INTL_BEATS) for r in INTL_BEATS[b]}
    plain = domains - set(INTL_BEATS)
    types = set(cfg.get("source_types", [])) & set(SPECIALIST_TYPES) or set(SPECIALIST_TYPES)
    # 普通条线取国内 + 跨区域;背景层:跨区域始终在,选了普通条线加国内,选了国际条线加对应区域
    in_scope = lambda s: s["region"] in DOMESTIC_REGIONS                       # noqa: E731
    bg_scope = lambda s: (s["region"] in intl                                  # noqa: E731
                          or (in_scope(s) if plain else s["region"] == "cross"))

    specialist: list[dict] = []
    background: list[dict] = []
    for s in registry["sources"]:
        if not s.get("enabled", True):
            continue
        doms = set(s.get("domains", []))
        is_general = _is_general(s)
        typed = s["source_type"] in types or s["source_type"] in ("mainstream", "wires")
        if not is_general and typed and (
                (in_scope(s) and doms & plain)          # 领域专线(含主流/通讯社的领域分版面)
                or s["region"] in intl):                # 国际条线:该区域的全部非泛源
            specialist.append(s)
            continue
        if cfg.get("background", True) and is_general and bg_scope(s):
            background.append(s)

    seen: set[str] = set()
    sources: list[dict] = []
    for s in specialist + background:
        if s["value"] in seen:
            continue
        seen.add(s["value"])
        entry = {"name": s["name"], "type": s["type"], "value": s["value"],
                 "lane": _lane_for(s), "lang": s.get("lang", "en"),
                 "filter": s.get("filter", "none"), "enabled": True,
                 "stype": s["source_type"]}  # 口径(tab 内二级筛选用)
        if s["type"] == "gnews" and s.get("gnews_locale"):
            entry["gnews_locale"] = s["gnews_locale"]
        if s in specialist and s["region"] in intl:  # 国际条线专线源:闸门见主脚本 intl_gate
            entry["intl"] = next(b for b in sorted(domains & set(INTL_BEATS))
                                 if s["region"] in INTL_BEATS[b])
        for k in ("outlet", "fallback"):            # 源级媒体名 / 备用地址(见 fetch_one)
            if s.get(k):
                entry[k] = s[k]
        sources.append(entry)

    by_id = {p["id"]: p for p in packs["packs"]}
    cats_raw: list[dict] = []
    if cfg.get("keywords") or cfg.get("entities"):
        cats_raw.append({"id": "watch", "emoji": "🎯", "zh": "我的关注", "en": "My Watchlist",
                        "kw": cfg.get("keywords", []), "entities": cfg.get("entities", [])})
    chosen = set(cfg.get("domains", []))
    for p in packs["packs"]:                    # 按两级条线表的顺序出 tab(而非配置码里的 token 序)
        if p["id"] in chosen:
            cats_raw.append({"id": p["id"], "emoji": p["emoji"], "zh": p["zh"],
                             "en": p.get("en", p["id"]), "kw": p["kw"],
                             "entities": p.get("entities", []),
                             # 中美/中欧的强弱闸门:包内三类词 + 顶层公共部分(中国一方的词、屏蔽词)
                             **({"gate": {**p["gate"], **packs.get("intl_gate", {})}}
                                if p.get("gate") else {})})

    stats = {"specialist": len(specialist), "background": len(background),
             "total": len(sources)}
    return sources, cats_raw, stats


def domain_supply() -> dict[str, int]:
    """每条线的专线源数(供徽章;背景泛源不计,诚实原则):
    普通条线数国内 + 跨区域,国际条线数对应区域的非泛源 —— 与 resolve 的专线口径一致。"""
    registry = load_registry()
    counts: dict[str, int] = {}
    for s in registry["sources"]:
        if not s.get("enabled", True) or _is_general(s):
            continue
        for beat, regs in INTL_BEATS.items():
            if s["region"] in regs:
                counts[beat] = counts.get(beat, 0) + 1
        if s["region"] not in DOMESTIC_REGIONS:
            continue
        for d in s.get("domains", []):
            counts[d] = counts.get(d, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# 定制页(?setup=1)
# ---------------------------------------------------------------------------

def _group_of(packs: dict) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for p in packs["packs"]:
        groups.setdefault(p.get("group", "其他"), []).append(p)
    return groups


def _apply_prefill(pf: dict, packs: dict) -> None:
    """把一份配置写进各控件的 session key(必须在控件实例化之前调用)。"""
    doms = set(pf.get("domains", []))
    for gname, plist in _group_of(packs).items():
        st.session_state[f"bp_dom_{gname}"] = [p["id"] for p in plist if p["id"] in doms]
    st.session_state["bp_bg"] = bool(pf.get("background", True))
    st.session_state["bp_kw"] = ", ".join(pf.get("keywords", []))
    st.session_state["bp_ent"] = ", ".join(pf.get("entities", []))
    st.session_state["bp_init"] = True


def _ensure(key: str, value) -> None:
    if key not in st.session_state:
        st.session_state[key] = value


def _terms(text: str | None) -> list[str]:
    return [t.strip() for t in (text or "").replace("，", ",").split(",") if t.strip()]


def render_setup(prefill: dict | None = None, notices: list[str] | None = None,
                 code: str | None = None, error: str | None = None) -> None:
    """选条线页(首页 / ?setup=1)。一步:两级条线多选;高级选项收关键词、关注实体、背景快讯。
    code = 带配置码进入时的原码(给"返回我的监控"链接);error = 配置码解不开时的原因。"""
    packs = load_packs()
    groups = _group_of(packs)
    en = i18n.is_en()
    ls = i18n.lang_suffix()
    st.title(i18n.t("setup_title"))
    st.caption(i18n.t("setup_caption"))
    if code:
        st.markdown(i18n.t("back_to_mine", code=code, ls=ls))
    i18n.render_toggle()
    if error:
        st.error(error)
    for n in notices or []:
        st.info(n)

    # 首次进入:带码则预填当前配置,否则给默认值
    if "bp_init" not in st.session_state:
        _apply_prefill(prefill or {}, packs)

    supply = domain_supply()
    chosen: list[str] = []
    for gname, plist in groups.items():
        ids = [p["id"] for p in plist]
        names = {p["id"]: i18n.cat_label(p) for p in plist}
        emoji = {p["id"]: p.get("emoji", "") for p in plist}

        def _label(d, names=names, emoji=emoji):
            n = supply.get(d, 0)
            return f"{emoji[d]} {names[d]} ({n if n else i18n.t('fallback_badge')})"

        _ensure(f"bp_dom_{gname}", [])
        sel = st.pills(i18n.GROUP_EN.get(gname, gname) if en else gname,   # 一级只是分组标题
                       options=ids, selection_mode="multi",
                       format_func=_label, key=f"bp_dom_{gname}")
        chosen.extend(sel or [])
    if any(supply.get(d, 0) == 0 for d in chosen):
        st.caption(i18n.t("fallback_note"))

    with st.expander(i18n.t("advanced")):
        background = st.toggle(i18n.t("bg_toggle"), key="bp_bg", help=i18n.t("bg_help"))
        kw_in = st.text_input(i18n.t("kw_label"), key="bp_kw", placeholder=i18n.t("kw_ph"))
        ent_in = st.text_input(i18n.t("ent_label"), key="bp_ent", placeholder=i18n.t("ent_ph"))

    cfg = {
        "domains": chosen,
        "background": bool(background),
        "keywords": _terms(kw_in),
        "entities": _terms(ent_in),
    }

    st.divider()
    if not chosen:
        st.warning(i18n.t("need_beat"))
    else:
        _, _, stats = resolve(cfg)
        new_code = profile_code.encode(cfg)
        st.markdown(i18n.t("your_config", b=len(chosen), sp=stats["specialist"], bg=stats["background"]))
        st.markdown(i18n.t("open_monitor", code=new_code, ls=ls))
        st.caption(i18n.t("bookmark_hint"))
        with st.expander(i18n.t("code_expander")):
            st.code(f"?profile={new_code}", language=None)
            st.download_button(i18n.t("backup_btn"), json.dumps(cfg, ensure_ascii=False, indent=2),
                               file_name="my_beats.profile.json")
            st.caption(i18n.t("modify_hint"))
    st.caption(i18n.t("desk_link", ls=ls))
