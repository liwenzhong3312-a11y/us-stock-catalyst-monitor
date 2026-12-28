#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
美股生科宏观利率总开关 & 市场水位哨兵 (macro_sentinel.py)
--------------------------------------------------------
1. 实时市场水位：并发拉取 XBI / ^TNX (10Y美债) / ^VIX / SPY，供盘中 Beta/Alpha 归因与早安简报使用。
2. 核心宏观日程预告：盯死 FOMC / Powell / CPI / Core PCE / 非农 (NFP) / 失业率 / PPI / GDP / 零售销售，
   提前 4~28 小时合并发 1 条极简预告（含预期值与前值）。
3. 美联储 / BLS / BEA 官方政府源落地快评：公布瞬间抓官方发布页正文 + 实值对比 + XBI/10Y 实时反应，
   生成 ≤220 字高久期生科估值快评。
4. 盘中系统性风险提示：10Y 美债单日异动 >= 12bp 或 XBI 涨跌幅 >= 3.5% 时发系统风向提示。
"""

import datetime
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed

import gemini_client

SPREADSHEET_ID = os.environ.get(
    "SPREADSHEET_ID", "1pIKfEy9UNPs32W5gBFJu3N5doqU-SKCvIBDjX-TMwGQ"
)

_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CORE_MACRO_TITLE_RE = re.compile(
    r"(?i)(FOMC|Federal Funds Rate|Powell|CPI|Core CPI|Core PCE|PCE Price|"
    r"Non-Farm|Nonfarm|Unemployment Rate|Retail Sales|PPI|GDP)"
)

_BEA_TITLE_RE = re.compile(
    r"(?i)(Personal Income and Outlays|PCE|Gross Domestic Product|GDP)"
)

_OFFICIAL_FEEDS = [
    ("FED", "美联储 FOMC", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
    ("CPI", "美国劳工统计局 CPI", "https://news.google.com/rss/search?q=site%3Abls.gov%2Fnews.release+%22Consumer+Price+Index%22+when%3A3d&hl=en-US&gl=US&ceid=US:en"),
    ("NFP", "美国劳工统计局非农", "https://news.google.com/rss/search?q=site%3Abls.gov%2Fnews.release+%22Employment+Situation%22+when%3A3d&hl=en-US&gl=US&ceid=US:en"),
    ("BEA", "美国经济分析局 PCE/GDP", "https://apps.bea.gov/rss/rss.xml"),
]

_LAST_MACRO_RUN_TS = 0.0
_LAST_SHEET_HB_TS = 0.0
_LAST_CAL_CACHE = {"ts": 0.0, "events": []}


def _compute_quote_from_chart_data(sym, res, et_today=None):
    """基于 Yahoo chart result 计算行情与涨跌（休市/非当日开盘时回退对比前一日收盘）。"""
    if not res:
        return None
    meta = res.get("meta") or {}
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    ts_list = res.get("timestamp") or []
    closes = q.get("close") or []
    if not et_today:
        et_today = gemini_client.eastern_now().strftime("%Y-%m-%d")

    bars = []
    for t, c in zip(ts_list, closes):
        if c is not None:
            dt = gemini_client.eastern_now(
                datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc)
            ).strftime("%Y-%m-%d")
            bars.append((dt, float(c)))

    hist_bars = [b for b in bars if b[0] < et_today] or bars[:-1]
    mkt_date = None
    reg_ts = meta.get("regularMarketTime")
    if reg_ts:
        try:
            mkt_date = gemini_client.eastern_now(
                datetime.datetime.fromtimestamp(float(reg_ts), tz=datetime.timezone.utc)
            ).strftime("%Y-%m-%d")
        except Exception:
            mkt_date = None

    live_px = meta.get("regularMarketPrice")
    if live_px is not None and hist_bars:
        price = float(live_px)
        is_stale_same_day = (
            (mkt_date is not None and mkt_date <= hist_bars[-1][0])
            or (not any(b[0] == et_today for b in bars) and abs(price - hist_bars[-1][1]) < 1e-6)
        )
        if is_stale_same_day and len(hist_bars) >= 2:
            prev_close = float(hist_bars[-2][1])
        else:
            prev_close = float(hist_bars[-1][1])
    elif len(bars) >= 2:
        price = float(bars[-1][1])
        prev_close = float(bars[-2][1])
    else:
        return None

    chg_pct = ((price - prev_close) / prev_close * 100.0) if prev_close else 0.0
    out = {
        "symbol": sym,
        "price": price,
        "prevClose": prev_close,
        "chgPct": round(chg_pct, 2),
    }
    if sym == "^TNX":
        out["chgBps"] = round((price - prev_close) * 100.0, 1)
    return out


def _fetch_chart_quote(sym, timeout=6):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=5d&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": _CHROME_UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        d = json.loads(resp.read().decode("utf-8", errors="replace"))
    res = ((d.get("chart") or {}).get("result") or [None])[0]
    return _compute_quote_from_chart_data(sym, res)


def fetch_macro_market_snapshot(timeout=6):
    """并发拉取 XBI / ^TNX (10Y美债) / ^VIX / SPY 实时水位。"""
    syms = ("XBI", "^TNX", "^VIX", "SPY")
    snap = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(_fetch_chart_quote, s, timeout): s for s in syms}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                res = fut.result()
                if res:
                    snap[sym] = res
            except Exception as e:
                print(f"[WARN] Macro snapshot fetch failed for {sym}: {e}")
    return snap


def format_market_pulse_line(snap):
    """生成极简一行市场水位摘要。"""
    if not snap:
        return ""
    parts = []
    xbi = snap.get("XBI")
    if xbi:
        parts.append(f"XBI ${xbi['price']:.2f} ({xbi['chgPct']:+.1f}%)")
    tnx = snap.get("^TNX")
    if tnx:
        bps = tnx.get("chgBps", 0.0)
        parts.append(f"10Y {tnx['price']:.2f}% ({bps:+.1f}bp)")
    vix = snap.get("^VIX")
    if vix:
        parts.append(f"VIX {vix['price']:.1f}")
    spy = snap.get("SPY")
    if spy:
        parts.append(f"SPY {spy['chgPct']:+.1f}%")
    return " · ".join(parts)


def _parse_iso_dt(dt_str):
    s = str(dt_str or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def fetch_us_macro_calendar(timeout=10, force=False):
    """获取本周（周末含下周）美国高冲击生科核心宏观事件日历。"""
    now_ts = time.time()
    if not force and _LAST_CAL_CACHE["events"] and (now_ts - _LAST_CAL_CACHE["ts"] < 1800):
        return list(_LAST_CAL_CACHE["events"])

    et_now = gemini_client.eastern_now()
    urls = ["https://nfs.faireconomy.media/ff_calendar_thisweek.json"]
    if et_now.weekday() >= 4:  # 周五至周日同时拉下周
        urls.append("https://nfs.faireconomy.media/ff_calendar_nextweek.json")

    raw_items = []
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": _CHROME_UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, list):
                raw_items.extend(data)
        except urllib.error.HTTPError as e:
            if "nextweek" in u and e.code == 404:
                continue
            if e.code == 429:
                _LAST_CAL_CACHE["ts"] = now_ts - 1200  # 429 冷却 10 分钟
                print(f"[WARN] ForexFactory calendar rate-limited (429): {u}")
                continue
            print(f"[WARN] ForexFactory calendar fetch failed ({u}): {e}")
        except Exception as e:
            print(f"[WARN] ForexFactory calendar fetch failed ({u}): {e}")

    filtered = []
    seen_keys = set()
    for it in raw_items:
        if str(it.get("country") or "").upper() != "USD":
            continue
        if str(it.get("impact") or "") != "High":
            continue
        title = str(it.get("title") or "").strip()
        if not title or not _CORE_MACRO_TITLE_RE.search(title):
            continue
        dt_utc = _parse_iso_dt(it.get("date"))
        if not dt_utc:
            continue
        key = (title, dt_utc.isoformat())
        if key in seen_keys:
            continue
        seen_keys.add(key)
        et_dt = gemini_client.eastern_now(dt_utc)
        bj_dt = dt_utc + datetime.timedelta(hours=8)
        filtered.append({
            "title": title,
            "dt_utc": dt_utc,
            "et_date": et_dt.strftime("%Y-%m-%d"),
            "bj_str": bj_dt.strftime("%m-%d %H:%M"),
            "forecast": str(it.get("forecast") or "").strip(),
            "previous": str(it.get("previous") or "").strip(),
        })
    filtered.sort(key=lambda x: x["dt_utc"])
    if filtered:
        _LAST_CAL_CACHE["ts"] = now_ts
        _LAST_CAL_CACHE["events"] = list(filtered)
    return filtered


def check_macro_calendar_preview(
    calendar_events,
    snap,
    access_token,
    push_token,
    processed_ids,
    send_pushplus_fn=None,
    append_log_fn=None,
    now_utc=None,
):
    """对未来 4~28 小时内即将发布的核心美国宏观事件按美东日期合并发送 1 条预告。"""
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    grouped = {}
    for ev in (calendar_events or []):
        hrs = (ev["dt_utc"] - now_utc).total_seconds() / 3600.0
        if 4.0 <= hrs <= 28.0:
            grouped.setdefault(ev["et_date"], []).append(ev)

    sent = 0
    pulse_line = format_market_pulse_line(snap)
    for et_date, items in sorted(grouped.items()):
        ev_id = f"MACRO_PREV_{et_date}"
        if ev_id in processed_ids:
            continue
        first_titles = " / ".join(dict.fromkeys(x["title"] for x in items[:3]))
        p_title = f"📅【宏观重磅预告】{et_date} | {first_titles[:28]}"
        rows_html = []
        plain_lines = []
        for it in items:
            fc = f"预期 {it['forecast']}" if it["forecast"] else "预期 —"
            pv = f"前值 {it['previous']}" if it["previous"] else "前值 —"
            rows_html.append(
                f"<li><b>{html.escape(it['bj_str'])} 北京</b> · {html.escape(it['title'])}（{html.escape(fc)} ｜ {html.escape(pv)}）</li>"
            )
            plain_lines.append(f"{it['bj_str']} {it['title']} ({fc} | {pv})")

        pulse_block = (
            f"<p style='font-size:12.5px;color:#475569;margin:6px 0;'>当前市场水位：{html.escape(pulse_line)}</p>"
            if pulse_line else ""
        )
        p_html = (
            f"<div style='font-family:sans-serif;line-height:1.65;font-size:14px;'>"
            f"<p style='margin:0 0 6px;'><b>{html.escape(p_title)}</b></p>"
            f"{pulse_block}"
            f"<ul style='padding-left:18px;margin:6px 0;'>{''.join(rows_html)}</ul>"
            f"<p style='background:#eff6ff;border-left:3px solid #2563eb;padding:8px 10px;font-size:13px;'>"
            f"💡 <b>生科估值关注点：</b>临床期 Biotech 属长久期资产，若数据高于预期推升 10Y 美债收益率（^TNX），易压制 XBI 板块估值与短期风险偏好；反之利多估值修复。</p>"
            f"</div>"
        )
        if send_pushplus_fn and push_token:
            send_pushplus_fn(push_token, p_title, p_html)
        processed_ids.add(ev_id)
        if append_log_fn and access_token:
            bj_now = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
            try:
                append_log_fn(access_token, [
                    bj_now, "MACRO", "ForexFactory USD High", "宏观预告", 8,
                    f"{p_title}\n" + "\n".join(plain_lines), "", "https://www.forexfactory.com/calendar", ev_id
                ])
            except Exception as ale:
                print(f"[WARN] append_log failed for {ev_id}: {ale}")
        sent += 1
    return sent


def _parse_rss_or_atom_items(xml_bytes, prefix):
    root = ET.fromstring(xml_bytes)
    items = []
    rss_items = root.findall(".//item")
    if rss_items:
        for it in rss_items[:12]:
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = (it.findtext("pubDate") or "").strip()
            desc = (it.findtext("description") or "").strip()
            items.append({"title": title, "link": link, "pub": pub, "desc": desc})
    else:
        ns = "{http://www.w3.org/2005/Atom}"
        for ent in root.findall(f".//{ns}entry")[:12]:
            title = (ent.findtext(f"{ns}title") or "").strip()
            lel = ent.find(f"{ns}link")
            link = lel.attrib.get("href", "").strip() if lel is not None else ""
            pub = (ent.findtext(f"{ns}updated") or ent.findtext(f"{ns}published") or "").strip()
            desc = (ent.findtext(f"{ns}summary") or ent.findtext(f"{ns}content") or "").strip()
            items.append({"title": title, "link": link, "pub": pub, "desc": desc})

    out = []
    for it in items:
        if not it["title"]:
            continue
        if prefix == "BEA" and not _BEA_TITLE_RE.search(it["title"]):
            continue
        if prefix == "CPI" and "consumer price index" not in it["title"].lower():
            continue
        if prefix == "NFP" and "employment situation" not in it["title"].lower():
            continue
        dt = None
        if it["pub"]:
            try:
                dt = parsedate_to_datetime(it["pub"])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                dt = dt.astimezone(datetime.timezone.utc)
            except Exception:
                dt = _parse_iso_dt(it["pub"])
        it["dt_utc"] = dt
        out.append(it)
    return out


def _fetch_official_release_text(url, max_chars=12000, timeout=10):
    if not url or not url.startswith("http"):
        return ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _CHROME_UA, "Accept": "text/html,*/*"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(512 * 1024).decode("utf-8", errors="replace")
        raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
        txt = html.unescape(re.sub(r"<[^>]+>", "\n", raw))
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        return "\n".join(lines)[:max_chars]
    except Exception:
        return ""


def check_macro_official_releases(
    calendar_events,
    snap,
    config,
    access_token,
    processed_ids,
    send_pushplus_fn=None,
    append_log_fn=None,
    now_utc=None,
):
    """并发抓取美联储 / BLS / BEA 官方发布，生成 ≤220 字买方生科视角快评。"""
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    api_key = (config.get("GEMINI_API_KEY") or "").strip()
    push_token = (config.get("PUSHPLUS_TOKEN") or "").strip()
    if not api_key:
        return 0

    fetched = []

    def _pull_feed(spec):
        prefix, src_name, url = spec
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _CHROME_UA,
                "Accept": "application/rss+xml, application/xml, text/xml, */*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read()
        return prefix, src_name, _parse_rss_or_atom_items(raw, prefix)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_pull_feed, spec) for spec in _OFFICIAL_FEEDS]
        for fut in as_completed(futs):
            try:
                prefix, src_name, items = fut.result()
                for it in items:
                    dt = it.get("dt_utc")
                    if dt and (now_utc - dt).total_seconds() > 12 * 3600:
                        continue
                    uid_basis = f"{it.get('link') or ''}|{it['title']}"
                    ev_id = f"MACRO_{prefix}_{hashlib.sha1(uid_basis.encode('utf-8')).hexdigest()[:12]}"
                    if ev_id not in processed_ids:
                        fetched.append((ev_id, prefix, src_name, it))
            except Exception as fe:
                print(f"[WARN] Official macro feed check failed: {fe}")

    if not fetched:
        return 0

    pulse_line = format_market_pulse_line(snap)
    et_today = gemini_client.eastern_now(now_utc).strftime("%Y-%m-%d")
    today_cal = [
        f"{c['title']} (预期:{c['forecast'] or '—'}, 前值:{c['previous'] or '—'})"
        for c in (calendar_events or [])
        if c["et_date"] == et_today
    ]

    sent = 0
    for ev_id, prefix, src_name, it in fetched[:3]:
        body_txt = _fetch_official_release_text(it.get("link")) or html.unescape(re.sub(r"<[^>]+>", " ", it.get("desc") or ""))
        prompt = (
            f"你是华尔街生物医药买方策略分析师。美国官方刚刚发布重磅宏观公告：\n"
            f"信源：{src_name}\n标题：{it['title']}\n"
            f"今日市场一致预期参考：{'; '.join(today_cal) if today_cal else '无'}\n"
            f"当前实时市场水位：{pulse_line or '暂无'}\n\n"
            f"请严格用中文输出 JSON {{\"title_cn\":\"...\",\"stance\":\"偏鸽利多生科|中性|偏鹰利空生科\",\"brief\":\"...\"}}：\n"
            f"- `brief` 不超过 220 字，必须包含：① 核心实值（如利率区间/CPI/PCE/非农）与预期/前值对比；"
            f"② 政策或通胀定调；③ 10Y美债收益率与 XBI 的即时反应及对高久期临床期生物医药估值的直接意义。\n\n"
            f"官方正文节选：\n{body_txt[:10000]}"
        )
        raw_json, _ = gemini_client.call_gemini(api_key, prompt, expect_json=True, deep_thinking=False)
        if not raw_json:
            continue
        try:
            parsed = gemini_client.parse_json_loose(raw_json)
        except Exception:
            continue
        title_cn = str(parsed.get("title_cn") or it["title"]).strip()
        stance = str(parsed.get("stance") or "中性").strip()
        brief = str(parsed.get("brief") or "").strip()
        if not brief:
            continue

        bj_pub = ((it.get("dt_utc") or now_utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
        p_title = f"🌐【宏观落地 · {stance}】{title_cn[:34]}"
        safe_url = html.escape(str(it.get("link") or ""), quote=True)
        p_html = (
            f"<div style='font-family:sans-serif;line-height:1.68;font-size:14px;'>"
            f"<p style='margin:0 0 6px;'><b>{html.escape(p_title)}</b></p>"
            f"<p style='font-size:12.5px;color:#475569;margin:0 0 8px;'>🕒 {bj_pub} 北京时间 ｜ 📡 {html.escape(src_name)}</p>"
            f"{f'<p style=\"font-size:12.5px;color:#0f172a;margin:0 0 8px;\">📊 实时水位：{html.escape(pulse_line)}</p>' if pulse_line else ''}"
            f"<div style='background:#f8fafc;border-left:4px solid #0284c7;padding:10px 12px;margin:8px 0;'>{html.escape(brief)}</div>"
            f"{f'<p style=\"font-size:12.5px;\"><a href=\"{safe_url}\">🔗 查看美国官方原文</a></p>' if safe_url else ''}"
            f"</div>"
        )
        if send_pushplus_fn and push_token:
            send_pushplus_fn(push_token, p_title, p_html)
        processed_ids.add(ev_id)
        if append_log_fn and access_token:
            bj_now = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
            try:
                append_log_fn(access_token, [
                    bj_now, "MACRO", f"{src_name} | {bj_pub}", f"宏观落地/{stance}", 9,
                    f"{title_cn}\n{brief}", pulse_line, f"{it['title']} ({it.get('link','')})", ev_id
                ])
            except Exception as ale:
                print(f"[WARN] append_log failed for {ev_id}: {ale}")
        sent += 1
    return sent


def check_intraday_macro_pulse_alert(
    snap,
    access_token,
    push_token,
    processed_ids,
    send_pushplus_fn=None,
    append_log_fn=None,
    now_utc=None,
):
    """盘中 10Y 美债异动 >=12bp 或 XBI 涨跌幅 >=3.5% 时推送系统风向提醒。"""
    if not snap:
        return 0
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    et_now = gemini_client.eastern_now(now_utc)
    if et_now.weekday() >= 5:
        return 0
    hm = et_now.hour * 60 + et_now.minute
    if not (9 * 60 + 35 <= hm <= 16 * 60 + 5):
        return 0

    xbi = snap.get("XBI") or {}
    tnx = snap.get("^TNX") or {}
    xbi_chg = float(xbi.get("chgPct") or 0.0)
    tnx_bps = float(tnx.get("chgBps") or 0.0)
    if abs(xbi_chg) < 3.5 and abs(tnx_bps) < 12.0:
        return 0

    et_date = et_now.strftime("%Y-%m-%d")
    dir_tag = "UP" if (xbi_chg >= 3.5 or tnx_bps <= -12.0) else "DN"
    ev_id = f"MACRO_PULSE_{et_date}_{dir_tag}"
    if ev_id in processed_ids:
        return 0

    pulse_line = format_market_pulse_line(snap)
    bias_cn = "生科风险偏好显著回暖" if dir_tag == "UP" else "高久期生科遭遇系统性估值压制"
    p_title = f"🌡️【生科宏观风向】{bias_cn}（XBI {xbi_chg:+.1f}% | 10Y {tnx_bps:+.1f}bp）"
    bj_str = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
    p_html = (
        f"<div style='font-family:sans-serif;line-height:1.68;font-size:14px;'>"
        f"<p style='margin:0 0 6px;'><b>{html.escape(p_title)}</b></p>"
        f"<p style='font-size:12.5px;color:#475569;margin:0 0 8px;'>🕒 {bj_str} 北京时间 ｜ 📡 Yahoo Finance 实时市场水位</p>"
        f"<p>当前水位：<b>{html.escape(pulse_line)}</b></p>"
        f"<p style='background:#fffbeb;border-left:3px solid #d97706;padding:8px 10px;'>"
        f"💡 <b>交易提示：</b>板块整体出现系统性波动（Beta 驱动）。盘中若持仓个股出现同向波动且无官方公告，多为大盘利率/风险偏好共振，请勿误判为个股基本面走漏。</p>"
        f"</div>"
    )
    if send_pushplus_fn and push_token:
        send_pushplus_fn(push_token, p_title, p_html)
    processed_ids.add(ev_id)
    if append_log_fn and access_token:
        bj_now = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
        try:
            append_log_fn(access_token, [
                bj_now, "MACRO", f"Market Pulse {et_date}", "宏观风向", 8,
                f"{p_title}\n{pulse_line}", "", "https://finance.yahoo.com/quote/XBI", ev_id
            ])
        except Exception as ale:
            print(f"[WARN] append_log failed for {ev_id}: {ale}")
    return 1


def sync_macro_heartbeat_to_sheet(access_token, snap, calendar_events, min_interval_sec=10800):
    """定期把宏观水位与未来 48h 重磅事件写入 Config!D8:E9，供 GAS 早安体检直接读取展示。"""
    global _LAST_SHEET_HB_TS
    now_ts = time.time()
    if not access_token or (now_ts - _LAST_SHEET_HB_TS < min_interval_sec):
        return False
    pulse = format_market_pulse_line(snap)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    upcoming = []
    for ev in (calendar_events or []):
        hrs = (ev["dt_utc"] - now_utc).total_seconds() / 3600.0
        if -1.0 <= hrs <= 72.0:
            upcoming.append(f"{ev['bj_str']} {ev['title']}")
    next_str = " / ".join(upcoming[:3]) if upcoming else "未来72h无高冲击美联储/通胀事件"
    if not pulse and not upcoming:
        return False
    try:
        rng = urllib.parse.quote("Config!D8:E9")
        url = (
            f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}"
            f"/values/{rng}?valueInputOption=USER_ENTERED"
        )
        payload = {
            "range": "Config!D8:E9",
            "values": [
                ["MACRO_MARKET_PULSE", pulse or "待更新"],
                ["MACRO_NEXT_EVENTS", next_str[:160]],
            ],
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            method="PUT",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            if 200 <= resp.status < 300:
                _LAST_SHEET_HB_TS = now_ts
                return True
    except Exception as e:
        print(f"[WARN] sync_macro_heartbeat_to_sheet skipped: {e}")
    return False


def _is_near_macro_release(calendar_events, now_utc):
    for ev in (calendar_events or []):
        diff_min = (now_utc - ev["dt_utc"]).total_seconds() / 60.0
        if -10.0 <= diff_min <= 45.0:
            return True
    return False


def run_macro_sentinel(config, access_token, processed_ids, send_pushplus_fn=None, append_log_fn=None):
    """宏观总开关统一入口：智能变频（发布窗 2 分钟 / 常态 15 分钟），全异常隔离。"""
    global _LAST_MACRO_RUN_TS
    now_ts = time.time()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cached_cal = _LAST_CAL_CACHE.get("events") or []
    interval = 120 if _is_near_macro_release(cached_cal, now_utc) else 900
    if now_ts - _LAST_MACRO_RUN_TS < interval:
        return {"skipped": "throttled"}
    _LAST_MACRO_RUN_TS = now_ts

    push_token = (config.get("PUSHPLUS_TOKEN") or "").strip()
    cal = fetch_us_macro_calendar()
    snap = fetch_macro_market_snapshot()

    prev_cnt = check_macro_calendar_preview(
        cal, snap, access_token, push_token, processed_ids,
        send_pushplus_fn=send_pushplus_fn, append_log_fn=append_log_fn, now_utc=now_utc,
    )
    rel_cnt = check_macro_official_releases(
        cal, snap, config, access_token, processed_ids,
        send_pushplus_fn=send_pushplus_fn, append_log_fn=append_log_fn, now_utc=now_utc,
    )
    pulse_cnt = check_intraday_macro_pulse_alert(
        snap, access_token, push_token, processed_ids,
        send_pushplus_fn=send_pushplus_fn, append_log_fn=append_log_fn, now_utc=now_utc,
    )
    sync_macro_heartbeat_to_sheet(access_token, snap, cal)
    return {"preview": prev_cnt, "releases": rel_cnt, "pulse": pulse_cnt}
