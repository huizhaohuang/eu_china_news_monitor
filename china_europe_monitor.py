"""
News Monitor —— 中欧起家、现服务整个多条线 desk 的新闻监测台
============================================================
一套部署,几种入口:

  不带参数         选条线页(两级条线多选,零抓取),生成个人监控页链接。?setup=1 同此页。
  ?profile=p4.xxx  个人监控页。配置全在 URL 里(≤600 字符),加书签即保存、
                   发链接即分享,服务端零落盘(公私边界见 README)。旧版 p3 码自动迁移。
  ?desk=cn-eu      原中欧默认监测台:71 源 / 9 个主题 tab,行为被黄金基线与
                   默认台快照测试锁死(tests/test_baseline.py、tests/test_desk_snapshot.py)。
  ?lang=en         英文 UI(只翻界面,不动新闻内容)。

数据资产(均在仓库,与本文件解耦)
--------------------------------
  sources.json          默认台源清单(首次运行由 DEFAULT_SOURCES 播种,之后侧栏管理)
  source_registry.json  定制系统源注册表:415 源 × 区域 × 口径 × 条线三维打标
  packs.json            16 个条线词表包(+ 记者画像预设)
  source_library.json   领域扩展库(访谈式配置的候选目录)

管线(抓取 → 展示)
------------------
  并发抓取(每源独立超时,单源挂起不阻塞整体)
    → 原始响应按 URL 全站共享 10 分钟(_fetch_raw),以下各步按档案各算各的
    → 相关性闸门(欧洲流须提中国 / 中方流须提欧洲)
    → 归类打分(kw=1 / 实体=3,标题×2,≥2 入类;多标签)
    → 链接归一去重 → gnews 跳转链解码(大陆可直达,gnews_decoder)
    → 陈年新闻防御(识破 Google 给旧文盖的新时间戳,stale_guard)
    → 三级同题聚类:词集 Jaccard → idf 加权跨媒体 → 灰带 LLM 裁决(event_merge)
    → 低质媒体降权(DEMOTED_OUTLETS:不当代表、不计独立报道数)

同级模块:beat_packs(筛选流) profile_code(配置码) i18n(双语)
         feedback(反馈) events_monitor(活动雷达,当前隐藏)

Run:  streamlit run china_europe_monitor.py
Test: python -m pytest tests/          (SKIP_E2E=1 跳过联网 e2e,CI 即此)
Deps: pip install -r requirements.txt
"""

from __future__ import annotations

import concurrent.futures as cf
import email.utils
import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, quote_plus, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import feedparser
import requests
import streamlit as st

import events_monitor  # 📅 活动 tab(独立模块,不与新闻逻辑耦合)
import fetch_state  # 源抓取的跨会话状态(主脚本每次 rerun 重置,必须放外部模块)
import feedback  # 📮 首页反馈渠道(送外部 sink,密钥走 st.secrets)
import i18n  # 🌐 UI 双语(只翻界面文案;默认中文,?lang=en 切英文)

BERLIN = ZoneInfo("Europe/Berlin")
CONFIG_PATH = Path(__file__).with_name("sources.json")
STATE_PATH = Path(__file__).with_name("monitor_state.json")
GNEWS_BASE = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
# 非英语 site:/关键词查询在英文区返回 0 条(法语、中文均实测),
# gnews 源用 "gnews_locale" 字段选区;zh 区是大陆媒体监测的唯一可靠通道
GNEWS_LOCALES = {
    "en": "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en",
    "de": "https://news.google.com/rss/search?q={q}&hl=de&gl=DE&ceid=DE:de",
    "fr": "https://news.google.com/rss/search?q={q}&hl=fr&gl=FR&ceid=FR:fr",
    "zh": "https://news.google.com/rss/search?q={q}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
}
UA = {"User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36")}
READER_UA = {"User-Agent": "ChinaEUMonitor/1.0 (RSS reader; private research use)"}
FETCH_TIMEOUT = (6, 12)          # (connect, read) seconds per feed
RAW_TTL = 600                    # 原始响应按 URL 全站共享的秒数;上线后按侧栏请求计数器调整
# 注册表+默认台在所有时间窗下合计最多 538 个不同 URL,600 装得下、不会互相挤掉;
# 平均每条要超过约 333KB 才会到 200MB
RAW_MAX_ENTRIES = 600
REFRESH_COOLDOWN = 300           # 每个会话两次手动刷新的最短间隔(秒)
REFRESH_MIN_AGE = 300            # 全站 5 分钟内刚抓过的 URL,手动刷新不重抓(防多人轮流刷新)
MAX_WORKERS = 12
PER_SOURCE_CAP = 80              # max items kept per source per fetch

# ---------------------------------------------------------------------------
# 1. 默认台源配置 —— 首次运行播种 sources.json,此后完全由侧边栏管理
#    (定制系统的 415 源在 source_registry.json,不走这里)
#    lane: de-media | eu-brussels | wires | cn-media | industry | gov | thinktank | custom
#    filter: china(欧洲综合流,须提到中国) | europe(中方宽流,须提到欧洲) | none(已自带限定)
# ---------------------------------------------------------------------------

# 口径标签(p3 模式 tab 内二级筛选;顺序即显示顺序)
STYPE_LABELS = {
    "gov": "🏛️ 官方", "mainstream": "📰 主流媒体", "industry": "🏭 垂类媒体",
    "wechat-mirror": "📱 公众号镜像", "wires": "🌐 通讯社", "thinktank": "🎓 智库",
}

LANE_LABELS = {
    "de-media": "🇩🇪 德国媒体",
    "fr-media": "🇫🇷 法国媒体",
    "eu-brussels": "🇪🇺 欧盟/布鲁塞尔",
    "wires": "🌍 国际媒体/通讯社",
    "cn-media": "🇨🇳 中方媒体",
    "industry": "🏭 行业垂直",
    "gov": "🏛️ 政府/官方",
    "thinktank": "🎓 智库",
    "custom": "⭐ 自定义",
}

DEFAULT_SOURCES = [
    # --- 德国媒体 ---
    {"name": "Handelsblatt · Schlagzeilen", "type": "rss", "value": "https://feeds.cms.handelsblatt.com/schlagzeilen", "lane": "de-media", "lang": "de", "filter": "china", "enabled": True},
    {"name": "Handelsblatt · Politik", "type": "rss", "value": "https://feeds.cms.handelsblatt.com/politik", "lane": "de-media", "lang": "de", "filter": "china", "enabled": True},
    {"name": "Handelsblatt · Unternehmen", "type": "rss", "value": "https://feeds.cms.handelsblatt.com/unternehmen", "lane": "de-media", "lang": "de", "filter": "china", "enabled": True},
    {"name": "FAZ · Wirtschaft", "type": "rss", "value": "https://www.faz.net/rss/aktuell/wirtschaft/", "lane": "de-media", "lang": "de", "filter": "china", "enabled": True},
    {"name": "FAZ · Politik", "type": "rss", "value": "https://www.faz.net/rss/aktuell/politik/", "lane": "de-media", "lang": "de", "filter": "china", "enabled": True},
    {"name": "Spiegel · International (EN)", "type": "rss", "value": "https://www.spiegel.de/international/index.rss", "lane": "de-media", "lang": "en", "filter": "china", "enabled": True},
    {"name": "Spiegel · Wirtschaft", "type": "rss", "value": "https://www.spiegel.de/wirtschaft/index.rss", "lane": "de-media", "lang": "de", "filter": "china", "enabled": False},
    {"name": "SZ · Wirtschaft", "type": "rss", "value": "https://rss.sueddeutsche.de/rss/Wirtschaft", "lane": "de-media", "lang": "de", "filter": "china", "enabled": True},
    {"name": "Die Zeit · Wirtschaft", "type": "rss", "value": "https://newsfeed.zeit.de/wirtschaft/index", "lane": "de-media", "lang": "de", "filter": "china", "enabled": False},
    {"name": "WiWo · Unternehmen", "type": "rss", "value": "https://www.wiwo.de/contentexport/feed/rss/unternehmen", "lane": "de-media", "lang": "de", "filter": "china", "enabled": False},
    {"name": "Tagesschau · Wirtschaft", "type": "rss", "value": "https://www.tagesschau.de/wirtschaft/index~rss2.xml", "lane": "de-media", "lang": "de", "filter": "china", "enabled": True},
    {"name": "n-tv · Wirtschaft", "type": "rss", "value": "https://www.n-tv.de/wirtschaft/rss", "lane": "de-media", "lang": "de", "filter": "china", "enabled": False},
    {"name": "DW · Business (EN)", "type": "rss", "value": "https://rss.dw.com/xml/rss-en-bus", "lane": "de-media", "lang": "en", "filter": "china", "enabled": True},
    {"name": "DW · Asia (EN)", "type": "rss", "value": "https://rss.dw.com/rdf/rss-en-asia", "lane": "de-media", "lang": "en", "filter": "china", "enabled": True},
    {"name": "DW · 中文", "type": "rss", "value": "https://rss.dw.com/xml/rss-chi-all", "lane": "de-media", "lang": "zh", "filter": "china", "enabled": False},
    {"name": "China.Table (Table.Briefings)", "type": "gnews", "value": "site:table.media (China OR Peking) when:2d", "lane": "de-media", "lang": "de", "filter": "none", "enabled": True},
    # --- 法国媒体 (合作者条线;法语 gnews 源需 gnews_locale=fr) ---
    {"name": "Le Monde · International", "type": "rss", "value": "https://www.lemonde.fr/international/rss_full.xml", "lane": "fr-media", "lang": "fr", "filter": "china", "enabled": True},
    {"name": "Le Monde · Économie", "type": "rss", "value": "https://www.lemonde.fr/economie/rss_full.xml", "lane": "fr-media", "lang": "fr", "filter": "china", "enabled": True},
    {"name": "Le Figaro · Économie", "type": "rss", "value": "https://www.lefigaro.fr/rss/figaro_economie.xml", "lane": "fr-media", "lang": "fr", "filter": "china", "enabled": True},
    {"name": "Le Figaro · International", "type": "rss", "value": "https://www.lefigaro.fr/rss/figaro_international.xml", "lane": "fr-media", "lang": "fr", "filter": "china", "enabled": False},
    {"name": "France 24 (EN)", "type": "rss", "value": "https://www.france24.com/en/rss", "lane": "fr-media", "lang": "en", "filter": "china", "enabled": True},
    {"name": "France 24 (FR)", "type": "rss", "value": "https://www.france24.com/fr/rss", "lane": "fr-media", "lang": "fr", "filter": "china", "enabled": False},
    {"name": "RFI (EN)", "type": "rss", "value": "https://www.rfi.fr/en/rss", "lane": "fr-media", "lang": "en", "filter": "china", "enabled": True},
    {"name": "RFI · 中文", "type": "rss", "value": "https://www.rfi.fr/cn/rss", "lane": "fr-media", "lang": "zh", "filter": "china", "enabled": True},
    {"name": "Les Echos · Chine", "type": "gnews", "value": "site:lesechos.fr (Chine OR chinois OR Pékin) when:2d", "lane": "fr-media", "lang": "fr", "filter": "none", "gnews_locale": "fr", "enabled": True},
    {"name": "La Tribune · Chine", "type": "gnews", "value": "site:latribune.fr (Chine OR chinois) when:2d", "lane": "fr-media", "lang": "fr", "filter": "none", "gnews_locale": "fr", "enabled": True},
    {"name": "L'Usine Nouvelle · Chine", "type": "gnews", "value": "site:usinenouvelle.com (Chine OR chinois) when:7d", "lane": "fr-media", "lang": "fr", "filter": "none", "gnews_locale": "fr", "enabled": True},
    {"name": "兜底 · China×France (全网)", "type": "gnews", "value": "(China OR Chinese) (France OR Paris OR Macron) when:1d", "lane": "fr-media", "lang": "en", "filter": "china", "enabled": True},
    # --- 欧盟 / 布鲁塞尔 ---
    {"name": "Politico Europe · China", "type": "gnews", "value": "site:politico.eu (China OR Chinese OR Beijing) when:2d", "lane": "eu-brussels", "lang": "en", "filter": "none", "enabled": True},
    {"name": "Euractiv · China", "type": "gnews", "value": "site:euractiv.com (China OR Chinese OR Beijing) when:2d", "lane": "eu-brussels", "lang": "en", "filter": "none", "enabled": True},
    {"name": "EUobserver", "type": "rss", "value": "https://euobserver.com/rss", "lane": "eu-brussels", "lang": "en", "filter": "china", "enabled": True},
    {"name": "EU Commission · Press corner", "type": "rss", "value": "https://ec.europa.eu/commission/presscorner/api/rss?language=en", "lane": "gov", "lang": "en", "filter": "china", "enabled": True},
    {"name": "DG TRADE · 贸易与经济安全", "type": "rss", "value": "https://policy.trade.ec.europa.eu/node/2/rss_en", "lane": "gov", "lang": "en", "filter": "china", "enabled": True},
    {"name": "European Parliament · Press", "type": "rss", "value": "https://www.europarl.europa.eu/rss/doc/press-releases/en.xml", "lane": "gov", "lang": "en", "filter": "china", "enabled": True},
    {"name": "Council of the EU (via GNews)", "type": "gnews", "value": "site:consilium.europa.eu (China OR Chinese) when:2d", "lane": "gov", "lang": "en", "filter": "none", "enabled": True},
    {"name": "EEAS (via GNews)", "type": "gnews", "value": "site:eeas.europa.eu (China OR Chinese) when:7d", "lane": "gov", "lang": "en", "filter": "none", "enabled": False},
    # --- 国际媒体 / 通讯社 (无公开 RSS → Google News) ---
    # 注:gnews 按正文匹配查询词,标题可能与中国无关 → 加 china 闸门(gnews 无摘要,即标题闸门)
    {"name": "Reuters · China×Europe", "type": "gnews", "value": "site:reuters.com (China OR Chinese) (EU OR Europe OR Germany OR Brussels) when:1d", "lane": "wires", "lang": "en", "filter": "china", "enabled": True},
    {"name": "Bloomberg · China×Europe", "type": "gnews", "value": "site:bloomberg.com (China OR Chinese) (EU OR Europe OR Germany OR Brussels) when:1d", "lane": "wires", "lang": "en", "filter": "china", "enabled": True},
    {"name": "Financial Times · China×Europe", "type": "gnews", "value": "site:ft.com (China OR Chinese) (EU OR Europe OR Germany OR Brussels) when:1d", "lane": "wires", "lang": "en", "filter": "china", "enabled": True},
    {"name": "WSJ · China×Europe", "type": "gnews", "value": "site:wsj.com (China) (EU OR Germany OR Europe) when:1d", "lane": "wires", "lang": "en", "filter": "china", "enabled": True},
    {"name": "Nikkei Asia · China×Europe", "type": "gnews", "value": "site:asia.nikkei.com (China OR Chinese) (Europe OR EU OR Germany OR Netherlands) when:2d", "lane": "wires", "lang": "en", "filter": "china", "enabled": True},
    {"name": "兜底 · China×Germany (全网)", "type": "gnews", "value": "(China OR Chinese) (Germany OR Berlin OR Bundestag OR Merz) when:1d", "lane": "wires", "lang": "en", "filter": "china", "enabled": True},
    {"name": "兜底 · China×EU (全网)", "type": "gnews", "value": '(China OR Chinese) ("European Union" OR Brussels OR "European Commission") when:1d', "lane": "wires", "lang": "en", "filter": "china", "enabled": True},
    # --- 中方媒体 ---
    {"name": "SCMP · China Diplomacy", "type": "rss", "value": "https://www.scmp.com/rss/318199/feed", "lane": "cn-media", "lang": "en", "filter": "europe", "enabled": True},
    {"name": "SCMP · China Economy", "type": "rss", "value": "https://www.scmp.com/rss/318421/feed", "lane": "cn-media", "lang": "en", "filter": "europe", "enabled": True},
    {"name": "SCMP · Tech", "type": "rss", "value": "https://www.scmp.com/rss/36/feed", "lane": "cn-media", "lang": "en", "filter": "europe", "enabled": True},
    {"name": "Caixin Global (via GNews)", "type": "gnews", "value": "site:caixinglobal.com when:2d", "lane": "cn-media", "lang": "en", "filter": "none", "enabled": True},
    {"name": "Yicai Global (via GNews)", "type": "gnews", "value": "site:yicaiglobal.com when:2d", "lane": "cn-media", "lang": "en", "filter": "none", "enabled": True},
    # 官媒查询很宽(体育/文化通稿也会命中欧洲地名)→ 加 europe 闸门收紧到中欧交叉
    {"name": "Global Times · Europe", "type": "gnews", "value": "site:globaltimes.cn (Europe OR EU OR Germany OR Brussels) when:1d", "lane": "cn-media", "lang": "en", "filter": "europe", "enabled": True},
    {"name": "Xinhua EN · Europe", "type": "gnews", "value": "site:english.news.cn (China OR Chinese) (Europe OR EU OR Germany) when:1d", "lane": "cn-media", "lang": "en", "filter": "europe", "enabled": True},
    {"name": "MOFCOM / 外交部 公告", "type": "gnews", "value": "(site:english.mofcom.gov.cn OR site:mfa.gov.cn) when:7d", "lane": "gov", "lang": "en", "filter": "none", "enabled": True},
    {"name": "Sixth Tone", "type": "rss", "value": "https://www.sixthtone.com/rss", "lane": "cn-media", "lang": "en", "filter": "europe", "enabled": False},
    # 微信公众号直通(Wechat2RSS 私有实例):w2r:<加密id>,主机走 st.secrets["W2R_HOST"]
    # 玉渊谭天=央媒背景谈判信号号,中欧/中美经贸节点常独家吹风;低频高信号
    {"name": "玉渊谭天(公众号)", "type": "rss", "value": "w2r:7325bee8dfef429733bca59a16964a2742cde106", "lane": "cn-media", "lang": "zh", "filter": "none", "enabled": True},
    # 2026-10-21 用户转向半导体/人形机器人线:四个产业公众号进默认台(用户裁定)
    {"name": "半导体行业观察(公众号)", "type": "rss", "value": "w2r:4544b0de32b25dfc1057d34fde08f02505a4db89", "lane": "industry", "lang": "zh", "filter": "none", "enabled": True},
    {"name": "集微网(公众号)", "type": "rss", "value": "w2r:0b3f10c359e4c799f2c9ce0024ae66b321ec8f5b", "lane": "industry", "lang": "zh", "filter": "none", "enabled": True},
    {"name": "半导体封测(公众号)", "type": "rss", "value": "w2r:9680d3ed0d5d7da833e6e17a3776e81c7bfa00c2", "lane": "industry", "lang": "zh", "filter": "none", "enabled": True},
    {"name": "高工人形机器人(公众号)", "type": "rss", "value": "w2r:49062a97ec81be1ad066e1052c4f58819d06af83", "lane": "industry", "lang": "zh", "filter": "none", "enabled": True},
    # --- 行业垂直 ---
    {"name": "CnEVPost", "type": "rss", "value": "https://cnevpost.com/feed/", "lane": "industry", "lang": "en", "filter": "none", "enabled": True},
    {"name": "electrive (EN)", "type": "rss", "value": "https://www.electrive.com/feed/", "lane": "industry", "lang": "en", "filter": "china", "enabled": True},
    {"name": "electrive.net (DE)", "type": "rss", "value": "https://www.electrive.net/feed/", "lane": "industry", "lang": "de", "filter": "china", "enabled": False},
    {"name": "Automobilwoche", "type": "rss", "value": "https://www.automobilwoche.de/arc/outboundfeeds/rss/?outputType=xml", "lane": "industry", "lang": "de", "filter": "china", "enabled": True},
    {"name": "pv magazine Global", "type": "rss", "value": "https://www.pv-magazine.com/feed/", "lane": "industry", "lang": "en", "filter": "china", "enabled": True},
    {"name": "CarNewsChina", "type": "rss", "value": "https://carnewschina.com/feed/", "lane": "industry", "lang": "en", "filter": "europe", "enabled": False},
    {"name": "Electrek · China", "type": "rss", "value": "https://electrek.co/guides/china/feed/", "lane": "industry", "lang": "en", "filter": "europe", "enabled": False},
    {"name": "芯片 · 中欧半导体 (全网)", "type": "gnews", "value": '(China) (ASML OR semiconductor OR chips OR "export controls") (Europe OR Netherlands OR EU OR Germany) when:1d', "lane": "industry", "lang": "en", "filter": "none", "enabled": True},
    {"name": "电池 · 中企在欧 (全网)", "type": "gnews", "value": '(CATL OR BYD OR Gotion OR "battery plant" OR gigafactory) (Europe OR Germany OR Hungary OR EU) when:2d', "lane": "industry", "lang": "en", "filter": "none", "enabled": True},
    # --- 德国政府 ---
    {"name": "Bundesregierung · Presse", "type": "rss", "value": "https://www.bundesregierung.de/service/rss/breg-de/1151244/feed.xml", "lane": "gov", "lang": "de", "filter": "china", "enabled": True},
    {"name": "Auswärtiges Amt · Press (EN)", "type": "rss", "value": "https://www.auswaertiges-amt.de/static/includes/rss_en/RSS_Pressemitteilungen_Reden.xml", "lane": "gov", "lang": "en", "filter": "china", "enabled": True},
    {"name": "BMWE · Presse", "type": "rss", "value": "https://www.bundeswirtschaftsministerium.de/SiteGlobals/BMWI/Functions/RSSFeed/DE/RSSFeed-Pressemitteilung.xml", "lane": "gov", "lang": "de", "filter": "china", "enabled": True},
    {"name": "BMWE · Außenwirtschaft", "type": "rss", "value": "https://www.bundeswirtschaftsministerium.de/SiteGlobals/BMWI/Functions/RSSFeed/DE/RSSFeed-Aussenwirtschaft.xml", "lane": "gov", "lang": "de", "filter": "china", "enabled": True},
    # --- 智库 ---
    {"name": "MERICS", "type": "rss", "value": "https://merics.org/en/rss", "lane": "thinktank", "lang": "en", "filter": "none", "enabled": True},
    {"name": "Bruegel", "type": "rss", "value": "https://www.bruegel.org/rss.xml", "lane": "thinktank", "lang": "en", "filter": "china", "enabled": True},
    {"name": "Rhodium Group", "type": "rss", "value": "https://rhg.com/feed/", "lane": "thinktank", "lang": "en", "filter": "china", "enabled": True},
    {"name": "ECFR", "type": "rss", "value": "https://ecfr.eu/feed/", "lane": "thinktank", "lang": "en", "filter": "china", "enabled": False},
    {"name": "SWP Berlin (EN)", "type": "rss", "value": "https://www.swp-berlin.org/en/SWPPublications.xml", "lane": "thinktank", "lang": "en", "filter": "china", "enabled": False},
    {"name": "CER", "type": "rss", "value": "https://www.cer.eu/rss.xml", "lane": "thinktank", "lang": "en", "filter": "china", "enabled": False},
]

