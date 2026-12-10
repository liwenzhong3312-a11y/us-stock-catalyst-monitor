"""盘中无公告急涨急跌 & 期权大单实时哨兵 (仅美东盘中 09:40–15:55 ET 触发，零外部依赖)。"""

import datetime
import html
import http.cookiejar
import json
import time
import urllib.parse
import urllib.request

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None


_LAST_OPT_SCAN_TS = 0.0
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"


def _eastern_now(now_utc=None):
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    if ZoneInfo is not None:
        try:
            return now_utc.astimezone(ZoneInfo("America/New_York"))
        except Exception:
            pass
    # 无 tzdata 环境（如 Windows）精确计算美东夏/冬令时：3月第2个周日 07:00 UTC -> 11月第1个周日 06:00 UTC
    y = now_utc.year
    mar1 = datetime.datetime(y, 3, 1, tzinfo=datetime.timezone.utc)
    dst_start = datetime.datetime(y, 3, 1 + (6 - mar1.weekday()) % 7 + 7, 7, 0, tzinfo=datetime.timezone.utc)
    nov1 = datetime.datetime(y, 11, 1, tzinfo=datetime.timezone.utc)
    dst_end = datetime.datetime(y, 11, 1 + (6 - nov1.weekday()) % 7, 6, 0, tzinfo=datetime.timezone.utc)
    offset = -4 if dst_start <= now_utc < dst_end else -5
    return now_utc + datetime.timedelta(hours=offset)


def is_regular_market_hours(now_utc=None):
    et = _eastern_now(now_utc)
    if et.weekday() >= 5:
        return False, et.strftime("%Y-%m-%d")
    hm = et.hour * 60 + et.minute
    return (9 * 60 + 40 <= hm <= 15 * 60 + 55), et.strftime("%Y-%m-%d")