# v2 版 sources.json 里的自动种子条目(升级时静默丢弃,新版默认源已覆盖同等功能)
_V2_SEED_VALUES = {
    "https://feeds.cms.handelsblatt.com/schlagzeilen",
    "https://feeds.cms.handelsblatt.com/unternehmen",
    "https://feeds.cms.handelsblatt.com/politik",
    "https://rss.dw.com/rdf/rss-en-bus",
    "https://rss.dw.com/rdf/rss-en-asia",
    "site:reuters.com (China OR Chinese) (Europe OR EU OR Germany OR German) when:1d",
    "site:bloomberg.com (China OR Chinese) (Europe OR EU OR Germany OR German) when:1d",
}


def load_sources() -> list[dict]:
    sources = None
    if CONFIG_PATH.exists():
        try:
            sources = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            # 解析失败不静默覆盖用户配置:先备份损坏文件再重建默认
            try:
                CONFIG_PATH.rename(CONFIG_PATH.with_suffix(".json.bak"))
            except OSError:
                pass
            sources = None
    if PROFILE is not None:
        # 档案配置绝不走 v2 迁移/默认种子:手写档案缺 lane 是常态,
        # 迁移逻辑会把整份精选信源换成 71 个默认源(评审确认的 high bug)。
        # 缺字段仅在内存补默认值,不回写文件。
        sources = sources or []
        for s in sources:
            s.setdefault("lane", "custom")
            s.setdefault("enabled", True)
            s.setdefault("filter", "none")
            s.setdefault("lang", "en")
        return sources
    if sources is None:
        save_sources(DEFAULT_SOURCES)
        return json.loads(json.dumps(DEFAULT_SOURCES))
    # v2 -> v3 迁移:老格式条目没有 lane 字段(仅默认档案)
    if any("lane" not in s for s in sources):
        default_values = {s["value"] for s in DEFAULT_SOURCES}
        migrated = json.loads(json.dumps(DEFAULT_SOURCES))
        for s in sources:
            if "lane" in s or s.get("value") in _V2_SEED_VALUES or s.get("value") in default_values:
                continue  # v2 种子条目或与新默认重复 → 由新默认源接管
            migrated.append({
                "name": s.get("name", "未命名"), "type": s.get("type", "rss"),
                "value": s.get("value", ""), "lane": "custom", "lang": "en",
                "filter": "china" if s.get("keyword_filter", True) else "none",
                "enabled": s.get("enabled", True),
            })
        save_sources(migrated)
        return migrated
    return sources