def _get_yahoo_session():
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", _UA), ("Accept", "application/json,*/*")]
    try:
        opener.open("https://fc.yahoo.com", timeout=8)
    except Exception:
        pass
    try:
        crumb = opener.open("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=8).read().decode("utf-8").strip()
        return opener, crumb
    except Exception:
        return None, None


def fetch_intraday_quote_and_atr14(sym):
    """获取盘中最新价、前收盘价及过去 14 日 ATR。"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=1mo&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=6) as resp:
        d = json.loads(resp.read().decode("utf-8"))
    res = ((d.get("chart") or {}).get("result") or [None])[0]
    if not res:
        return None
    meta = res.get("meta") or {}
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    ts_list = res.get("timestamp") or []
    closes = q.get("close") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    vols = q.get("volume") or []

    bars = []
    for t, h, l, c, v in zip(ts_list, highs, lows, closes, vols):
        if h is not None and l is not None and c is not None:
            dt = datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
            bars.append({"t": dt, "h": float(h), "l": float(l), "c": float(c), "v": int(v or 0)})

    if len(bars) < 2:
        return None

    live_px = meta.get("regularMarketPrice")
    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose") or bars[-2]["c"]
    # 如果 Yahoo 当日柱尚未并入或已并入，统一保证 prev_close 不等于 live_px 本身错误对比
    et_today = _eastern_now().strftime("%Y-%m-%d")
    hist_bars = [b for b in bars if b["t"] < et_today] or bars[:-1]
    if len(hist_bars) >= 1 and meta.get("regularMarketPrice"):
        prev_close = hist_bars[-1]["c"]
        live_px = float(meta["regularMarketPrice"])
    else:
        prev_close = bars[-2]["c"]
        live_px = bars[-1]["c"]

    # 14日 ATR
    trs = []
    for i in range(max(1, len(hist_bars) - 14), len(hist_bars)):
        cur_b = hist_bars[i]
        p_c = hist_bars[i - 1]["c"]
        tr = max(cur_b["h"] - cur_b["l"], abs(cur_b["h"] - p_c), abs(cur_b["l"] - p_c))
        trs.append(tr)
    atr14 = sum(trs) / float(len(trs)) if trs else 0.0
    avg_vol = sum(b["v"] for b in hist_bars[-15:]) / float(max(1, len(hist_bars[-15:])))
    today_vol = int(meta.get("regularMarketVolume") or bars[-1]["v"] or 0)
    return {
        "price": float(live_px),
        "prevClose": float(prev_close),
        "atr14": float(atr14),
        "vol": today_vol,
        "avgVol": float(avg_vol),
    }


def scan_intraday_big_options(sym, yahoo_sess):
    """扫描盘中单合约大额期权异动（volume >= 800 且估算权利金 >= $80,000）。"""
    if not yahoo_sess or not yahoo_sess[1]:
        return []
    opener, crumb = yahoo_sess
    try:
        u1 = f"https://query1.finance.yahoo.com/v7/finance/options/{urllib.parse.quote(sym)}?crumb={urllib.parse.quote(crumb)}"
        d1 = json.loads(opener.open(u1, timeout=6).read().decode("utf-8"))
        res = (d1.get("optionChain") or {}).get("result") or []
        if not res:
            return []
        exps = res[0].get("expirationDates") or []
        first_opt = (res[0].get("options") or [None])[0]
        if not exps or not first_opt:
            return []
    except Exception:
        return []

    hits = []
    for idx, ts in enumerate(exps[:4]):
        exp_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
        if idx == 0:
            opt_obj = first_opt
        else:
            try:
                u2 = f"https://query1.finance.yahoo.com/v7/finance/options/{urllib.parse.quote(sym)}?date={ts}&crumb={urllib.parse.quote(crumb)}"
                d2 = json.loads(opener.open(u2, timeout=6).read().decode("utf-8"))
                o_list = (((d2.get("optionChain") or {}).get("result") or [{}])[0]).get("options") or []
                if not o_list:
                    continue
                opt_obj = o_list[0]
            except Exception:
                continue

        for side, arr in (("C", opt_obj.get("calls") or []), ("P", opt_obj.get("puts") or [])):
            for c in arr:
                vol = int(c.get("volume") or 0)
                if vol < 800:
                    continue
                last_px = float(c.get("lastPrice") or 0)
                bid = float(c.get("bid") or 0)
                ask = float(c.get("ask") or 0)
                ref_px = last_px if last_px > 0 else ((bid + ask) / 2.0 if ask > 0 else 0.0)
                notional = vol * ref_px * 100.0
                if notional >= 80000.0:
                    hits.append({
                        "exp": exp_dt,
                        "side": side,
                        "strike": float(c.get("strike") or 0),
                        "vol": vol,
                        "px": ref_px,
                        "notional": notional,
                        "iv": round(float(c.get("impliedVolatility") or 0) * 100.0, 1),
                    })
    hits.sort(key=lambda x: x["notional"], reverse=True)
    return hits


def run_intraday_sentinel(
    portfolio,
    config,
    access_token,
    processed_ids,
    send_pushplus_fn=None,
    append_log_fn=None,
    recent_official_syms=None,
    force=False,
    opt_interval_sec=3600,
):
    """盘中定时运行：检查正股无公告突发异动与期权大单爆量。"""
    global _LAST_OPT_SCAN_TS
    in_mkt, et_date = is_regular_market_hours()
    if not in_mkt and not force:
        return {"skipped": "outside_regular_hours", "triggered": []}

    push_token = (config.get("PUSHPLUS_TOKEN") or "").strip()
    now_ts = time.time()
    do_opt_scan = (now_ts - _LAST_OPT_SCAN_TS >= opt_interval_sec)
    if force and _LAST_OPT_SCAN_TS == 0.0:
        do_opt_scan = True
    yahoo_sess = _get_yahoo_session() if do_opt_scan else (None, None)
    if do_opt_scan and yahoo_sess and yahoo_sess[1]:
        _LAST_OPT_SCAN_TS = now_ts

    recent_official_syms = set(s.upper() for s in (recent_official_syms or []))
    triggered = []

    for stock in portfolio:
        sym = str(stock.get("ticker") or "").upper().strip()
        if not sym:
            continue

        # 1. 盘中无公告急涨/急跌哨兵
        try:
            q = fetch_intraday_quote_and_atr14(sym)
        except Exception:
            q = None
        if q and q["prevClose"] > 0:
            diff = q["price"] - q["prevClose"]
            chg_pct = diff / q["prevClose"] * 100.0
            atr_hit = q["atr14"] > 0 and abs(diff) >= 2.5 * q["atr14"] and abs(chg_pct) >= 5.0
            pct_hit = abs(chg_pct) >= 8.0
            if (pct_hit or atr_hit) and sym not in recent_official_syms:
                dir_tag = "UP" if chg_pct >= 0 else "DN"
                ev_id = f"intraday_px_{sym}_{et_date}_{dir_tag}"
                if ev_id not in processed_ids:
                    dir_cn = "急涨" if chg_pct >= 0 else "急跌"
                    vol_mult = (q["vol"] / q["avgVol"]) if q["avgVol"] > 0 else 1.0
                    bj_now = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
                    p_title = f"⚡【盘中异动】{sym} 无公告{dir_cn} {abs(chg_pct):.1f}%（现价 ${q['price']:.2f}）"
                    p_html = (
                        f"<div style='font-family:sans-serif;line-height:1.65;font-size:14px;'>"
                        f"<p style='margin:0 0 6px;'><b>{html.escape(p_title)}</b></p>"
                        f"<p style='font-size:12.5px;color:#475569;margin:0 0 8px;'>🕒 发布时间：{bj_now} 北京时间 ｜ 📡 信源：Yahoo Finance 实时行情</p>"
                        f"<p>前收：<b>${q['prevClose']:.2f}</b> → 盘中：<b>${q['price']:.2f}</b>（{chg_pct:+.1f}%）<br>"
                        f"波动幅度约 <b>{(abs(diff)/q['atr14']):.1f}× ATR14</b>，当前成交量 {q['vol']:,} 股（约 {vol_mult:.1f}× 日均）。</p>"
                        f"<p style='background:#fef2f2;border-left:3px solid #dc2626;padding:8px 10px;'>"
                        f"💡 <b>交易提示：</b>当前未监测到今日官方公告，属盘中突发异动。请立即排查官网 IR、SEC 8-K、同靶点竞品快讯与期权盘面，警惕消息提前走漏，切忌盲目反向抄底或止损。</p>"
                        f"</div>"
                    )
                    if send_pushplus_fn and push_token:
                        send_pushplus_fn(push_token, p_title, p_html)
                    if append_log_fn and access_token:
                        bj_time = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
                        append_log_fn(access_token, [
                            bj_time, sym, f"Intraday {et_date}", "盘中异动哨兵", 8,
                            f"{p_title} | {vol_mult:.1f}x均量", "", f"https://finance.yahoo.com/quote/{sym}", ev_id
                        ])
                    processed_ids.add(ev_id)
                    triggered.append({"id": ev_id, "title": p_title})

        # 2. 盘中期权大单爆量哨兵
        if do_opt_scan and yahoo_sess and yahoo_sess[1]:
            hits = scan_intraday_big_options(sym, yahoo_sess)
            for h in hits[:1]:
                ev_id = f"intraday_opt_{sym}_{et_date}_{h['exp']}_{h['side']}{h['strike']:g}"
                if ev_id not in processed_ids:
                    side_cn = "看涨(Call)" if h["side"] == "C" else "看跌(Put)"
                    bj_now = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
                    p_title = f"⚡【盘中期权大单】{sym} {h['exp'][5:]} ${h['strike']:g}{h['side']} 成交 {h['vol']:,}张 (~${h['notional']/1000:.0f}K)"
                    p_html = (
                        f"<div style='font-family:sans-serif;line-height:1.65;font-size:14px;'>"
                        f"<p style='margin:0 0 6px;'><b>{html.escape(p_title)}</b></p>"
                        f"<p style='font-size:12.5px;color:#475569;margin:0 0 8px;'>🕒 发布时间：{bj_now} 北京时间 ｜ 📡 信源：Yahoo Finance 实时期权链</p>"
                        f"<p>标的：<b>{html.escape(sym)}</b> · 合约：<b>{html.escape(h['exp'])} ${h['strike']:g} {side_cn}</b><br>"
                        f"盘中成交量：<b>{h['vol']:,} 张</b> · 参考价：${h['px']:.2f} · 估算权利金：<b>~${h['notional']:,.0f}</b> · IV：{h['iv']}%</p>"
                        f"<p style='background:#fffbeb;border-left:3px solid #d97706;padding:8px 10px;'>"
                        f"💡 <b>交易提示：</b>单合约盘中大额放量。请注意该到期日是否覆盖重要临床/监管催化窗口；免费期权源不区分主买/主卖，请结合正股走势与摆盘交叉验证。</p>"
                        f"</div>"
                    )
                    if send_pushplus_fn and push_token:
                        send_pushplus_fn(push_token, p_title, p_html)
                    if append_log_fn and access_token:
                        bj_time = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
                        append_log_fn(access_token, [
                            bj_time, sym, f"Yahoo Options {et_date}", "盘中期权大单", 8,
                            p_title, "", f"https://finance.yahoo.com/quote/{sym}/options", ev_id
                        ])
                    processed_ids.add(ev_id)
                    triggered.append({"id": ev_id, "title": p_title})

    return {"skipped": None, "triggered": triggered}