def save_sources(sources: list[dict]) -> None:
    if EPHEMERAL_CONFIG:
        return  # p3 配置码模式:个人的源增删只活在会话里,绝不写共享文件
    CONFIG_PATH.write_text(
        json.dumps(sources, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# 2. 默认台归类体系(9 类,四语关键词+实体表)与优先级规则
#    (条线包的词表在 packs.json;二者结构相同,经同一套 _nt 规范化)
#    匹配在规范化文本上进行:小写、标点转空格、首尾补空格,
#    因此短词可用 " ev " 形式做词边界保护。
#    计分:关键词命中=1、实体命中=3,标题命中权重×2;总分≥2 归入该类。
# ---------------------------------------------------------------------------

CATEGORIES = [
    dict(id="china-eu-politics", emoji="🏛️", zh="中欧政治外交", en="EU-China Politics",
         kw=["eu-china", "china-eu", "sino-european", "summit", "state visit", "diplomat", "ambassador",
             "foreign minister", "foreign policy", "embassy", "taiwan", "one china", "tibet", "dalai lama",
             "uyghur", "xinjiang", "hong kong", "human rights", "forced labour", "forced labor", "ukraine",
             "russia", "peace plan", "no-limits", "dual-use", "sanction", "de-risking", "derisking",
             "decoupling", "systemic rival", "economic coercion", "lithuania", "european parliament",
             "european commission", "european council", "eeas", "nato", " g7 ", " g20 ", "belt and road",
             "global gateway", "strategic autonomy", "united front", "confucius institute", "interference",
             "disinformation", "reciprocity", " 16+1 ", " 17+1 ", "investment agreement", "wolf warrior",
             "visa-free", "munich security conference",
             "gipfel", "staatsbesuch", "botschafter", "außenminister", "außenpolitik", "botschaft",
             "uigur", "hongkong", "menschenrechte", "zwangsarbeit", "russland", "friedensplan", "sanktion",
             "entkopplung", "risikominderung", "systemrival", "seidenstraße", "einflussnahme",
             "desinformation", "europaparlament", "europäisches parlament", "eu-kommission",
             "europäischer rat", "chinapolitik", "china-politik", "konfuzius-institut", "gegenseitigkeit",
             "investitionsabkommen", "münchner sicherheitskonferenz", "visafrei"],
         entities=["xi jinping", " xi ", "li qiang", "wang yi", "fu cong", "lin jian", "mao ning",
                   "von der leyen", "kallas", "antonio costa", "antónio costa", "rutte", "orban", "orbán",
                   "macron", " ccp ", " cpc ", "politburo", "merics", " ecfr ", "bruegel", "rhodium group"]),
    dict(id="germany-china", emoji="🇩🇪", zh="德中关系", en="Germany-China",
         kw=["germany", "german", "berlin", "bundestag", "chancellor", "chancellery", "sino-german",
             "german-chinese", "mittelstand", "china strategy", "government consultations",
             "port of hamburg", "hamburg", "duisburg", "german intelligence",
             "bundesregierung", "bundeskanzler", "kanzler", "kanzleramt", "bundesrat", "auswärtiges amt",
             "außenministerium", "wirtschaftsministerium", "verteidigungsministerium", "china-strategie",
             "chinastrategie", "chinareise", "china-reise", "regierungskonsultationen",
             "deutsche wirtschaft", "deutsche unternehmen", "deutsche industrie", "deutsche autobauer",
             "hamburger hafen", "koalition", " cdu ", " csu ", " spd ", " afd ", "grüne", " linke ",
             "verfassungsschutz", "umfrage", "asien-pazifik-ausschuss", "deutsch-chinesisch"],
         entities=[" merz ", "friedrich merz", "wadephul", "klingbeil", "katherina reiche", "steinmeier",
                   "pistorius", "scholz", " vw ", "volkswagen", " audi ", "porsche", " bmw ", "mercedes",
                   "basf", "siemens", "bosch", " zf ", "continental", "schaeffler", "thyssenkrupp",
                   "infineon", "kuka", "cosco", "hhla", " bdi ", " dihk ", " vda ", "bundeswehr"]),
    dict(id="france-china", emoji="🇫🇷", zh="法中关系", en="France-China",
         kw=[" france", " french", " français", " francais", " franco ", "franco-chinese",
             "franco-chinois", "sino-french", "sino-français", " paris", " élysée", " elysee",
             "quai d'orsay", "frankreich", "französisch", "对法", "法中", "中法", "法国", "巴黎",
             "马克龙", "爱丽舍"],
         entities=["macron", "barrot", "lecornu", "airbus", " lvmh ", "kering", "hermès", " hermes",
                   "l'oréal", "l'oreal", "renault", "michelin", "danone", "sanofi", " edf ",
                   "framatome", "orano", "alstom", "veolia", "carrefour", " accor", "thales",
                   "safran", "dassault", " ariane", "cognac", "bordeaux", "armagnac", " cma cgm",
                   "totalenergies", "schneider electric", "stmicro", "soitec", "空客", "达索",
                   "米其林", "赛诺菲", "家乐福"]),
    dict(id="trade-defence", emoji="⚖️", zh="贸易防御与经济安全", en="Trade Defence",
         kw=["tariff", "anti-subsidy", "antisubsidy", "anti-dumping", "antidumping", "countervailing",
             "trade defence", "trade defense", "trade war", "trade dispute", "trade talks", "trade barrier",
             "dumping", "overcapacity", "subsidy", "subsidies", "state aid", "export control",
             "export restriction", "export ban", "export licence", "export license", "import ban",
             "rare earth", "gallium", "germanium", "graphite", "antimony", "critical raw material",
             "critical minerals", "foreign subsidies regulation", "investment screening", "fdi screening",
             "golden power", " wto ", "market access", "anti-coercion", "de minimis", "customs",
             "minimum price", "price undertaking", "price commitment", "provisional duties",
             "definitive duties", "quota", "retaliat", "economic security", "supply chain",
             "brandy", "cognac", "market economy status", "safeguard",
             "zoll", "zölle", "strafzoll", "strafzölle", "ausgleichszoll", "antisubvention",
             "anti-subvention", "subvention", "handelskrieg", "handelsstreit", "handelskonflikt",
             "handelsgespräche", "handelsbarriere", "überkapazität", "exportkontroll", "ausfuhrkontroll",
             "exportbeschränkung", "ausfuhrverbot", "exportverbot", "exportstopp", "einfuhrverbot",
             "seltene erden", "seltenerd", "graphit", "antimon", "kritische rohstoffe",
             "drittstaatliche subventionen", "investitionsprüfung", "investitionskontrolle",
             "außenwirtschaftsgesetz", "welthandelsorganisation", "marktzugang", "vergeltung",
             "mindestpreis", "preisverpflichtung", "kontingent", "wirtschaftssicherheit", "lieferkette",
             "beihilfe", "schweinefleisch", "milchprodukte", "weinbrand"],
         entities=["sefcovic", "šefčovič", "weyand", "dg trade", "mofcom", "wang wentao", "he lifeng",
                   "cccme", "eurofer", " crrc ", " temu ", " shein", "eu chamber", "eskelund"]),
    dict(id="autos-ev", emoji="🚗", zh="汽车与电池", en="Autos, EVs & Batteries",
         kw=["electric vehicle", "electric car", " ev ", " evs ", "ev maker", "ev tariff", "ev plant",
             "battery", "batteries", "battery cell", "gigafactory", "cathode", "anode", " lfp ",
             "solid-state", "plug-in", "phev", "hybrid", "automaker", "carmaker", "car maker",
             "automotive", "auto industry", "car industry", "price war", "charging", "car plant",
             "autonomous driving", "self-driving", "robotaxi", "new energy vehicle", "car sales",
             "ev sales", "registrations", "szeged", "debrecen",
             "elektroauto", " e-auto", "elektrofahrzeug", "elektromobilität", " e-mobilität", "autobauer",
             "autohersteller", "automobil", "autoindustrie", "autozulieferer", "zulieferer", "batterie",
             "batteriezelle", "batteriefabrik", "gigafabrik", "feststoffbatterie", "plug-in-hybrid",
             "preiskrieg", "ladeinfrastruktur", "ladesäule", "verbrenner", "neuzulassungen",
             "autonomes fahren", "autogipfel", " pkw "],
         entities=[" byd ", " catl ", " nio ", "xpeng", "geely", " chery", " saic ", "mg motor", "leapmotor",
                   "great wall", " gwm ", "zeekr", "lynk", "polestar", "volvo", "denza", "dongfeng",
                   "changan", "hongqi", "gotion", "svolt", "eve energy", " calb ", "farasis", "northvolt",
                   "tesla", "stellantis", "renault", " vw ", "volkswagen", " audi ", "porsche", " bmw ",
                   "mercedes", "opel", " vda ", " acea ", " kba "]),
    dict(id="energy-solar", emoji="☀️", zh="能源与光伏", en="Energy & Solar",
         kw=["solar", "photovoltaic", "polysilicon", "wafer", "inverter", "wind turbine", "wind farm",
             "wind power", "offshore wind", "onshore wind", "hydrogen", "electrolyser", "electrolyzer",
             "heat pump", "power grid", "electricity grid", "grid operator", "energy storage",
             "battery storage", "renewable", "clean tech", "cleantech", "green tech", "energy transition",
             "nuclear", "cbam", "carbon border",
             "photovoltaik", "solarmodul", "solarzelle", "solarindustrie", "solarhersteller",
             "polysilizium", "wechselrichter", "windkraft", "windrad", "windturbine", "windpark",
             "offshore-wind", "wasserstoff", "elektrolyseur", "wärmepumpe", "stromnetz", "netzbetreiber",
             "energiespeicher", "erneuerbare", "energiewende", "atomkraft", "co2-grenzausgleich",
             "klimatechnologie"],
         entities=["longi", "jinko", " trina", "ja solar", "tongwei", "sungrow", " deye ", "goldwind",
                   "mingyang", "ming yang", "envision", "meyer burger", "solarwatt", "sma solar",
                   "siemens energy", "siemens gamesa", "vestas", "orsted", "ørsted", "nordex",
                   "state grid", " cgn ", "solarpower europe", "windeurope", "bundesnetzagentur"]),
    # 2026-10-21 用户转半导体/人形机器人线:改名「半导体+机器人」(id 不变,p3 码/packs 兼容),
    # 补中文词(此前 55 词全英文,中文公众号 67 条仅 3 条入类)。AI 词保留,AI 稿仍归此类。
    # 避开会误中英文单词的缩写:nand(Ferdinand)、dram(drama)、eda 不收。
    dict(id="tech-ai-chips", emoji="🤖", zh="半导体+机器人", en="Semiconductors + Robotics",
         kw=["semiconductor", "chip", "chips act", "foundry", "lithography", " euv", "artificial intelligence",
             " ai ", "ai act", "ai model", "large language model", " llm ", " gpu ", "computing power",
             "data center", "data centre", " 5g ", " 6g ", "telecom", "network equipment", "cybersecurity",
             "data protection", "data transfer", "cloud", "quantum", "surveillance", "facial recognition",
             "spyware", "social media", "robotics", "humanoid", "drone",
             "halbleiter", "chiphersteller", "chipfabrik", "chipindustrie", "lithografie", "lithographie",
             "künstliche intelligenz", " ki ", "cybersicherheit", "datenschutz", "datentransfer",
             "überwachung", "gesichtserkennung", "mobilfunk", "netzausrüster", "rechenzentrum", "quanten",
             "robotik", "humanoide", "drohne", "tiktok-verbot", "spionagesoftware", "digitalpolitik",
             "芯片", "半导体", "晶圆", "封测", "先进封装", "光刻", "刻蚀", "制程", "存储器", "hbm",
             "算力", "大模型", "人工智能", "机器人", "具身智能", "人形", "灵巧手"],
         entities=["huawei", " zte ", "asml", "zeiss", "trumpf", "tsmc", " smic ", "nvidia", "infineon",
                   "aixtron", "nexperia", "wingtech", "tiktok", "bytedance", "deepseek", "alibaba",
                   "tencent", "baidu", "xiaomi", " dji ", "hikvision", "dahua", "unitree",
                   "deutsche telekom", "vodafone", "ericsson", "nokia", " bsi ", " sap ",
                   "英伟达", "台积电", "中芯国际", "华为", "海思", "长江存储", "长鑫", "三星电子", "海力士",
                   "美光", "阿斯麦", "宇树", "优必选", "智元", "特斯拉擎天柱", "optimus"]),
    # 国防与战略原材料:军工/国防/航空航天 + 稀土等战略物资(SCMP 核心领域)。
    # 原「安全与间谍」并入取消:间谍案仍由 germany-china 关键词(verfassungsschutz 等)
    # 和 BREAKING_KEYWORDS(spionage/razzia/festnahme…)覆盖,不会漏报,只是不再单列 tab。
    dict(id="defence-materials", emoji="🛡️", zh="国防与战略原材料", en="Defence & Strategic Materials",
         kw=["defence", "defense", "military", "armed forces", "arms export", "arms industry",
             "armament", "weapons", "ammunition", "artillery", "missile", "air defence",
             "air defense", "fighter jet", "warship", "frigate", "submarine", "dual-use",
             "aerospace", "space industry", "space station", "satellite", " rocket", "launcher",
             "hypersonic", "military drone", "war game", "military exercise", "naval",
             "rüstung", "verteidigung", "bundeswehr", "militär", "waffen", "munition", " panzer",
             "kampfjet", "fregatte", "u-boot", "raumfahrt", "luftfahrt", "satellit", "rakete",
             "wehrtechnik", "streitkräfte", "militärübung",
             "défense", "militaire", "armement", "spatial", "porte-avions",
             "军工", "国防", "军演", "航母", "航天", "卫星", "导弹",
             "rare earth", "seltene erden", "seltenerd", "terres rares", "稀土",
             "critical raw material", "critical minerals", "kritische rohstoffe",
             "strategic materials", "matériaux critiques", "gallium", "germanium", "graphite",
             "graphit", "antimony", "antimon", "tungsten", "wolfram", "lithium", "cobalt",
             "kobalt", "nickel", "magnesium", " titan ", "titanium", "neodym", "permanent magnet",
             "dauermagnet", "magnet export", "magnet supply", "stockpile", "bevorratung",
             "versorgungssicherheit", "supply security", " mining", " mine ", "bergbau",
             "refining", "raffinerie", "smelter", "关键矿产", "战略物资"],
         entities=["rheinmetall", "hensoldt", " knds ", "krauss-maffei", "diehl", " mbda ",
                   " tkms ", "thyssenkrupp marine", "naval group", "thales", "dassault", "safran",
                   "leonardo", " saab ", "arianegroup", " ariane", " esa ", " dlr ",
                   "isar aerospace", " ohb ", "lynas", "mp materials", "vacuumschmelze",
                   "neo performance", "umicore", " casc ", " casic ", " avic ", "norinco",
                   "comac", " pla ", "people's liberation army", "中国商飞"]),
    # china-macro 是兜底类:仅当条目未命中任何其他类时才归入(避免宏观词污染主题 tab)
    dict(id="china-macro", emoji="📊", zh="中国宏观(参考)", en="China Macro",
         kw=[" gdp ", "growth target", "economic growth", "stimulus", "deflation", "consumer prices",
             " cpi ", "producer prices", "property market", "property crisis", "real estate",
             "local government debt", "trade surplus", "export growth", "exports rose", "exports fell",
             "yuan", "renminbi", " rmb ", "five-year plan", "third plenum", "national people's congress",
             "two sessions", "youth unemployment", "retail sales", " pmi ", "involution",
             "common prosperity", "capital flight", " fdi ",
             "wachstum", "wirtschaftswachstum", "konjunktur", "konjunkturpaket", "verbraucherpreise",
             "immobilienkrise", "immobilienmarkt", "handelsüberschuss", "handelsbilanz",
             "exportüberschuss", "fünfjahresplan", "volkskongress", "jugendarbeitslosigkeit",
             "binnennachfrage", "chinas wirtschaft", "chinesische wirtschaft", "kapitalflucht"],
         entities=[" pboc ", "pan gongsheng", " ndrc ", "evergrande", "country garden", "vanke",
                   " imf ", " iwf "]),
]

# 摘要导出时的主分类顺序:具体压倒宽泛
SPECIFICITY = ["defence-materials", "trade-defence", "autos-ev", "tech-ai-chips",
               "energy-solar", "germany-china", "france-china", "china-eu-politics",
               "china-macro"]
CAT_BY_ID = {c["id"]: c for c in CATEGORIES}

# --- 突发/优先信号 ---
BREAKING_KEYWORDS = [
    "sanction", "tariff", " raid", "arrest", "detained", "spy", "espionage", "export ban",
    "export control", "export restriction", "import ban", "entity list", "blacklist",
    "unreliable entity", "state visit", "summit", "anti-subsidy", "anti-dumping", "countervailing",
    "investigation launched", "launches investigation", "opens investigation", "launches probe",
    "opens probe", "probe into", "blocked", "blocks", "vetoed", "veto", "banned", " ban ", " bans ",
    "expel", "summon", "retaliat", "seiz", "suspend", "halt", "cyberattack", "hacked",
    "indict", "charged with", "convict", "provisional duties", "definitive duties",
    "minimum import price", "wto complaint", "files complaint",
    "razzia", "festnahme", "festgenommen", "verhaftet", "spionage", "spion", "staatsbesuch",
    "sanktion", "strafzoll", "strafzölle", "ausfuhrverbot", "exportverbot", "exportstopp",
    "einfuhrverbot", "exportkontroll", "gipfel", "untersagt", "blockiert", "verboten",
    "einbestellt", "ausgewiesen", "vergeltung", "beschlagnahmt", "gestoppt", "ermittlungen",
    "anklage", "angeklagt", "verurteilt", "durchsuchung", "cyberangriff", "hackerangriff",
    "eilmeldung", "spionageverdacht", "übernahme untersagt",
]

_EU_CTX = [" europ", " eu ", " germany", " german ", " germans ", " deutschland", " berlin",
           " brussels", " brüssel", " france", " french", " paris", " frankreich"]
_CN_CTX = [" china", " chines", " peking", " beijing", " sino", " chine", " chinois", " pékin",
           "中国", "北京", "中方"]
# (实体, 语境词表) —— 实体+语境同现即标记优先;语境为 None 表示实体单独出现即优先
PRIORITY_PAIRS = [
    ("xi jinping", _EU_CTX), ("li qiang", _EU_CTX), ("wang yi", _EU_CTX),
    ("he lifeng", _EU_CTX), ("wang wentao", _EU_CTX),
    ("fu cong", None), ("nexperia", None),
    (" merz ", _CN_CTX), ("wadephul", _CN_CTX), ("klingbeil", _CN_CTX), ("steinmeier", _CN_CTX),
    ("von der leyen", _CN_CTX), ("sefcovic", _CN_CTX), ("šefčovič", _CN_CTX), ("kallas", _CN_CTX),
    ("antonio costa", _CN_CTX), ("antónio costa", _CN_CTX), ("orban", _CN_CTX), ("orbán", _CN_CTX),
    ("generalbundesanwalt", _CN_CTX), ("bundesanwaltschaft", _CN_CTX),
    ("macron", _CN_CTX), ("barrot", _CN_CTX), ("airbus", _CN_CTX), ("cognac", _CN_CTX),
    (" cosco", [" hamburg", " germany", " deutschland", " europ", " hafen"]),
    (" catl ", [" hungary", " ungarn", " debrecen", " erfurt", " thuringia", " thüringen",
                " germany", " europ", " eu "]),
    (" byd ", [" hungary", " ungarn", " szeged", " germany", " deutschland", " europ", " eu ",
               " tariff", " zoll", " plant", " factory", " werk"]),
]

# --- 相关性闸门 ---
# 词首空格 = 词首边界保护(否则 "chines"⊂machines、"sino"⊂casino、"chery"⊂archery)
# china: 欧洲综合流必须提到中国相关词才保留
CHINA_GATE = [
    " china", " chines", " sino", " peking", " beijing", " hongkong", " hong kong", " taiwan",
    " taipei", " tibet", " xinjiang", " uigur", " uyghur", " macau", " macao", "volksrepublik",
    " südchines", " ostchines",  # südchinesisches Meer 等德语复合词
    " xi jinping", " li qiang", " wang yi", " mofcom",
    " byd ", " catl ", " nio ", " xpeng", " geely", " chery", " saic ", " mg motor", " leapmotor",
    " great wall motor", " gwm ", " zeekr", " denza", " dongfeng", " changan", " hongqi",
    " gotion", " svolt", " eve energy", " calb ", " farasis",
    " huawei", " zte ", " xiaomi", " alibaba", " tencent", " baidu", " bytedance", " tiktok",
    " deepseek", " temu ", " shein", " dji ", " hikvision", " dahua", " unitree", " smic ",
    " wingtech", " nexperia", " lenovo", " cosco", " longi", " jinko", " trina", " ja solar",
    " tongwei", " sungrow", " deye ", " goldwind", " mingyang", " zpmc", " crrc ", " cccme",
    " seltene erden", " rare earth", " konfuzius", " confucius",
    # 法语(Le Monde/Figaro/France24-FR 等法语综合流的中国闸门)
    " chine", " chinois", " pékin", " pekin", " taïwan", " ouïghour", " hongkongais",
    # 中文(RFI 中文、DW 中文等中文综合流)
    "中国", "中方", "中共", "北京", "中欧", "中德", "中法", "台湾", "台海", "香港", "新疆",
    "华为", "比亚迪", "宁德时代", "稀土", "习近平",
]
# europe: 中方宽流必须提到欧洲相关词才保留
EUROPE_GATE = [
    " europ", " eu ", " germany", " german ", " germans ", " deutschland", " berlin", " brussels",
    " brüssel", " france", " french", " paris", " netherlands", " dutch", " hague", " italy",
    " italian", " spain", " spanish", " madrid", " poland", " polish ", " warsaw", " hungary",
    " hungarian", " budapest", " szeged", " debrecen", " britain", " british", " uk ", " london",
    " lithuania", " latvia", " estonia", " czech", " slovak", " belgium", " austria", " swiss",
    " switzerland", " sweden", " swedish", " denmark", " danish", " norway", " finland", " finnish",
    " greece", " greek", " portugal", " ireland", " romania", " bulgaria", " serbia", " nato ",
    " ecb ",
    " asml", " airbus", " volkswagen", " vw ", " bmw ", " mercedes", " porsche", " audi ", " basf",
    " siemens", " bosch", " stellantis", " renault", " volvo", " polestar", " northvolt",
    " meyer burger", " vestas", " nordex", " ericsson", " nokia", " maersk",
    " von der leyen", " macron", " merz ", " orban", " orbán", " kallas", " sefcovic", " šefčovič",
    " starmer", " tusk ",
    # 中文(中方中文源的欧洲闸门)
    "欧盟", "欧洲", "德国", "法国", "英国", "意大利", "西班牙", "波兰", "匈牙利", "荷兰",
    "布鲁塞尔", "柏林", "巴黎", "冯德莱恩", "马克龙", "默茨", "北约", "空客", "大众", "宝马",
    "奔驰", "阿斯麦",
]

def _nt(term: str) -> str:
    """词表项经过与 _norm 相同的清洗(小写、标点/连字符转空格),
    并保留显式写出的首尾空格(词边界保护,如 " ev "、" 16+1 ")。
    否则 "16+1"、"national people's congress" 这类含符号的词永远匹配不上正文。"""
    lead = " " if term.startswith(" ") else ""
    trail = " " if term.endswith(" ") else ""
    core = " ".join(re.sub(r"[^\w\s]", " ", term.lower()).split())
    return lead + core + trail


def _ntl(terms: list[str]) -> list[str]:
    return [_nt(t) for t in terms]


for _c in CATEGORIES:
    _c["kw"] = _ntl(_c["kw"])
    _c["entities"] = _ntl(_c["entities"])
BREAKING_KEYWORDS = _ntl(BREAKING_KEYWORDS)
CHINA_GATE = _ntl(CHINA_GATE)
EUROPE_GATE = _ntl(EUROPE_GATE)
PRIORITY_PAIRS = [(_nt(e), _ntl(c) if c else None) for e, c in PRIORITY_PAIRS]

# 垃圾稿黑名单:市场研究 PR 通稿等(命中即丢,保守收录以免误伤真新闻)
TITLE_BLOCKLIST = ["market analysis", "market report", "market size", "market forecast",
                   "market research", "market outlook", "fifa world cup"]

# ---------------------------------------------------------------------------
# 个性化机制(两条路,都在此段):
#   A. ?profile=p3.xxx —— 三层筛选流生成的配置码,零落盘(现主力,见 apply_packs_config)
#   B. ?profile=名字   —— 目录档案 profiles/<名字>/(历史机制,该目录未启用)
# 不带参数 = 默认档案(原中欧台,行为零变化)。
# 注:两个 apply_* 都改模块级全局。**这是安全的**——Streamlit 每次 rerun 会把本
# 脚本从头执行一遍,全局随之重置(已实测:p3 会话之后的默认会话不受污染)。
# 但该安全性依赖"词表字面量在会被重跑的主脚本里":若日后把词表移入 import 的
# 模块加载,必须同时改成显式传参,否则会变成真正的跨会话串档 bug。
# taxonomy.json 全部字段可选:categories/specificity/breaking_keywords/priority_pairs
# 为整体替换,*_extra 为追加(闸门与黑名单只增不减,保守防漏)。
# ---------------------------------------------------------------------------

PROFILES_DIR = Path(__file__).with_name("profiles")
PROFILE: str | None = None          # 当前档案名;None = 默认
TAXONOMY_FP = "default"             # 进 fetch_all 缓存键,防跨档案词表串味
EPHEMERAL_CONFIG = False            # p3 配置码模式:个人配置只活在 URL,所有写盘旁路


def list_profiles() -> list[str]:
    if not PROFILES_DIR.is_dir():
        return []
    return sorted(p.name for p in PROFILES_DIR.iterdir()
                  if p.is_dir() and (p / "sources.json").exists())


def apply_profile(name: str) -> tuple[bool, str]:
    """切换到指定档案:重定向配置/状态路径,加载并规范化自定义词表。

    必须在任何抓取/归类调用之前执行。返回 (ok, 消息)。
    """
    global PROFILE, CONFIG_PATH, STATE_PATH, TAXONOMY_FP
    global CATEGORIES, SPECIFICITY, CAT_BY_ID, BREAKING_KEYWORDS, PRIORITY_PAIRS
    global CHINA_GATE, EUROPE_GATE, TITLE_BLOCKLIST

    # 档案名即路径片段,必须严格白名单(防 ?profile=../../ 路径穿越)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name or ""):
        return False, f"档案名不合法: {name!r}(只允许小写字母/数字/连字符)"
    pdir = PROFILES_DIR / name
    if not (pdir / "sources.json").exists():
        return False, f"档案不存在: {name}(可用: {', '.join(list_profiles()) or '无'})"

    PROFILE = name
    CONFIG_PATH = pdir / "sources.json"
    STATE_PATH = pdir / "monitor_state.json"
    TAXONOMY_FP = f"{name}:none"

    tax_path = pdir / "taxonomy.json"
    if not tax_path.exists():
        return True, f"档案 {name}: 专属信源 + 默认词表"
    import hashlib as _hl
    raw = ""
    try:
        raw = tax_path.read_text(encoding="utf-8")
        tax = json.loads(raw)
        # 先全部解析进局部变量,完整成功后才提交到全局——
        # 否则坏词表会"半套生效"却报告已回退(评审确认)
        n_cats, n_cbi, n_spec = CATEGORIES, CAT_BY_ID, SPECIFICITY
        if cats := tax.get("categories"):
            n_cats = [dict(id=c["id"], emoji=c.get("emoji", "📌"),
                           zh=c.get("zh", c["id"]), en=c.get("en", c["id"]),
                           kw=_ntl(c.get("kw", [])), entities=_ntl(c.get("entities", [])))
                      for c in cats]
            n_cbi = {c["id"]: c for c in n_cats}
            n_spec = [s for s in tax.get("specificity", []) if s in n_cbi]
            n_spec += [c["id"] for c in n_cats if c["id"] not in n_spec]  # 兜底补全
        n_break = _ntl(tax["breaking_keywords"]) if tax.get("breaking_keywords") else BREAKING_KEYWORDS
        if pp := tax.get("priority_pairs"):
            n_pairs = [(_nt(e), _ntl(c) if c else None) for e, c in pp]
        else:
            n_pairs = PRIORITY_PAIRS
        n_cg = CHINA_GATE + _ntl(tax.get("china_gate_extra", []))
        n_eg = EUROPE_GATE + _ntl(tax.get("europe_gate_extra", []))
        n_bl = TITLE_BLOCKLIST + _ntl(tax.get("title_blocklist_extra", []))
    except Exception as exc:  # noqa: BLE001 — 坏词表不炸应用,回退默认词表(全局未动)
        TAXONOMY_FP = f"{name}:taxerr-{_hl.sha1(raw.encode()).hexdigest()[:10]}"
        return True, f"档案 {name}: taxonomy.json 解析失败({exc}),已回退默认词表"
    CATEGORIES, CAT_BY_ID, SPECIFICITY = n_cats, n_cbi, n_spec
    BREAKING_KEYWORDS, PRIORITY_PAIRS = n_break, n_pairs
    CHINA_GATE, EUROPE_GATE, TITLE_BLOCKLIST = n_cg, n_eg, n_bl
    TAXONOMY_FP = f"{name}:{_hl.sha1(raw.encode()).hexdigest()[:10]}"
    return True, f"档案 {name}: 专属信源 + 专属词表({len(CATEGORIES)} 类)"


def apply_packs_config(cfg: dict) -> tuple[list[dict], str]:
    """p3 配置码 → (会话源列表, 状态消息)。词表换成所选条线模块。

    个人配置零落盘:源列表只进 st.session_state,词表只换内存全局;
    EPHEMERAL_CONFIG 置位后 save_sources/基线写盘全部旁路。
    已知限制(与 apply_profile 相同,S2' 统一修):改的是进程级全局,
    多用户同进程会串词表 —— 本机单人预览期可接受,上云前必须去全局化。
    """
    global PROFILE, TAXONOMY_FP, EPHEMERAL_CONFIG
    global CATEGORIES, SPECIFICITY, CAT_BY_ID, PRIORITY_PAIRS
    import hashlib as _hl

    import beat_packs
    sources, cats_raw, stats = beat_packs.resolve(cfg)
    n_cats = [dict(id=c["id"], emoji=c.get("emoji", "📌"), zh=c.get("zh", c["id"]),
                   en=c.get("en", c["id"]), kw=_ntl(c.get("kw", [])),
                   entities=_ntl(c.get("entities", [])),
                   **({"gate": _norm_gate(c["gate"])} if c.get("gate") else {}))
              for c in cats_raw]
    CATEGORIES = n_cats
    CAT_BY_ID = {c["id"]: c for c in n_cats}
    SPECIFICITY = [c["id"] for c in n_cats]           # watch 在最前 = 最具体
    if cfg.get("entities"):                           # 关注实体命中即进 ⚡重点
        PRIORITY_PAIRS = PRIORITY_PAIRS + [(_nt(e), None) for e in cfg["entities"]]
    fp = _hl.sha1(json.dumps(cfg, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]
    TAXONOMY_FP = f"p3:{fp}"
    EPHEMERAL_CONFIG = True
    PROFILE = i18n.t("my_beats")  # 显示标签,随 UI 语言(p3 无档案名)
    return sources, i18n.t("p3_msg", n=len(n_cats),
                           sp=stats["specialist"], bg=stats["background"])


_TOKEN_STOP = {
    # 聚类分词停用词:本条线新闻里几乎每条都有的词,保留会虚增相似度
    "the", "and", "for", "with", "from", "this", "that", "after", "over", "into", "amid", "says",
    "say", "said", "will", "would", "could", "has", "have", "had", "are", "was", "were", "been",
    "its", "his", "her", "new", "more", "als", "auf", "aus", "bei", "das", "dem", "den", "der",
    "des", "die", "ein", "eine", "einen", "für", "gegen", "mit", "nach", "und", "von", "vor",
    "wegen", "wie", "will", "wird", "sind", "ist", "hat", "sich", "über",
    "china", "chinas", "chinese", "chinesische", "chinesischen", "beijing", "peking",
    "europe", "european", "europa", "germany", "german", "deutschland", "brussels",
    "les", "des", "dans", "pour", "avec", "sur", "une", "aux", "par", "est", "qui", "que",
    "chine", "chinois", "chinoise", "chinoises", "pékin", "france", "french", "français",
    "francais", "frankreich",
}


def _norm(text: str) -> str:
    """小写、标点(含连字符)转空格、空白归一,首尾补空格 —— 供子串匹配用。
    连字符也转空格,使 "EU-China"/"Sino-German"/"E-Auto" 与词表统一到空格形式。"""
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return " " + " ".join(text.split()) + " "


def categorize(ntitle: str, nsummary: str) -> tuple[list[str], str | None]:
    """返回 (命中的类别 id 列表, 主分类 id)。计分:kw=1/实体=3,标题×2,总分≥2 入类。"""
    scores: dict[str, int] = {}
    for cat in CATEGORIES:
        if cat["id"] == "china-macro":
            continue
        s = 0
        for kw in cat["kw"]:
            if kw in ntitle:
                s += 2
            elif kw in nsummary:
                s += 1
        for ent in cat["entities"]:
            if ent in ntitle:
                s += 6
            elif ent in nsummary:
                s += 3
        if s >= 2:
            scores[cat["id"]] = s
    if not scores and (macro := CAT_BY_ID.get("china-macro")):  # 宏观是兜底类(自定义词表可能没有)
        s = sum(2 if kw in ntitle else (1 if kw in nsummary else 0) for kw in macro["kw"]) \
            + sum(6 if e in ntitle else (3 if e in nsummary else 0) for e in macro["entities"])
        if s >= 2:
            scores["china-macro"] = s
    if not scores:
        return [], None
    primary = max(scores, key=lambda c: (scores[c], -SPECIFICITY.index(c)))
    return list(scores), primary


def is_breaking(ntitle: str, nfull: str) -> bool:
    if any(b in ntitle for b in BREAKING_KEYWORDS):
        return True
    for ent, ctx in PRIORITY_PAIRS:
        if ent in nfull and (ctx is None or any(c in nfull for c in ctx)):
            return True
    return False


def _norm_gate(g: dict) -> dict:
    """packs.json 的 gate(+ 顶层 intl_gate)→ 规范化后的闸门配置。只有中美/中欧两个包带 gate。"""
    return {"bilateral": _ntl(g.get("bilateral", [])), "actors": _ntl(g.get("actors", [])),
            "china": CHINA_GATE + _ntl(g.get("china_side_extra", [])),
            "mask": sorted(_ntl(g.get("text_mask", [])), key=len, reverse=True),
            "min_outlets": int(g.get("weak_min_outlets", 3))}


def intl_gate(cats: list[str], primary: str | None, ntitle: str, nsummary: str,
              src: dict) -> tuple[list[str], str | None, list[str]]:
    """中美/中欧收窄(只作用于带 gate 的类;默认台与其他条线原样返回)。
    逐条线判定,一切判定都在抹掉 text_mask 之后的标题+摘要上做:
      屏蔽后已无本线任何词 → 去掉;本线专线源 / 双边词 / 中国一方的词 → 强;
      人物机构词 → 弱(记入返回的 weak,聚类后由 apply_intl_gate 按独立报道数放行);
      其余(只有地名、议题词)→ 去掉。返回 (cats, primary, weak)。"""
    if not any(CAT_BY_ID.get(c, {}).get("gate") for c in cats):
        return cats, primary, []
    keep: list[str] = []
    weak: list[str] = []
    for c in cats:
        cat = CAT_BY_ID[c]
        g = cat.get("gate")
        if not g or src.get("intl") == c:
            keep.append(c)
            continue
        t = ntitle + nsummary
        for m in g["mask"]:
            t = t.replace(m, " ")
        if not any(w in t for w in cat["kw"] + cat["entities"]):
            continue
        if any(w in t for w in g["bilateral"]) or any(w in t for w in g["china"]):
            keep.append(c)
        elif any(w in t for w in g["actors"]):
            keep.append(c)
            weak.append(c)
    if primary not in keep:
        primary = min(keep, key=SPECIFICITY.index) if keep else None
    return keep, primary, weak


def apply_intl_gate(clusters: list[dict]) -> list[dict]:
    """聚类后的第二步:某条国际条线在聚类里只有弱命中时,独立报道数(diversity)
    达到该线 weak_min_outlets 才保留(记入 weak_cats,不参与 ⚡重点),否则去掉。
    返回新列表,不改动 fetch_all 缓存里的对象;没有带 gate 的类时原样返回。"""
    gates = {c["id"]: c["gate"] for c in CATEGORIES if c.get("gate")}
    if not gates:
        return clusters
    out = []
    for cl in clusters:
        drop: set[str] = set()
        weak: set[str] = set()
        for b, g in gates.items():
            its = [i for i in cl["items"] if b in i["cats"]]
            if its and all(b in i.get("intl_weak", ()) for i in its):
                (weak if cl["diversity"] >= g["min_outlets"] else drop).add(b)
        if drop or weak:
            cl = {**cl, "cats": [c for c in cl["cats"] if c not in drop], "weak_cats": weak}
        out.append(cl)
    return out


# ---------------------------------------------------------------------------
# 3. 抓取 + 规范化 + 去重聚类
#    线程池并发,每源独立超时;去重/解码/防陈年/三级聚类的顺序见文件头管线图
# ---------------------------------------------------------------------------

_FALLBACK_DATE_FORMATS = ["%b %d, %Y", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"]

# 中文本地化 RFC822 日期(如芥末堆 "星期三, 05 八月 2026 19:18:00 GMT"):
# feedparser 解析不了 → 条目全丢且 health 显示正常。译回英文再走标准解析。
_CN_DATE_TOKENS = {
    "星期一": "Mon", "星期二": "Tue", "星期三": "Wed", "星期四": "Thu",
    "星期五": "Fri", "星期六": "Sat", "星期日": "Sun", "星期天": "Sun",
    "周一": "Mon", "周二": "Tue", "周三": "Wed", "周四": "Thu",
    "周五": "Fri", "周六": "Sat", "周日": "Sun",
    "十一月": "Nov", "十二月": "Dec", "十月": "Oct",
    "一月": "Jan", "二月": "Feb", "三月": "Mar", "四月": "Apr",
    "五月": "May", "六月": "Jun", "七月": "Jul", "八月": "Aug", "九月": "Sep",
}


def _entry_time(entry) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed"):
        t = getattr(entry, attr, None)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc)
    for attr in ("published", "updated"):  # 非标日期格式兜底(如 Sixth Tone "Jul 03, 2026")
        raw = getattr(entry, attr, None)
        if not raw:
            continue
        raw = raw.strip()
        for fmt in _FALLBACK_DATE_FORMATS:
            try:
                dt = datetime.strptime(raw, fmt)
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        if any(ch in raw for ch in ("星", "周", "月")):
            en = raw
            for cn, e in _CN_DATE_TOKENS.items():
                en = en.replace(cn, e)
            try:
                dt = email.utils.parsedate_to_datetime(en)
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                pass
    return None


def gnews_url(query: str, hours: int, locale: str = "en") -> str:
    """时间窗大于查询自带的 when: 时放宽之(只放宽不收窄)。locale 选 Google News 语言区。"""
    m = re.search(r"when:(\d+)([dh])", query)
    if m:
        cur_hours = int(m.group(1)) * (24 if m.group(2) == "d" else 1)
        if hours > cur_hours:
            query = re.sub(r"when:\d+[dh]", f"when:{math.ceil(hours / 24)}d", query)
    base = GNEWS_LOCALES.get(locale, GNEWS_BASE)
    return base.format(q=quote_plus(query))


def _secret(name: str) -> str:
    """私有配置(私有实例主机、访问密钥):先 st.secrets,再环境变量;都没有返回空串。
    这些值只活在运行环境里,公开仓库和任何页面输出里都不能出现。"""
    val = ""
    try:
        val = st.secrets.get(name, "")
    except Exception:
        pass
    return str(val or os.environ.get(name, "") or "").strip()


def _host_forms(raw: str) -> set[str]:
    """一个主机写法的全部形态:带端口 + 不带端口。requests 的报错里两种都会出现
    (`host='1.2.3.4', port=1200` 与 `http://1.2.3.4:1200/…`),脱敏必须两种都认。"""
    if not raw:
        return set()
    try:
        p = urlparse(raw if "://" in raw else f"//{raw}")
        forms = {p.netloc.lower(), (p.hostname or "").lower()}
    except ValueError:
        forms = {raw.lower()}
    return {f for f in forms if f}


def _private_hosts() -> set[str]:
    """已配置的私有实例主机(w2r 公众号实例、自建 RSSHub)的全部写法。"""
    return _host_forms(_secret("W2R_HOST")) | _host_forms(_secret("RSSHUB_HOST"))


_CODE_RE = re.compile(r"(code=)[0-9a-fA-F]{32}")


def _scrub(text: str) -> str:
    """兜底脱敏:任何已配置的私有主机/密钥原文,以及 RSSHub 路由凭证 code=,一律替换。"""
    for s in sorted(_private_hosts() | {_secret("RSSHUB_KEY")} - {""}, key=len, reverse=True):
        text = re.sub(re.escape(s), "‹hidden›", text, flags=re.I)
    return _CODE_RE.sub(r"\1‹hidden›", text)


def _fetch_error(exc: Exception, url: str, text: str | None = None) -> str:
    """抓取错误的展示文字(健康面板/添加源提示)。

    私有实例的地址只给异常类型和状态码:requests 的异常文字自带完整网址和主机名。
    公开源保持原文(text 缺省为「类型: 前 160 字」),只过一遍兜底脱敏。"""
    if _host_forms(url) & _private_hosts():
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return type(exc).__name__ + (f": HTTP {status}" if status else "")
    return _scrub(text if text is not None else f"{type(exc).__name__}: {str(exc)[:160]}")


def _unconfigured(url: str) -> str | None:
    """私有源未配置主机时展开成保留域名 .invalid:返回给用户看的原因,不发请求。"""
    host = urlparse(url).hostname or ""
    if not host.endswith(".invalid"):
        return None
    name = host.split("-host-not-configured")[0].upper() if "-host-not-configured" in host else "私有源"
    return f"未配置 {name}_HOST"


def _expand_private(value: str) -> str:
    """私有管道写法 → 真实地址:`w2r:<id>`(公众号实例)、`rsshub:/路由`(自建 RSSHub)。
    其他写法原样返回。主机和密钥只来自 _secret(),公开仓库里只存路由。"""
    if value.startswith("rsshub:"):
        return _expand_rsshub(value)
    return _expand_w2r(value)


def _expand_rsshub(value: str) -> str:
    """`rsshub:/caixin/latest` → `<RSSHUB_HOST>/caixin/latest?code=…`。

    RSSHUB_HOST 写了协议就原样用(自建常见 `http://IP:1200`),没写协议补 https://。
    访问控制用 RSSHub 的按路由凭证 code = md5(编码后路径 + ACCESS_KEY):
    网址里从不出现 RSSHUB_KEY 原文,code 泄露也只能访问这一条路由。
    未配置主机 → 保留域名 .invalid,按源失败处理(同 w2r)。"""
    path, _, query = value[len("rsshub:"):].partition("?")
    path = quote("/" + path.lstrip("/"), safe="/:@!$&'()*+,;=-._~%")
    base = _secret("RSSHUB_HOST") or "rsshub-host-not-configured.invalid"
    if "://" not in base:
        base = "https://" + base
    base = base.rstrip("/")
    params = [query] if query else []
    key = _secret("RSSHUB_KEY")
    if key and not _unconfigured(base):
        params.append("code=" + hashlib.md5((path + key).encode("utf-8")).hexdigest())
    return base + path + ("?" + "&".join(params) if params else "")


def _expand_w2r(value: str) -> str:
    """微信公众号源(Wechat2RSS 私有实例)的地址展开。

    公开仓库里只存 `w2r:<加密feed id>`;实例主机名只活在 st.secrets["W2R_HOST"]
    或环境变量(许可条款禁止内容分发,且不给扫描器指路)。未配置主机时展开成
    保留域名 .invalid → 抓取按"源失败"记入 health,公开克隆不炸也不泄露。"""
    if not value.startswith("w2r:"):
        return value
    host = _secret("W2R_HOST") or "w2r-host-not-configured.invalid"
    return f"http://{host}/feed/{value[4:]}.xml"


def _source_url(src: dict, hours: int) -> str:
    if src["type"] == "gnews":
        return gnews_url(src["value"], hours, src.get("gnews_locale", "en"))
    return _expand_private(src["value"])


def _clean_gnews_title(title: str) -> tuple[str, str | None]:
    """Google News 标题带 " - Outlet" 后缀:剥出媒体名。"""
    m = re.match(r"^(.*)\s+-\s+([^-]+)$", title)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return title.strip(), None


_CJK_RE = re.compile(r"[一-鿿぀-ヿ가-힯]+")

# 实体变体归一表(93 实体/230+ 变体):"国家发展和改革委员会"↔"发改委"、"宁德时代"↔"CATL"
# 归一成同一 §token,同事件异写法/跨语言标题才对得上。加载失败=空表(聚类退化不炸)。
try:
    _ALIASES: dict[str, list[str]] = json.loads(
        Path(__file__).with_name("entity_aliases.json").read_text(encoding="utf-8"))["aliases"]
except Exception:
    _ALIASES = {}

# 日期(期号守卫用)与"判别性数字"(数字守卫用)。低信息数字(年份/≤2位纯整数)不算,
# 但"2万亿/154.1万辆/23.6%"这类数字+单位复合是强判别信号(实测:漏了单位复合,
# "沪深突破2万亿 vs 1万亿"就会因模板高相似被错并)。
_DATE_RE = re.compile(r"\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}(?::\d{2})?\b")
_UNIT_NUM_RE = re.compile(r"\d+(?:\.\d+)?(?:万亿|亿|万辆|万|个基点|个百分点|%)")


def _dates_of(title: str) -> frozenset[str]:
    return frozenset(_DATE_RE.findall(title))


def _numbers_of(title: str) -> frozenset[str]:
    t = _DATE_RE.sub(" ", title)
    out = set(_UNIT_NUM_RE.findall(t))
    for n in re.findall(r"\d+(?:\.\d+)?", t):
        if re.fullmatch(r"(19|20)\d{2}", n) or ("." not in n and len(n) <= 2):
            continue
        out.add(n)
    return frozenset(out)


def _same_outlet(a: str, b: str) -> bool:
    x = re.sub(r"[^a-z0-9一-鿿]", "", a.lower())
    y = re.sub(r"[^a-z0-9一-鿿]", "", b.lower())
    return bool(x and y) and (x.startswith(y) or y.startswith(x))


def _tokens(title: str) -> frozenset[str]:
    """聚类分词。拉丁词按空格切;CJK 段切字符二元组(中文无空格,整题单 token 会让
    同稿异题永不合并,实测中文合并率仅 4% —— "重复消息"反馈的主因)。
    另注入两类锚 token(2026-08-19 评测集校准,P 0.57→0.97):
      §实体  变体归一(发改委全称/简称、宁德时代/CATL),跨写法跨语言对齐
      #数字  判别性数字(154.1/23.6%/2万亿),同数据同事件的强证据"""
    t = re.sub(r"[^\w\s]", " ", title.lower())
    out: set[str] = set()
    for seg in _CJK_RE.findall(t):
        if len(seg) == 1:
            continue
        out.update(seg[i:i + 2] for i in range(len(seg) - 1))
    latin = _CJK_RE.sub(" ", t)
    out.update(w for w in latin.split() if len(w) >= 3 and w not in _TOKEN_STOP)
    norm = " " + " ".join(t.split()) + " "
    for canon, variants in _ALIASES.items():
        for v in variants:
            vv = v if _CJK_RE.search(v) else f" {v} "
            if vv in norm:
                out.add("§" + canon)
                break
    out.update("#" + n for n in _numbers_of(title))
    return frozenset(out)


def _http_get(url: str) -> requests.Response:
    """源抓取的唯一出网口。403 时换阅读器 UA 再试一次(实测 DIW 封浏览器 UA、放行阅读器 UA)。"""
    fetch_state.count_request(url)
    resp = requests.get(url, headers=UA, timeout=FETCH_TIMEOUT)
    if resp.status_code == 403:
        fetch_state.count_request(url, ua_retry=True)
        resp = requests.get(url, headers=READER_UA, timeout=FETCH_TIMEOUT)
    return resp


# show_spinner 必须为 False:本函数在线程池里调用,工作线程没有会话上下文可画 spinner。
# 装饰器参数里不能出现括号:digest_push.py 用正则剥掉它。
@st.cache_data(ttl=RAW_TTL, max_entries=RAW_MAX_ENTRIES, show_spinner=False)
def _fetch_raw(url: str) -> bytes:
    """按 URL 缓存原始响应,全站共享;词表、闸门、时间窗不同的档案都复用同一份。

    失败抛 FetchFailed 且不进本缓存,只在 fetch_state 记 60 秒。"""
    if (why := _unconfigured(url)):
        raise fetch_state.FetchFailed(why)          # 按源失败,不发请求、不记负缓存
    fetch_state.check_recent_failure(url)
    try:
        resp = _http_get(url)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        msg = _fetch_error(exc, url)                # 私有实例只留类型+状态码,不带网址
        fetch_state.record_failure(url, msg)
        raise fetch_state.FetchFailed(msg) from None
    fetch_state.record_success(url)
    return resp.content


def test_feed(src_type: str, value: str, locale: str = "en") -> tuple[bool, str]:
    """添加源时的连通性测试。"""
    if src_type == "gnews":
        url = GNEWS_LOCALES.get(locale, GNEWS_BASE).format(q=quote_plus(value))
    else:
        url = _expand_private(value)
    if (why := _unconfigured(url)):
        return False, f"抓取失败: {why}"
    try:
        r = _http_get(url)
        r.raise_for_status()
        parsed = feedparser.parse(r.content)
    except Exception as exc:  # noqa: BLE001
        return False, f"抓取失败: {_fetch_error(exc, url, str(exc))}"
    if parsed.bozo and not parsed.entries:
        return False, "无法解析为有效的 RSS/Atom feed"
    if not parsed.entries:
        return False, "feed 可解析但当前没有条目"
    dated = sum(1 for e in parsed.entries if _entry_time(e))
    msg = f"OK — {len(parsed.entries)} 条,最新: {parsed.entries[0].get('title', '')[:60]}"
    if dated == 0:
        return False, "条目均无可解析时间戳,监测会将其全部丢弃 — 建议改用 Google News 查询"
    return True, msg


def _load_feed(url: str):
    """取原始响应并解析 → (parsed, None) 或 (None, 错误文字)。错误文字已脱敏。"""
    try:
        parsed = feedparser.parse(_fetch_raw(url))
    except fetch_state.FetchFailed as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, _fetch_error(exc, url)
    if parsed.bozo and not parsed.entries:
        return None, "无法解析为 RSS/Atom"
    return parsed, None


def fetch_one(src: dict, hours: int) -> tuple[list[dict], dict]:
    """抓取单个源(原始响应走全站共享缓存)。在工作线程内完成解析、闸门过滤、归类与突发标记。"""
    t0 = time.time()
    health = {"name": src["name"], "lane": src.get("lane", "custom"), "ok": False,
              "kept": 0, "total": 0, "error": "", "secs": 0.0}
    parsed, err = _load_feed(_source_url(src, hours))
    # 源级备用地址(如中国新闻网:直连 RSS 失败 → 同一轮改抓 rsshub:/chinanews)。
    # 主地址在 60 秒负缓存期内会立即失败,所以故障期间每轮直接走备用,不重复撞主地址。
    if err and src.get("fallback"):
        fb_parsed, fb_err = _load_feed(_expand_private(src["fallback"]))
        if fb_err is None:
            parsed, err = fb_parsed, None
            health["fallback"] = True               # 只在用到备用时出现(黄金样本不含此键)
        else:
            err = f"{err};备用源也失败:{fb_err}"
    if err:
        health["error"] = err
        health["secs"] = round(time.time() - t0, 1)
        return [], health

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    gate = {"china": CHINA_GATE, "europe": EUROPE_GATE}.get(src.get("filter", "none"))
    is_gnews = src["type"] == "gnews" and not health.get("fallback")
    # 开放式 gnews(不带 site:)是"陈年新闻盖新时间戳"的重灾区(实锤:2020 年旧文
    # 标当日日期混入)→ 标记出来,解码后由 stale_guard 核验真实发布时间
    open_query = is_gnews and "site:" not in src["value"]
    items: list[dict] = []
    health["total"] = len(parsed.entries)
    n_nodate = 0

    for e in parsed.entries:
        try:
            ts = _entry_time(e)
            if ts is None:
                n_nodate += 1
                continue
            if ts < cutoff:
                continue
            raw_title = (getattr(e, "title", "") or "").strip()
            link = (getattr(e, "link", "") or "").strip()
            if not raw_title or not link:
                continue
            outlet = None
            if is_gnews:
                title, outlet = _clean_gnews_title(raw_title)
                if len(title) < 12:  # "News"、"Live" 之类无信息栏目标题
                    continue
                summary = ""  # gnews 摘要只是标题+媒体名的 HTML,无信息量,且会污染实体匹配
            else:
                title = raw_title
                summary = re.sub(r"<[^>]+>", " ", getattr(e, "summary", "") or "")
                summary = " ".join(summary.split())[:400]
            # 源级 outlet 优先:让 RSSHub 源的媒体名与 Google 写法一致(如 ThePaper.cn),
            # 跨管道去重才对得上,独立报道数也不会把同一家算成两家
            outlet = outlet or src.get("outlet") or src["name"].split("·")[0].strip()

            ntitle = _norm(title)
            if any(b in ntitle for b in TITLE_BLOCKLIST):
                continue
            nsummary = _norm(summary) if summary else " "
            nfull = ntitle + nsummary
            if gate and not any(g in nfull for g in gate):
                continue
            cats, primary = categorize(ntitle, nsummary)
            cats, primary, weak = intl_gate(cats, primary, ntitle, nsummary, src)
            items.append({
                "source": src["name"], "lane": src.get("lane", "custom"),
                "stype": src.get("stype", ""),  # 口径(p3 模式的注册表源携带;默认源为空)
                "verify_date": open_query,
                "lang": src.get("lang", "en"), "outlet": outlet,
                "title": title, "summary": summary, "link": link, "time": ts,
                "cats": cats, "primary": primary,
                "breaking": is_breaking(ntitle, nfull),
                "tokens": _tokens(title),
                **({"intl_weak": weak} if weak else {}),  # 只在弱命中时出现(默认台条目结构不变)
            })
        except Exception:  # noqa: BLE001 — 单条畸形数据(如 year>9999 的日期)不拖垮整源/整体抓取
            continue

    # 排序后再截断:不能假设 feed 是新→旧排序(旧→新的 feed 会被提前 break 丢掉最新条目)
    items.sort(key=lambda x: x["time"], reverse=True)
    items = items[:PER_SOURCE_CAP]
    health.update(ok=True, kept=len(items), secs=round(time.time() - t0, 1))
    # 有条目但日期全解析不了 = 看似健康实则零产出的静默死源(如无日期字段的 feed),必须可见
    if health["total"] > 0 and n_nodate == health["total"]:
        health["error"] = f"⚠️ 全部 {health['total']} 条日期无法解析,该源实际零产出"
    return items, health


# 低质出口媒体降权(记者反馈驱动;降权≠剔除):
# ① 不当聚类代表(同稿多源时优先展示非降权媒体的版本) ② 不计入"独立报道数"
# (防止其转载把普通稿抬进 ⚡重点)。匹配 outlet 名或链接域名的小写子串。
# indexbox:市场报告内容农场("X Market Growth Driven by …"模板),2026-08 用户裁定
DEMOTED_OUTLETS = ("汽车之家", "autohome", "indexbox")


def _demoted(it: dict) -> bool:
    hay = (it.get("outlet", "") + " " + it.get("link", "")).lower()
    return any(d in hay for d in DEMOTED_OUTLETS)


_TRACKING_PARAMS = ("utm_", "fbclid", "gclid", "spm", "ref_", "share_", "from_source")


def _canon_link(url: str) -> str:
    """链接归一供去重:同文异链(www/m 子域、尾斜杠、跟踪参数)收敛到同一键。
    非跟踪参数保留(部分站点用 query 定位文章)。"""
    try:
        from urllib.parse import urlparse, parse_qsl, urlencode
        p = urlparse(url)
        host = p.netloc.lower()
        for pre in ("www.", "m.", "mobile."):
            if host.startswith(pre):
                host = host[len(pre):]
                break
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not any(k.lower().startswith(t) for t in _TRACKING_PARAMS)]
        return f"{host}{p.path.rstrip('/')}" + (f"?{urlencode(q)}" if q else "")
    except Exception:
        return url


def _merge_same_event(clusters: list[dict]) -> list[dict]:
    """②③级合并:跨媒体加权重叠(≥0.50 直并;灰带 LLM 裁决)。
    2026-08-19 评测集(162 对)校准版:日期守卫/数字守卫/同媒体只进灰带/
    单侧数字帽/集锦 ratio 帽/跨语言实体锚。P 0.57→0.97,R+灰带 0.74→0.92。
    权重 = idf(本批次罕见词权重高):同事件报道共享的正是「实体+地点」类罕见锚词,
    而 byd 这种满屏词贡献很小。任何异常回退为不合并,绝不影响抓取。"""
    if len(clusters) < 2:
        return clusters
    try:
        from collections import Counter
        df: Counter = Counter()
        for cl in clusters:
            df.update(cl["tokens"])
        n = len(clusters)
        idf = {t: math.log(1 + n / c) for t, c in df.items()}

        def wsum(tk):
            return sum(idf[t] for t in tk)

        def sim(a, b):
            sh = a & b
            if len(sh) < 2:
                return 0.0
            return sum(idf[t] for t in sh) / max(min(wsum(a), wsum(b)), 1e-9)

        parent = list(range(n))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        meta = []
        for cl in clusters:
            r0 = cl["items"][0]
            meta.append(dict(
                outlet=r0["outlet"],
                lang=r0.get("lang", ""),
                nums=cl.get("_nums", _numbers_of(r0["title"])),
                dates=cl.get("_dates", _dates_of(r0["title"])),
            ))
        gray: list[tuple[int, int]] = []
        for i in range(n):
            ti, mi = clusters[i]["tokens"], meta[i]
            for j in range(i + 1, n):
                tj, mj = clusters[j]["tokens"], meta[j]
                if mi["dates"] and mj["dates"] and not (mi["dates"] & mj["dates"]):
                    continue                     # 期号不同,永不合并
                inter = ti & tj
                ents = [t for t in inter if t.startswith("§")]
                xl = bool(ents) and mi["lang"] != mj["lang"]
                if _same_outlet(mi["outlet"], mj["outlet"]):
                    # 同媒体不做算法合并(模板流水线≠同稿);高相似的交灰带由 LLM 分辨
                    # "目录 vs 真更新"(需两侧数字不全异)
                    disj = bool(mi["nums"] and mj["nums"] and not (mi["nums"] & mj["nums"]))
                    if not disj and len(inter) >= 2:
                        wj = sum(idf[t] for t in inter) / max(
                            sum(idf[t] for t in (ti | tj)), 1e-9)
                        if wj >= 0.35:
                            gray.append((i, j))
                    continue
                if len(inter) < 2:
                    if xl:
                        gray.append((i, j))      # 跨语言共享实体锚:词面对不上,交 LLM
                    continue
                s = sim(ti, tj)
                disj = bool(mi["nums"] and mj["nums"] and not (mi["nums"] & mj["nums"]))
                one_sided = bool(mi["nums"]) ^ bool(mj["nums"])
                ratio = max(len(ti), len(tj)) / max(min(len(ti), len(tj)), 1)
                if disj or ratio > 2.5 or (one_sided and s < 0.60):
                    # 数字全异/集锦吸稿/单侧引数:最多进灰带,不自动合并
                    if s >= 0.28 or xl:
                        gray.append((i, j))
                    continue
                if s >= 0.50:
                    parent[find(i)] = find(j)
                elif s >= 0.28 or xl:
                    gray.append((i, j))
        if gray:
            import event_merge
            gray = gray[:event_merge.MAX_PAIRS_PER_CALL]
            titles = [(clusters[i]["items"][0]["title"], clusters[j]["items"][0]["title"])
                      for i, j in gray]
            verdicts = event_merge.adjudicate(titles)
            for (i, j), (a, b) in zip(gray, titles):
                if verdicts.get(frozenset((a, b))):
                    parent[find(i)] = find(j)

        merged: dict[int, dict] = {}
        for i, cl in enumerate(clusters):
            r = find(i)
            if r in merged:
                merged[r]["items"].extend(cl["items"])
                merged[r]["tokens"] = merged[r]["tokens"] | cl["tokens"]
            else:
                merged[r] = {"tokens": cl["tokens"], "items": list(cl["items"])}
        return list(merged.values())
    except Exception:
        return clusters


def cluster_items(items: list[dict]) -> list[dict]:
    """跨源同题聚类,三级合并:
    ① 词集 Jaccard≥0.5(短标题 0.66)或包含关系 —— 通稿改写变体(原有强规则)
    ② 跨媒体 idf 加权重叠 ≥0.45 —— 同事件不同措辞(实测该阈值零误判;
       同媒体排除:模板内容农场的相似标题不是同稿,财联社时间戳流走①即可)
    ③ 0.28-0.45 灰带 → LLM 裁决(event_merge,缓存+fail-open,判不了=不合并)
       —— BYD 米兰设计中心三家各自拟题仅 0.28-0.33,纯阈值到不了(实测校准)"""
    # 批内 idf(罕见锚词权重高),L1 补充路径与 L2 共用
    from collections import Counter as _Counter
    _df: _Counter = _Counter()
    for it in items:
        _df.update(it["tokens"])
    _n_items = max(len(items), 1)
    _idf = {t: math.log(1 + _n_items / c) for t, c in _df.items()}

    clusters: list[dict] = []
    for it in sorted(items, key=lambda x: x["time"], reverse=True):
        tk = it["tokens"]
        ttl = it["title"]
        nums, dts = _numbers_of(ttl), _dates_of(ttl)
        target = None
        for cl in clusters:
            ref = cl["tokens"]
            if not tk or not ref:
                continue
            r0 = cl["items"][0]
            # 日期守卫:两侧都有显式日期且不相交 = 不同期号(早报/逐日公告),永不合并
            if dts and cl["_dates"] and not (dts & cl["_dates"]):
                continue
            # 数字守卫:两侧都有判别性数字且全异 = 不同数据点(不同指数/期限/公司财报
            # 模板),一级整级封锁(灰带仍可经 L2 走 LLM 裁决)
            if nums and cl["_nums"] and not (nums & cl["_nums"]):
                continue
            inter_set = tk & ref
            inter = len(inter_set)
            union = len(tk | ref)
            ratio = max(len(tk), len(ref)) / max(min(len(tk), len(ref)), 1)
            # 包含关系限 ratio≤2:集锦稿(内参|早报)全文包含子标题,曾借道包含吸走单条稿
            contained = min(len(tk), len(ref)) >= 4 and ratio <= 2.0 and (tk <= ref or ref <= tk)
            so = _same_outlet(it["outlet"], r0["outlet"])
            # 阈值:同媒体 0.8(目录流水线高相似但不是同稿);跨媒体 0.5,短标题 0.66
            # (快讯模板如"X指数涨幅扩大至N%"模板字符占比高,0.5 会错并不同指数)
            thr = 0.8 if so else (0.5 if min(len(tk), len(ref)) >= 12 else 0.66)
            j_ok = union and inter / union >= thr
            # idf 加权补充路径(跨媒体):罕见锚词重、模板词轻(评测:仅作补充,替代主路径会退化)
            wj_ok = False
            if not so and not j_ok and inter >= 2 and ratio <= 2.5:
                wj = sum(_idf[t] for t in inter_set) / max(
                    sum(_idf[t] for t in (tk | ref)), 1e-9)
                wj_ok = wj >= 0.40
            if j_ok or contained or wj_ok:
                target = cl
                break
        if target is None:
            clusters.append({"tokens": tk, "items": [it], "_nums": nums, "_dates": dts})
        else:
            target["items"].append(it)
            target["_nums"] = target["_nums"] | nums
            target["_dates"] = target["_dates"] | dts

    clusters = _merge_same_event(clusters)

    out = []
    for cl in clusters:
        its = sorted(cl["items"], key=lambda x: x["time"])  # 最早在前 = 首发
        # 降权媒体不当代表(有非降权版本时),也不计入独立报道数
        kept = [i for i in its if not _demoted(i)]
        rep = (kept or its)[0]
        outlets = {i["outlet"].lower() for i in (kept or its)}
        cats = sorted({c for i in its for c in i["cats"]})
        # 独立报道数:通稿被聚合站原文转载(标题几乎一致)只算一家,
        # 各家自拟标题才是独立编辑判断 → 取「不同媒体数」与「标题变体数」的较小值
        variants = {" ".join(sorted(i["tokens"])) for i in its}
        out.append({
            "rep": rep, "items": its, "n": len(its),
            "diversity": min(len(outlets), len(variants)),
            "langs": {i["lang"] for i in its},
            "cats": cats,
            "breaking": any(i["breaking"] for i in its),
            "newest": its[-1]["time"],
        })
    out.sort(key=lambda c: c["newest"], reverse=True)
    return out


_GNEWS_PREFIX = "https://news.google.com/"


def _twin_key(it: dict) -> tuple[str, str]:
    return it["outlet"].lower(), re.sub(r"[\W_]+", "", it["title"].lower())


def _drop_gnews_twins(items: list[dict]) -> list[dict]:
    """跨管道去重(第 ② 层):同一媒体、规范化标题相同时,丢掉还没解码的 Google 链接版本,
    保留直达链接(如 RSSHub 抓到的原文)。在解码前就做,解码预算留给只有 gnews 才有的稿子。
    只处理"Google 链接 vs 非 Google 链接"这一种组合,其余一律不动;
    标题略有出入(Google 截断/改写)的由聚类合并成同一张卡。"""
    direct = {_twin_key(i) for i in items if not i["link"].startswith(_GNEWS_PREFIX)}
    if not direct:
        return items
    return [i for i in items
            if not (i["link"].startswith(_GNEWS_PREFIX) and _twin_key(i) in direct)]


@st.cache_data(ttl=300, show_spinner="正在抓取各源最新报道 …")
def fetch_all(sources_json: str, hours: int, taxo_fp: str = "default") -> tuple[list[dict], list[dict], int]:
    """并发抓取全部启用源 → (聚类列表, 各源健康状态, 原始条目数)。缓存 5 分钟。

    失败结果也会随本层缓存,所以 TTL 短于 RAW_TTL:失败最多停留约 5 分钟,
    重算只耗 CPU,出网量由 _fetch_raw 封顶。

    taxo_fp 只作缓存键:归类/突发标记在抓取时按当前词表计算,
    不同档案的词表不同,必须各自成键,否则跨档案读到错误归类。"""
    sources = [s for s in json.loads(sources_json) if s.get("enabled", True)]
    all_items: list[dict] = []
    health: list[dict] = []
    with cf.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        for items, h in ex.map(lambda s: fetch_one(s, hours), sources):
            all_items.extend(items)
            health.append(h)
    # 同文异链去重(归一化:www/m 子域、尾斜杠、跟踪参数)——同一文章经多个查询进入
    def _dedup(its: list[dict]) -> list[dict]:
        seen: set[str] = set()
        out = []
        for it in its:
            key = _canon_link(it["link"])
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
        return _drop_gnews_twins(out)

    unique = _dedup(sorted(all_items, key=lambda x: x["time"], reverse=True))
    # gnews 跳转链 → 真实出版商 URL(大陆用户可直达)。任何异常吃掉,绝不影响抓取;
    # 未解出的保留原 google 链(境外用户无感)。已按时间倒序,最新条目优先解。
    # 解码后再去重一次:gnews 版与原生 RSS 版解到同一真实 URL 时合并(修重复消息)。
    try:
        import gnews_decoder
        glinks = [it["link"] for it in unique if it["link"].startswith("https://news.google.com/")]
        mapping = gnews_decoder.resolve_batch(glinks)
        for it in unique:
            real = mapping.get(it["link"])
            if real:
                it["link"] = real
        unique = _dedup(unique)
    except Exception:
        pass
    # 陈年新闻防御:Google 会给重新索引的旧文盖新时间戳(实锤 2020 旧文标当日),
    # 解码拿到真实 URL 后按 URL 日期矛盾 + 文章页发布时间核验,确凿旧证据才丢
    try:
        import stale_guard
        unique, _n_stale = stale_guard.filter_stale(
            unique, datetime.now(timezone.utc) - timedelta(hours=hours))
    except Exception:
        pass
    clusters = cluster_items(unique)
    health.sort(key=lambda h: (h["ok"], h["name"]))
    return clusters, health, len(unique)


def refresh_wait(last: float | None, now: float) -> int:
    """距离本会话下次可手动刷新的剩余秒数;0 = 现在可刷新。"""
    if last is None:
        return 0
    # 先取整到毫秒再进位:否则浮点误差会把 300.0000001 进成 301
    return max(0, math.ceil(round(REFRESH_COOLDOWN - (now - last), 3)))


def refresh_sources(sources: list[dict], hours: int, taxo_fp: str) -> None:
    """手动刷新:只清本人启用源里够旧的原始响应 + 本人这一份聚类结果。

    绝不用 st.cache_data.clear():那会把全站所有人的缓存一起清掉。"""
    for s in sources:
        if not s.get("enabled", True):
            continue
        urls = [_source_url(s, hours)] + ([_expand_private(s["fallback"])] if s.get("fallback") else [])
        for url in urls:
            age = fetch_state.seconds_since_success(url)
            if age is not None and age >= REFRESH_MIN_AGE:
                _fetch_raw.clear(url)
    fetch_all.clear(json.dumps(sources), hours, taxo_fp)


def debug_allowed(param: str | None, admin_code: str | None) -> bool:
    """维护模式开关:?debug= 的值能否打开维护界面(源启停/删除/添加、抓取状态)。

    未配置 ADMIN_CODE 时 ?debug=1 即可;配置后只认口令本身,?debug=1 失效。"""
    if not param:                      # None/空串先拦下:compare_digest 遇 None 会抛 TypeError
        return False
    if not admin_code:
        return param == "1"
    return hmac.compare_digest(param, admin_code)


# 读者时区:只用于渲染(卡片时间、早报、文件名),不进抓取、缓存键或会话里的源
CN_TZ = "Asia/Shanghai"
_CN_TZ_ALIASES = {"Asia/Shanghai", "Asia/Chongqing", "Asia/Chungking", "Asia/Harbin", "PRC"}


def reader_tz(name: str | None) -> ZoneInfo:
    """浏览器报来的 IANA 时区名 → ZoneInfo;拿不到或无效时按北京时间(读者主体在国内)。"""
    if not name:
        return ZoneInfo(CN_TZ)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(CN_TZ)


def tz_city(tz: ZoneInfo) -> str | None:
    """时区的显示名:北京时间返回 None(由界面按语言显示"北京时间");
    其他取 IANA 键末段,如 Europe/Berlin → Berlin、America/New_York → New York。"""
    key = getattr(tz, "key", None) or str(tz)
    if key in _CN_TZ_ALIASES:
        return None
    return key.rsplit("/", 1)[-1].replace("_", " ")


# ---------------------------------------------------------------------------
# 4. 早报摘要导出(Markdown,按主题分组)
# ---------------------------------------------------------------------------

def build_digest(clusters: list[dict], hours: int, tz: ZoneInfo = BERLIN, tz_label: str = "Berlin") -> str:
    # 默认参数 = 柏林:digest_push.py 的推送输出保持逐字节不变
    now = datetime.now(tz)
    lines = [f"# 中欧监测早报 · {now:%Y-%m-%d %H:%M} ({tz_label})",
             f"_时间窗 {hours}h · 由 China-Europe Monitor 生成_", ""]

    def fmt(cl):
        it = cl["rep"]
        t = it["time"].astimezone(tz)
        extra = f"(+{cl['n'] - 1}家)" if cl["n"] > 1 else ""
        return f"- **{t:%d日%H:%M}** [{it['title']}]({it['link']}) — {it['outlet']} {extra}"

    hot = [c for c in clusters if c["breaking"] or c["diversity"] >= 2]
    if hot:
        lines.append("## ⚡ 重点")
        lines += [fmt(c) for c in hot[:15]]
        lines.append("")
    hot_ids = {id(c) for c in hot[:15]}
    for cat in CATEGORIES:
        rows = [c for c in clusters
                if id(c) not in hot_ids and c["rep"]["primary"] == cat["id"]]
        if not rows:
            continue
        lines.append(f"## {cat['emoji']} {cat['zh']}")
        lines += [fmt(c) for c in rows[:8]]
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 5. UI —— 自上而下执行:语言 → 个性化解析 → ?setup 分流 → 侧栏 → 抓取 → 标签页
# ---------------------------------------------------------------------------

st.set_page_config(page_title="News Monitor!", page_icon="📰", layout="wide")

i18n.init()  # 语言选择先于一切渲染(定制页/侧栏都要用)

# 维护模式(?debug=1,或配置了 ADMIN_CODE 时 ?debug=<口令>):源管理与抓取诊断只在这里出现
DEBUG = debug_allowed(st.query_params.get("debug"), _secret("ADMIN_CODE"))
# 读者时区(浏览器上报;拿不到按北京时间):只在渲染时用
READER_TZ = reader_tz(st.context.timezone)
TZ_LABEL = tz_city(READER_TZ) or i18n.t("tz_beijing")

# --- 档案解析(必须先于一切数据加载;不带 ?profile= 即默认档案 = 原平台,零变化) ---
_profile_err = None
_p3_notices: list[str] = []
_p3_sources: list[dict] | None = None
P3_CODE: str | None = None
if _qp := st.query_params.get("profile"):
    if re.match(r"^p\d+\.", _qp):
        # p3 配置码(三层筛选流生成,个人配置零落盘)
        import profile_code as _pc
        _p3_cfg, _p3_notices = _pc.decode(_qp)
        if _p3_cfg is None:
            _profile_err = _p3_notices[0] if _p3_notices else "配置码无效"
            _p3_notices = []
        else:
            P3_CODE = _qp
            if not _qp.startswith(_pc.PREFIX):      # 旧版码已迁移:给出新链接,方便更新书签
                _p3_notices.append(i18n.t("migrated_link", code=_pc.encode(_p3_cfg), ls=i18n.lang_suffix()))
            _p3_sources, _p3_msg = apply_packs_config(_p3_cfg)
    else:
        _ok, _pmsg = apply_profile(_qp)
        if not _ok:
            _profile_err = _pmsg

# --- 路由:个人页 / 目录档案 / 原中欧默认台(?desk=cn-eu);其余一律进选条线页 ---
DESK = st.query_params.get("desk") == "cn-eu"
_named_profile = bool(_qp) and not P3_CODE and not re.match(r"^p\d+\.", _qp)   # ?profile=名字:默认台档案

# --- 选条线页(首页 / ?setup=1):零抓取;带 profile 码进入则预填当前选择 ---
if st.query_params.get("setup") or not (P3_CODE or _named_profile or DESK):
    import beat_packs as _bp
    import profile_code as _pc
    _pf = _pc.decode(P3_CODE)[0] if P3_CODE else None
    _bp.render_setup(prefill=_pf, notices=_p3_notices, code=P3_CODE, error=_profile_err)
    st.stop()

# 同一会话内切换档案 → 重载信源与 🆕 基线(否则沿用上一档案的内存数据)
_active_key = TAXONOMY_FP if P3_CODE else (PROFILE or "")
if st.session_state.get("_active_profile", "__unset__") != _active_key:
    st.session_state.sources = _p3_sources if _p3_sources is not None else load_sources()
    st.session_state.pop("baseline", None)
    st.session_state["_active_profile"] = _active_key

if "sources" not in st.session_state:
    st.session_state.sources = load_sources()

# 上次访问基线:之后发布的条目标 🆕(基线在会话内固定,不随交互刷新跳变)。
# 30 分钟宽限:短时间内刷新页面/重连不推进基线,🆕 标记不会因手滑刷新而消失。
if "baseline" not in st.session_state:
    baseline = None
    try:
        baseline = datetime.fromisoformat(json.loads(STATE_PATH.read_text())["last_visit"])
    except Exception:
        pass
    st.session_state.baseline = baseline
    now_utc = datetime.now(timezone.utc)
    if (baseline is None or (now_utc - baseline) > timedelta(minutes=30)) \
            and not EPHEMERAL_CONFIG:  # p3 模式不写共享的访问基线
        try:
            STATE_PATH.write_text(json.dumps({"last_visit": now_utc.isoformat()}))
        except Exception:
            pass

with st.sidebar:
    st.header(i18n.t("settings"))
    if DEBUG:
        st.caption(i18n.t("debug_on"))
    i18n.render_toggle()
    if _profile_err:
        st.error(_profile_err)
    for _n in _p3_notices:
        st.info(_n)
    if P3_CODE:
        st.success(_p3_msg)
        st.markdown(i18n.t("adjust_entry", code=P3_CODE, ls=i18n.lang_suffix()))
    else:
        st.markdown(i18n.t("customize_entry", ls=i18n.lang_suffix()))
    _plist = list_profiles()
    if _plist:  # 有档案才显示切换器,默认部署界面不变
        _opts = [i18n.t("profile_default")] + _plist
        _cur = _opts.index(PROFILE) if PROFILE in _plist else 0
        _sel = st.selectbox(i18n.t("profile"), _opts, index=_cur,
                            help=i18n.t("profile_help"))
        _want = "" if _sel == _opts[0] else _sel
        if _want != (PROFILE or ""):
            if _want:
                st.query_params["profile"] = _want
            else:
                st.query_params.pop("profile", None)
                st.query_params["desk"] = "cn-eu"     # 首页已是选条线页:切回默认档案要显式进默认台
            st.rerun()
    hours = st.slider(i18n.t("hours"), 6, 72, 24, step=6)
    if P3_CODE:
        # 个人页不按国别筛:p3 源的 lane 全在 LANE_LABELS 内,全选与旧默认逐条等价
        lanes_selected = list(LANE_LABELS)
    else:
        lanes_selected = st.multiselect(
            i18n.t("lanes"), options=list(LANE_LABELS), default=list(LANE_LABELS),
            format_func=lambda k: (i18n.LANE_EN.get(k, k) if i18n.is_en() else LANE_LABELS[k]),
        )
    search = st.text_input(i18n.t("search"), placeholder="BYD、Nexperia、seltene Erden …")
    c1, c2 = st.columns(2)
    with c1:
        # 冷却期内不置灰:Streamlit 不会自己重绘,置灰后到点也不会恢复
        _wait = refresh_wait(st.session_state.get("last_refresh"), fetch_state.now())
        _label = i18n.t("refresh_wait", t=f"{_wait // 60}:{_wait % 60:02d}") if _wait else i18n.t("refresh")
        if st.button(_label, key="refresh", use_container_width=True) and not _wait:
            st.session_state["last_refresh"] = fetch_state.now()
            refresh_sources(st.session_state.sources, hours, TAXONOMY_FP)
            st.rerun()
    with c2:
        digest_clicked = st.button(i18n.t("digest_btn"), use_container_width=True)
    if digest_clicked:
        st.session_state.show_digest = True
    st.caption(i18n.t("customize_hint"))

    st.divider()
    st.subheader(i18n.t("sources_header"))

    if not DEBUG:
        # --- 普通模式:只读源列表(个人页按口径分组,默认台按 lane 分组),默认折叠 ---
        _on = [s for s in st.session_state.sources if s.get("enabled", True)]
        if P3_CODE:
            _gkey = lambda s: s.get("stype") if s.get("stype") in STYPE_LABELS else "_other"
            _gname = lambda g: i18n.STYPE_EN[g] if i18n.is_en() else STYPE_LABELS[g]
            _order = list(STYPE_LABELS)
        else:
            _gkey = lambda s: s.get("lane", "custom") if s.get("lane", "custom") in LANE_LABELS else "_other"
            _gname = lambda g: i18n.LANE_EN.get(g, g) if i18n.is_en() else LANE_LABELS[g]
            _order = list(LANE_LABELS)
        with st.expander(i18n.t("src_used", n=len(_on))):
            for _g in _order + ["_other"]:
                _names = [s["name"] for s in _on if _gkey(s) == _g]
                if _names:
                    _gl = i18n.t("src_group_other") if _g == "_other" else _gname(_g)
                    st.markdown(f"**{_gl}** ({len(_names)})")
                    st.caption(" · ".join(_names))
            st.caption(i18n.t("src_suggest"))

    if DEBUG:
        # --- 按 lane 分组的启停/删除管理 ---
        to_delete = None
        by_lane: dict[str, list[int]] = {}
        for i, src in enumerate(st.session_state.sources):
            by_lane.setdefault(src.get("lane", "custom"), []).append(i)
        for lane in LANE_LABELS:
            idxs = by_lane.get(lane)
            if not idxs:
                continue
            n_on = sum(1 for i in idxs if st.session_state.sources[i].get("enabled", True))
            _lane_disp = i18n.LANE_EN.get(lane, lane) if i18n.is_en() else LANE_LABELS[lane]
            with st.expander(f"{_lane_disp} ({n_on}/{len(idxs)})"):
                for i in idxs:
                    src = st.session_state.sources[i]
                    # widget key 用「下标+源地址」:纯下标会在删除后错位套状态,
                    # 纯地址会在手写档案含重复 value 时撞 key 炸页面(评审确认)
                    skey = f"{i}_{src['value']}"
                    c1, c2 = st.columns([6, 1])
                    with c1:
                        new_state = st.checkbox(src["name"], value=src.get("enabled", True),
                                                key=f"en_{skey}")
                        if new_state != src.get("enabled", True):
                            src["enabled"] = new_state
                            save_sources(st.session_state.sources)
                            st.rerun()
                    with c2:
                        if st.button("✕", key=f"del_{skey}", help=i18n.t("src_del_help")):
                            to_delete = i
        if to_delete is not None:
            st.session_state.sources.pop(to_delete)
            save_sources(st.session_state.sources)
            st.rerun()

        # --- 添加新源 ---
        with st.expander(i18n.t("add_source")):
            new_name = st.text_input(i18n.t("src_name"), placeholder="Kiel Institute")
            new_type = st.radio(i18n.t("src_type"), ["rss", "gnews"], horizontal=True,
                                help=i18n.t("src_type_help"))
            if new_type == "rss":
                new_value = st.text_input("Feed URL", placeholder="https://…/feed")
            else:
                new_value = st.text_input(i18n.t("src_query"), placeholder="site:example.com China when:1d")
            new_lane = st.selectbox(i18n.t("src_lane"), options=list(LANE_LABELS), index=len(LANE_LABELS) - 1,
                                    format_func=lambda k: (i18n.LANE_EN.get(k, k) if i18n.is_en() else LANE_LABELS[k]))
            new_filter = st.selectbox(
                i18n.t("src_filter"), options=["china", "europe", "none"], index=0,
                format_func=lambda v: i18n.t(f"src_filter_{v}"))
            new_lang = st.selectbox(i18n.t("src_lang"), ["en", "de", "fr", "zh"], index=0,
                                    help=i18n.t("src_lang_help"))
            if st.session_state.pop("add_ok_msg", None):
                st.success(st.session_state.pop("add_ok_msg_text", i18n.t("src_added")))
            if st.button(i18n.t("src_test_add")):
                new_locale = {"fr": "fr", "de": "de", "zh": "zh"}.get(new_lang, "en")
                if not new_name or not new_value:
                    st.warning(i18n.t("src_need_both"))
                elif any(s["value"] == new_value for s in st.session_state.sources):
                    st.warning(i18n.t("src_dup"))
                else:
                    ok, msg = test_feed(new_type, new_value, new_locale)
                    if ok:
                        entry = {
                            "name": new_name, "type": new_type, "value": new_value,
                            "lane": new_lane, "lang": new_lang, "filter": new_filter,
                            "enabled": True,
                        }
                        if new_type == "gnews" and new_locale != "en":
                            entry["gnews_locale"] = new_locale
                        st.session_state.sources.append(entry)
                        save_sources(st.session_state.sources)
                        # st.rerun() 会吞掉本次的 st.success → 用 flag 留到下一轮显示
                        st.session_state["add_ok_msg"] = True
                        st.session_state["add_ok_msg_text"] = f"已添加: {msg}"
                        st.rerun()
                    else:
                        st.error(msg)

# --- 抓取 ---
clusters, health, n_items = fetch_all(json.dumps(st.session_state.sources), hours, TAXONOMY_FP)
clusters = apply_intl_gate(clusters)  # 中美/中欧:只有弱命中的聚类按独立报道数放行

# --- 源健康状态(放在抓取之后,侧边栏尾部) ---
with st.sidebar:
    if DEBUG:
        n_bad = sum(1 for h in health if not h["ok"])
        with st.expander(i18n.t("fetch_status_bad", n=n_bad) if n_bad else i18n.t("fetch_status_ok")):
            for h in health:
                dot = "🟢" if h["ok"] else "🔴"
                line = f"{dot} {h['name']} — {h['kept']}/{h['total']}条 · {h['secs']}s"
                if h.get("fallback"):
                    line += " · " + i18n.t("fallback_used")
                st.caption(line if h["ok"] else f"{line}\n{h['error']}")
            st.caption(i18n.t("request_stats", **fetch_state.stats()))
            try:
                import gnews_decoder
                _ds = gnews_decoder.stats()
                _cd = i18n.t("decode_cooldown", m=_ds["cooldown_min"]) if _ds["cooldown_min"] else ""
                st.caption(i18n.t("decode_stats", cached=_ds["cached"], trips=_ds["trips"], cd=_cd))
                import stale_guard as _sg
                _sgs = _sg.stats()
                if _sgs["last_dropped"] or _sgs["verified_cached"]:
                    st.caption(i18n.t("stale_stats", n=_sgs["last_dropped"], v=_sgs["verified_cached"]))
            except Exception:
                pass

# --- 过滤(来源类型 + 搜索) ---
lanes_set = set(lanes_selected)


def _visible(cl: dict) -> bool:
    its = [i for i in cl["items"] if i["lane"] in lanes_set]
    if not its:
        return False
    if search:
        q = search.lower()
        return any(q in i["title"].lower() or q in i["summary"].lower() for i in its)
    return True


visible = [c for c in clusters if _visible(c)]

st.title("📰 News Monitor!" + (f" · {PROFILE}" if PROFILE else ""))
st.caption(
    i18n.t("summary_caption", groups=len(visible), items=n_items, hours=hours,
           ts=f"{datetime.now(READER_TZ):%H:%M}", tz=TZ_LABEL)
    + (i18n.t("summary_profile", p=PROFILE) if PROFILE else "")
)
# 反馈上下文用固定中文标签,不随 UI 语言变 —— 维护者收件箱里保持一致好归类
feedback.render(context="我的条线" if P3_CODE else (PROFILE or "默认监测台"))

# --- 早报摘要 ---
if st.session_state.get("show_digest"):
    digest_md = build_digest(visible, hours, READER_TZ, TZ_LABEL)
    with st.expander(i18n.t("digest_expander"), expanded=True):
        st.download_button(i18n.t("digest_download"), digest_md,
                           file_name=f"digest_{datetime.now(READER_TZ):%Y%m%d_%H%M}.md")
        st.code(digest_md, language="markdown")
        if st.button(i18n.t("digest_collapse")):
            st.session_state.show_digest = False
            st.rerun()

# --- 标签页 ---
BREAKING_WINDOW_H = min(hours, 12)
_bw_cutoff = datetime.now(timezone.utc) - timedelta(hours=BREAKING_WINDOW_H)
# p3 模式:⚡重点 必须钉死在所选领域内(c["cats"] 非空 = 命中至少一个所选模块/关注实体)。
# 否则背景快讯层里任何"两家同题"的稿(体育/社会案件)都会靠 diversity≥2 混进重点。
# 中美/中欧靠独立报道数放行的弱命中(weak_cats)不算领域条件。
hot = [c for c in visible if (c["breaking"] or c["diversity"] >= 2) and c["newest"] >= _bw_cutoff
       and (not P3_CODE or set(c["cats"]) - c.get("weak_cats", set()))]

tab_defs: list[tuple[str, list[dict]]] = [(f"{i18n.t('tab_hot')} {len(hot)}", hot)]
for cat in CATEGORIES:
    rows = [c for c in visible if cat["id"] in c["cats"]]
    tab_defs.append((f"{cat['emoji']} {i18n.cat_label(cat)} {len(rows)}", rows))
tab_defs.append((f"{i18n.t('tab_all')} {len(visible)}", visible))

MAX_CARDS = 60


def render_cluster(cl: dict) -> None:
    rep = cl["rep"]
    local = rep["time"].astimezone(READER_TZ)
    badges = ""
    if cl["breaking"]:
        badges += "🔴 "
    if st.session_state.baseline and cl["newest"] > st.session_state.baseline:
        badges += "🆕 "
    with st.container(border=True):
        st.markdown(f"{badges}**[{rep['title']}]({rep['link']})**")
        meta = f"{rep['outlet']} · {local:%a %d %b %H:%M} {TZ_LABEL}"
        if rep.get("stype") in STYPE_LABELS:
            _st = rep["stype"]
            meta += " · " + (i18n.STYPE_EN[_st] if i18n.is_en() else STYPE_LABELS[_st])
        if cl.get("weak_cats"):
            meta += " · " + i18n.t("intl_weak_tag", n=cl["diversity"])
        elif cl["diversity"] >= 2:
            meta += " · " + i18n.t("outlets_n", n=cl["diversity"])
        if len(cl["langs"]) >= 2:
            meta += " · " + i18n.t("cross_lang")
        cat_chips = " ".join(f"`{i18n.cat_label(CAT_BY_ID[c])}`" for c in cl["cats"] if c in CAT_BY_ID)
        if cat_chips:
            meta += " · " + cat_chips
        st.caption(meta)
        if rep["summary"]:
            st.write(rep["summary"][:300])
        if cl["n"] > 1:
            # rep 经降权规则挑选,未必是 items[0] —— 按身份排除,不能按位置切
            with st.expander(i18n.t("related", n=cl["n"] - 1, outlet=cl["items"][0]["outlet"],
                                    time=f"{cl['items'][0]['time'].astimezone(READER_TZ):%H:%M}")):
                for it in (i for i in cl["items"] if i is not rep):
                    t = it["time"].astimezone(READER_TZ)
                    st.markdown(f"- [{it['title']}]({it['link']}) — {it['outlet']} · {t:%a %H:%M}")


SHOW_EVENTS_TAB = False  # 📅 活动板块暂时隐藏;改 True 即恢复(数据与代码都还在)

# 💬 AI 访谈定制 tab 已下线(2026-08-08 用户裁定):勾选式定制(?setup=1)取代之。
# beat_interview.py 保留在仓库,后续按 DESIGN.md 改造为维护者的领域包作者工具。
_extra_tabs = [events_monitor.tab_label()] if SHOW_EVENTS_TAB else []
tabs = st.tabs([label for label, _ in tab_defs] + _extra_tabs)
if SHOW_EVENTS_TAB:
    with tabs[-1]:
        events_monitor.render_events_tab()
def _stype_of(cl: dict) -> set[str]:
    return {i.get("stype") for i in cl["items"] if i.get("stype")}


for tab, (label, rows) in zip(tabs, tab_defs):
    with tab:
        if not rows:
            if label.startswith("⚡"):
                st.info(i18n.t("hot_empty", h=BREAKING_WINDOW_H))
            else:
                st.info(i18n.t("tab_empty_p3" if P3_CODE else "tab_empty"))
            continue
        if label.startswith("⚡"):
            st.caption(i18n.t("hot_caption", h=BREAKING_WINDOW_H))
            rows = sorted(rows, key=lambda c: (c["breaking"], c["diversity"], c["newest"]), reverse=True)
        # p3 模式:领域 tab 内按口径二级筛选(先领域后口径;单一条线时全部混在一起的解法)
        if P3_CODE:
            _cnt = {t: sum(1 for c in rows if t in _stype_of(c)) for t in STYPE_LABELS}
            _opts = [t for t, n in _cnt.items() if n]
            if len(_opts) >= 2:
                _pick = st.pills("口径", options=["all"] + _opts, selection_mode="single",
                                 default="all", label_visibility="collapsed",
                                 format_func=lambda t, _c=_cnt, _n=len(rows): (
                                     i18n.t("stype_all", n=_n) if t == "all"
                                     else f"{i18n.STYPE_EN[t] if i18n.is_en() else STYPE_LABELS[t]} {_c[t]}"),
                                 key=f"stype_{re.sub(r'[0-9 ]+$', '', label)}")
                if _pick and _pick != "all":
                    rows = [c for c in rows if _pick in _stype_of(c)]
        for cl in rows[:MAX_CARDS]:
            render_cluster(cl)
        if len(rows) > MAX_CARDS:
            st.caption(f"… 另有 {len(rows) - MAX_CARDS} 组未显示(收窄时间窗或用搜索定位)")
