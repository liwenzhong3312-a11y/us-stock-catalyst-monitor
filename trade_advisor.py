#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
美股生物医药 100% 云端确定性交易风控与做 T 纪律引擎 (trade_advisor.py)
-----------------------------------------------------------------------
1. 读取已由 IBKR Flex Sync 自动同步至 Google Sheet Portfolio!E:F 的实盘持仓（均价、股数、权重）；
2. 零轻量模型幻觉：全部趋势闸门、下跌禁补仓、单票仓位上限（默认 25%）、做 T 价格带与参考股数
   均由确定性 Python 硬规则严格计算；
3. 美东盘前窗口 (08:40–09:28 ET) 自动推送 1 条当日实盘行动卡；
4. 美东常规盘中 (09:35–15:55 ET) 实时盯防 4 类纪律信号：
   - BREAK_20D_LOW（破 20 日新低 · 禁补仓警告，带 XBI 大盘共振防噪）
   - T_SELL_ZONE（触及高抛 / 反 T 减仓区）
   - T_BUY_ZONE（多头/震荡回踩低吸做 T 区，下跌通道/超重/当日官方公告时硬闸门拦截）
   - TREND_RECLAIM（尝试重返 20 日均线）
5. 支持本地运行 `python trade_advisor.py --dry-run` 预览真实持仓计算结果（不发微信、不写 Sheet）。
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request

import gemini_client

DEFAULT_MAX_SINGLE_WEIGHT_PCT = 25.0

_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_LAST_ADVISOR_RUN_TS = 0.0
_LAST_ADVISOR_MODE = ""


def _easter_sunday(year):
    """Meeus/Jones/Butcher 算法计算公历复活节星期日。"""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return datetime.date(year, month, day)


def _observed_fixed_holiday(year, month, day):
    d = datetime.date(year, month, day)
    if d.weekday() == 5:  # Saturday -> Friday
        return d - datetime.timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + datetime.timedelta(days=1)
    return d


def _nth_weekday(year, month, weekday, nth):
    first = datetime.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + datetime.timedelta(days=offset + (nth - 1) * 7)


def _last_weekday(year, month, weekday):
    if month == 12:
        nxt = datetime.date(year + 1, 1, 1)
    else:
        nxt = datetime.date(year, month + 1, 1)
    last_day = nxt - datetime.timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - datetime.timedelta(days=offset)


def get_nyse_holidays_for_year(year):
    """返回指定年份 NYSE 法定休市日集合（含周末顺延）。"""
    holidays = set()
    # 元旦（含次年元旦落在周六导致本年 12/31 休市的情况）
    holidays.add(_observed_fixed_holiday(year, 1, 1))
    next_ny = _observed_fixed_holiday(year + 1, 1, 1)
    if next_ny.year == year:
        holidays.add(next_ny)
    # 马丁·路德·金纪念日：1 月第 3 个周一
    holidays.add(_nth_weekday(year, 1, 0, 3))
    # 总统日：2 月第 3 个周一
    holidays.add(_nth_weekday(year, 2, 0, 3))
    # 耶稣受难日：复活节前周五
    holidays.add(_easter_sunday(year) - datetime.timedelta(days=2))
    # 阵亡将士纪念日：5 月最后一个周一
    holidays.add(_last_weekday(year, 5, 0))
    # 六月节：6/19（2022 年起纳入 NYSE 休市）
    if year >= 2022:
        holidays.add(_observed_fixed_holiday(year, 6, 19))
    # 独立日：7/4
    holidays.add(_observed_fixed_holiday(year, 7, 4))
    # 劳动节：9 月第 1 个周一
    holidays.add(_nth_weekday(year, 9, 0, 1))
    # 感恩节：11 月第 4 个周四
    holidays.add(_nth_weekday(year, 11, 3, 4))
    # 圣诞节：12/25
    holidays.add(_observed_fixed_holiday(year, 12, 25))
    return holidays


def is_nyse_holiday(et_date_obj):
    if not isinstance(et_date_obj, datetime.date):
        raise TypeError("et_date_obj must be a datetime.date")
    return et_date_obj in get_nyse_holidays_for_year(et_date_obj.year)


def is_premarket_card_window(now_utc=None):
    """美东工作日非休市 08:40–09:28 ET（盘前行动卡推送窗）。"""
    et = gemini_client.eastern_now(now_utc)
    d = et.date()
    if et.weekday() >= 5 or is_nyse_holiday(d):
        return False, d.strftime("%Y-%m-%d")
    hm = et.hour * 60 + et.minute
    return (8 * 60 + 40 <= hm <= 9 * 60 + 28), d.strftime("%Y-%m-%d")


def is_intraday_advisor_window(now_utc=None):
    """美东工作日非休市 09:35–15:55 ET（盘中实时纪律窗）。"""
    et = gemini_client.eastern_now(now_utc)
    d = et.date()
    if et.weekday() >= 5 or is_nyse_holiday(d):
        return False, d.strftime("%Y-%m-%d")
    hm = et.hour * 60 + et.minute
    return (9 * 60 + 35 <= hm <= 15 * 60 + 55), d.strftime("%Y-%m-%d")


def _parse_positive_float(val):
    s = re.sub(r"[\$,\s]", "", str(val or "").strip())
    if not s or s in ("未设置", "-", "--", "N/A", "NONE"):
        return None
    try:
        v = float(s)
        return v if v > 0 else None
    except Exception:
        return None


def parse_ibkr_position(stock):
    """从 Portfolio 行解析 IBKR 实盘持仓信息，过滤纯观察标的。"""
    ticker = str(stock.get("ticker") or "").upper().strip()
    company_clean = str(stock.get("company_clean") or stock.get("company") or ticker).strip()
    pos_note = str(stock.get("pos_note") or "").strip()
    avg_cost = _parse_positive_float(stock.get("avg_cost"))

    shares = None
    m_sh = re.search(r"([\d,]+(?:\.\d+)?)\s*(?:股|shares?)", pos_note, re.IGNORECASE)
    if m_sh:
        try:
            v = float(m_sh.group(1).replace(",", ""))
            if v > 0:
                shares = v
        except Exception:
            shares = None

    weight_pct = None
    m_wt = re.search(r"([\d,]+(?:\.\d+)?)\s*%", pos_note)
    if m_wt:
        try:
            v = float(m_wt.group(1).replace(",", ""))
            if v > 0:
                weight_pct = v
        except Exception:
            weight_pct = None

    is_holding = bool(
        (shares is not None and shares > 0)
        or (
            avg_cost is not None
            and avg_cost > 0
            and ("IBKR" in pos_note.upper() or weight_pct is not None)
        )
    )
    return {
        "ticker": ticker,
        "company_clean": company_clean,
        "avg_cost": avg_cost,
        "shares": shares,
        "weight_pct": weight_pct,
        "pos_note": pos_note,
        "is_holding": is_holding,
    }


def _calc_rsi14(closes):
    if len(closes) < 15:
        return None
    gains = []
    losses = []
    for i in range(len(closes) - 14, len(closes)):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains.append(diff)
            losses.append(0.0)
        else:
            gains.append(0.0)
            losses.append(-diff)
    avg_gain = sum(gains) / 14.0
    avg_loss = sum(losses) / 14.0
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 1)


def compute_technical_indicators(bars, meta=None, et_today=None):
    """基于日线柱列表与 meta 计算全量技术面指标（纯函数，便于单测）。"""
    if not bars or len(bars) < 2:
        return None
    meta = meta or {}
    if not et_today:
        et_today = gemini_client.eastern_now().strftime("%Y-%m-%d")

    hist_bars = [b for b in bars if b["t"] < et_today] or bars[:-1]
    if not hist_bars:
        return None

    prev_close = float(hist_bars[-1]["c"])
    reg_px = meta.get("regularMarketPrice")
    if reg_px is not None and float(reg_px) > 0:
        price = float(reg_px)
    else:
        price = float(bars[-1]["c"])

    pm_raw = meta.get("preMarketPrice")
    premarket_price = float(pm_raw) if pm_raw is not None and float(pm_raw) > 0 else None
    premarket_chg_pct = (
        round((premarket_price - prev_close) / prev_close * 100.0, 2)
        if premarket_price and prev_close > 0
        else None
    )

    today_bars = [b for b in bars if b["t"] == et_today]
    t_bar = today_bars[-1] if today_bars else bars[-1]
    today_high = float(meta.get("regularMarketDayHigh") or t_bar["h"])
    today_low = float(meta.get("regularMarketDayLow") or t_bar["l"])
    today_open = float(meta.get("regularMarketDayOpen") or t_bar.get("o") or prev_close)
    today_vol = int(meta.get("regularMarketVolume") or t_bar.get("v") or 0)

    closes = [b["c"] for b in hist_bars]
    sma20 = sum(closes[-20:]) / 20.0 if len(closes) >= 20 else (sum(closes) / len(closes))
    sma50 = sum(closes[-50:]) / 50.0 if len(closes) >= 50 else None
    sma200 = (
        sum(closes[-200:]) / float(min(200, len(closes)))
        if len(closes) >= 120
        else None
    )

    ma20_slope_5d_pct = None
    if len(closes) >= 25:
        sma20_5d_ago = sum(closes[-25:-5]) / 20.0
        if sma20_5d_ago > 0:
            ma20_slope_5d_pct = round((sma20 - sma20_5d_ago) / sma20_5d_ago * 100.0, 2)

    trs = []
    for i in range(max(1, len(hist_bars) - 14), len(hist_bars)):
        cur_b = hist_bars[i]
        p_c = hist_bars[i - 1]["c"]
        trs.append(max(cur_b["h"] - cur_b["l"], abs(cur_b["h"] - p_c), abs(cur_b["l"] - p_c)))
    atr14 = (sum(trs) / float(len(trs))) if trs else 0.0
    atr14_pct = round((atr14 / price * 100.0), 2) if price > 0 else 0.0

    w20 = hist_bars[-20:]
    high20 = max(b["h"] for b in w20)
    low20 = min(b["l"] for b in w20)
    w60 = hist_bars[-60:]
    high60 = max(b["h"] for b in w60)
    low60 = min(b["l"] for b in w60)
    drawdown_60d_pct = round((price - high60) / high60 * 100.0, 2) if high60 > 0 else 0.0
    rsi14 = _calc_rsi14(closes)

    vol_bars = hist_bars[-15:]
    avg_vol_15d = sum(b["v"] for b in vol_bars) / float(max(1, len(vol_bars)))
    rel_vol = round(today_vol / avg_vol_15d, 2) if avg_vol_15d > 0 else None

    return {
        "price": round(price, 4),
        "prev_close": round(prev_close, 4),
        "premarket_price": round(premarket_price, 4) if premarket_price else None,
        "premarket_chg_pct": premarket_chg_pct,
        "today_high": round(today_high, 4),
        "today_low": round(today_low, 4),
        "today_open": round(today_open, 4),
        "today_vol": today_vol,
        "avg_vol_15d": round(avg_vol_15d, 1),
        "rel_vol": rel_vol,
        "sma20": round(sma20, 4) if sma20 is not None else None,
        "sma50": round(sma50, 4) if sma50 is not None else None,
        "sma200": round(sma200, 4) if sma200 is not None else None,
        "ma20_slope_5d_pct": ma20_slope_5d_pct,
        "atr14": round(atr14, 4),
        "atr14_pct": atr14_pct,
        "high20": round(high20, 4),
        "low20": round(low20, 4),
        "high60": round(high60, 4),
        "low60": round(low60, 4),
        "drawdown_60d_pct": drawdown_60d_pct,
        "rsi14": rsi14,
    }


def fetch_technical_snapshot(sym, timeout=8):
    """拉取 6 个月日线数据并计算技术面指标。"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=6mo&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": _CHROME_UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        d = json.loads(resp.read().decode("utf-8", errors="replace"))
    res = ((d.get("chart") or {}).get("result") or [None])[0]
    if not res:
        return None
    meta = res.get("meta") or {}
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    ts_list = res.get("timestamp") or []
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []

    bars = []
    for idx, (t, h, l, c, v) in enumerate(zip(ts_list, highs, lows, closes, vols)):
        if h is None or l is None or c is None:
            continue
        o_val = opens[idx] if idx < len(opens) and opens[idx] is not None else c
        dt_str = gemini_client.eastern_now(
            datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc)
        ).strftime("%Y-%m-%d")
        bars.append({
            "t": dt_str,
            "o": float(o_val),
            "h": float(h),
            "l": float(l),
            "c": float(c),
            "v": int(v or 0),
        })
    return compute_technical_indicators(bars, meta=meta)


def fetch_upcoming_catalysts(sym, et_today_date, timeout=4):
    """尝试从研究台读取未来 14 天内未落地的二元催化剂事件（异常静默返回空）。"""
    try:
        import desk_bridge
        if not desk_bridge.is_enabled():
            return []
        ctx = desk_bridge.get_ticker_context(sym, timeout=timeout) or {}
    except Exception:
        return []

    upcoming = []
    for cat in (ctx.get("catalysts") or []):
        status = str(cat.get("status") or "").strip()
        if status in ("已落地", "已完成", "取消"):
            continue
        date_str = str(cat.get("date") or cat.get("dt") or "")
        m = re.search(r"(\d{4}-\d{2}-\d{2})", date_str)
        if not m:
            continue
        try:
            cat_dt = datetime.date.fromisoformat(m.group(1))
        except Exception:
            continue
        days_left = (cat_dt - et_today_date).days
        if 0 <= days_left <= 14:
            title = str(cat.get("title") or cat.get("name") or cat.get("drug") or "二元催化剂").strip()
            upcoming.append({"title": title[:48], "date": m.group(1), "days_left": days_left})
    upcoming.sort(key=lambda x: x["days_left"])
    return upcoming


def _calc_trim_shares(shares, weight_pct, max_weight_pct):
    if not shares or shares <= 0 or not weight_pct or weight_pct <= max_weight_pct:
        return 0
    raw = shares * (weight_pct - max_weight_pct) / weight_pct
    if shares >= 100:
        trimmed = int(round(raw / 5.0) * 5)
    else:
        trimmed = int(round(raw))
    trimmed = max(1, trimmed)
    if trimmed >= shares:
        trimmed = max(1, int(shares) - 1)
    return trimmed


def _calc_t_shares(shares):
    if not shares or shares <= 0:
        return 0
    if shares >= 200:
        t = int(round(shares * 0.20 / 10.0) * 10)
        t = max(10, t)
    elif shares >= 20:
        t = int(round(shares * 0.25 / 5.0) * 5)
        t = max(5, t)
    else:
        t = max(1, int(round(shares * 0.25)))
    return min(int(shares), t)


def evaluate_holding_rules(pos, tech, max_single_weight_pct=DEFAULT_MAX_SINGLE_WEIGHT_PCT, upcoming_catalysts=None):
    """确定性 Python 交易风控与做 T 规则引擎（纯函数）。"""
    sym = pos["ticker"]
    price = float(tech["price"])
    prev_close = float(tech["prev_close"])
    day_chg_pct = ((price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0

    avg_cost = pos.get("avg_cost")
    shares = pos.get("shares")
    weight_pct = pos.get("weight_pct")
    pnl_pct = ((price - avg_cost) / avg_cost * 100.0) if avg_cost else None

    overweight = (weight_pct is not None and weight_pct >= float(max_single_weight_pct))
    trim_shares = _calc_trim_shares(shares, weight_pct, float(max_single_weight_pct)) if overweight else 0

    sma20 = tech.get("sma20")
    sma50 = tech.get("sma50")
    low20 = tech.get("low20")
    low60 = tech.get("low60")
    slope = tech.get("ma20_slope_5d_pct")
    dd60 = tech.get("drawdown_60d_pct")

    is_below_ma20 = (sma20 is not None and price < sma20)
    is_below_ma50 = (sma50 is not None and price < sma50)
    is_above_ma20 = (sma20 is not None and price > sma20)
    is_above_ma50 = (sma50 is None or price > sma50)

    is_down = (
        is_below_ma20
        and is_below_ma50
        and ((slope is not None and slope < 0) or (dd60 is not None and dd60 <= -20.0))
    )

    if is_down and (
        (low20 is not None and price < low20)
        or (dd60 is not None and dd60 <= -30.0)
        or (pnl_pct is not None and pnl_pct <= -20.0)
    ):
        regime = "DEEP_DOWNTREND"
        regime_label = "🚨 深度下跌破位"
        risk_rank = 0
    elif is_down:
        regime = "DOWNTREND"
        regime_label = "🔴 空头下跌通道"
        risk_rank = 1
    elif is_above_ma20 and is_above_ma50 and (slope is None or slope >= -0.5):
        regime = "UPTREND"
        regime_label = "🟢 多头趋势"
        risk_rank = 3
    else:
        regime = "RANGE"
        regime_label = "🟡 震荡整理"
        risk_rank = 2

    if overweight:
        risk_rank = min(risk_rank, 1)

    upcoming_catalysts = list(upcoming_catalysts or [])
    block_reasons = []
    if regime in ("DOWNTREND", "DEEP_DOWNTREND"):
        block_reasons.append("处于空头下跌通道（跌破20/50日线），严禁左侧补仓摊低成本")
    if overweight:
        block_reasons.append(
            f"单票仓位 {weight_pct:.1f}% 超 {float(max_single_weight_pct):.0f}% 红线，只减不加（需高抛约 {trim_shares} 股降至红线内）"
        )
    if upcoming_catalysts:
        first_c = upcoming_catalysts[0]
        block_reasons.append(
            f"14日内临近二元催化剂（{first_c['title']} {first_c['date']}），暂停低吸加仓防跳空风险"
        )
    add_allowed = (len(block_reasons) == 0)

    atr = max(float(tech.get("atr14") or 0.0), price * 0.025)
    t_shares = _calc_t_shares(shares)

    if low20 is not None and price >= low20 * 0.99:
        defense_price = round(low20, 2)
    else:
        fallback_def = min(low60 or (price - 1.5 * atr), price - 1.25 * atr)
        defense_price = round(max(0.01, fallback_def), 2)

    rebound_resistance = None
    if not add_allowed:
        mode = "REVERSE_T_OR_TRIM"
        mode_label = "仅反T高抛 / 借反弹降仓（禁止先买）"
        buy_zone = None
        sell_low = round(prev_close + 0.65 * atr, 2)
        sell_high = round(prev_close + 1.25 * atr, 2)
        sell_zone = (sell_low, sell_high)
        if sma20 is not None and price < sma20 and sma20 > prev_close * 1.01:
            rebound_resistance = round(sma20, 2)
        t_rule_text = (
            "禁止先买后卖；仅在急涨高抛区先卖出做减仓/反T，若回落 >=1.0×ATR 且不破新低最多接回一半，"
            "卖飞则直接当降仓执行，绝不追高接回。"
        )
    elif regime == "UPTREND":
        mode = "BI_DIRECTIONAL_T"
        mode_label = "多头双向做T（底仓不动，滚动20%）"
        buy_high = round(prev_close - 0.65 * atr, 2)
        buy_low = round(max(low20 or 0.0, prev_close - 1.15 * atr), 2)
        if buy_low > buy_high:
            buy_low = round(max(0.01, buy_high - 0.40 * atr), 2)
        sell_low = round(prev_close + 0.70 * atr, 2)
        sell_high = round(prev_close + 1.35 * atr, 2)
        buy_zone = (buy_low, buy_high)
        sell_zone = (sell_low, sell_high)
        t_rule_text = (
            f"急跌至低吸区且稳在 ${defense_price:.2f} 上方试做正T，冲高至高抛区兑现；"
            f"若跌破防守线则暂停低吸，先卖没接回只等回踩 MA5/MA20 再接。"
        )
    else:
        mode = "RANGE_LIGHT_T"
        mode_label = "震荡轻仓做T（破防守线放弃接回）"
        buy_high = round(prev_close - 0.75 * atr, 2)
        buy_low = round(max(low20 or 0.0, prev_close - 1.25 * atr), 2)
        if buy_low > buy_high:
            buy_low = round(max(0.01, buy_high - 0.40 * atr), 2)
        sell_low = round(prev_close + 0.75 * atr, 2)
        sell_high = round(prev_close + 1.25 * atr, 2)
        buy_zone = (buy_low, buy_high)
        sell_zone = (sell_low, sell_high)
        t_rule_text = (
            f"震荡箱体仅用 <=20% 轻仓高抛低吸；严守 ${defense_price:.2f} 防守线，"
            f"先买没卖出去次日绝不补第二笔。"
        )

    return {
        "ticker": sym,
        "company_clean": pos["company_clean"],
        "price": round(price, 2),
        "prev_close": round(prev_close, 2),
        "day_chg_pct": round(day_chg_pct, 2),
        "premarket_price": round(tech["premarket_price"], 2) if tech.get("premarket_price") else None,
        "premarket_chg_pct": tech.get("premarket_chg_pct"),
        "avg_cost": round(avg_cost, 2) if avg_cost else None,
        "shares": shares,
        "weight_pct": weight_pct,
        "pnl_pct": round(pnl_pct, 1) if pnl_pct is not None else None,
        "overweight": overweight,
        "trim_shares": trim_shares,
        "max_single_weight_pct": float(max_single_weight_pct),
        "regime": regime,
        "regime_label": regime_label,
        "risk_rank": risk_rank,
        "add_allowed": add_allowed,
        "block_reasons": block_reasons,
        "upcoming_catalysts": upcoming_catalysts,
        "atr": round(atr, 2),
        "atr14": round(float(tech.get("atr14") or 0.0), 2),
        "atr14_pct": tech.get("atr14_pct"),
        "sma20": round(sma20, 2) if sma20 is not None else None,
        "sma50": round(sma50, 2) if sma50 is not None else None,
        "low20": round(low20, 2) if low20 is not None else None,
        "high20": round(tech["high20"], 2) if tech.get("high20") is not None else None,
        "drawdown_60d_pct": dd60,
        "rsi14": tech.get("rsi14"),
        "mode": mode,
        "mode_label": mode_label,
        "buy_zone": buy_zone,
        "sell_zone": sell_zone,
        "rebound_resistance": rebound_resistance,
        "defense_price": defense_price,
        "t_shares": t_shares,
        "t_rule_text": t_rule_text,
    }


def _format_macro_banner(macro_snap, et_date):
    pulse = ""
    try:
        import macro_sentinel
        pulse = macro_sentinel.format_market_pulse_line(macro_snap) if macro_snap else ""
        cal = macro_sentinel.fetch_us_macro_calendar() or []
        today_evs = [ev["title"] for ev in cal if ev.get("et_str", "").startswith(et_date)]
        if today_evs:
            pulse = (pulse + " ｜ 今日宏观: " + " / ".join(today_evs[:2])).strip(" ｜")
    except Exception:
        pass
    return pulse or "XBI / 10Y 水位待盘中刷新"


def render_premarket_card_html(plans, et_date, macro_snap=None):
    """生成适合手机微信 PushPlus 阅读的盘前行动卡 HTML。"""
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    bj_str = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
    banner = _format_macro_banner(macro_snap, et_date)

    risk_cnt = sum(1 for p in plans if not p["add_allowed"])
    title = f"🧭【盘前行动卡 {et_date}】实盘{len(plans)}只 · 红线警示{risk_cnt}只"

    cards_html = []
    for p in plans:
        border_col = "#dc2626" if not p["add_allowed"] else ("#16a34a" if p["regime"] == "UPTREND" else "#d97706")
        bg_col = "#fef2f2" if p["regime"] == "DEEP_DOWNTREND" else ("#fff7ed" if not p["add_allowed"] else "#f8fafc")

        cost_txt = f"${p['avg_cost']:.2f}" if p["avg_cost"] else "未知"
        pnl_txt = f"{p['pnl_pct']:+.1f}%" if p["pnl_pct"] is not None else "N/A"
        sh_txt = f"{int(p['shares']) if p['shares'] and p['shares'].is_integer() else p['shares']}股" if p["shares"] else "未记股数"
        wt_txt = f"{p['weight_pct']:.1f}%" if p["weight_pct"] is not None else "未记仓位"
        pm_txt = ""
        if p["premarket_price"] is not None and p["premarket_chg_pct"] is not None:
            gap_flag = " ⚡显著跳空" if abs(p["premarket_chg_pct"]) >= 2.0 else ""
            pm_txt = f" ｜ 盘前 ${p['premarket_price']:.2f} ({p['premarket_chg_pct']:+.1f}%{gap_flag})"

        ma20_s = f"${p['sma20']:.2f}" if p["sma20"] is not None else "N/A"
        ma50_s = f"${p['sma50']:.2f}" if p["sma50"] is not None else "N/A"
        l20_s = f"${p['low20']:.2f}" if p["low20"] is not None else "N/A"

        sell_s = f"${p['sell_zone'][0]:.2f}–${p['sell_zone'][1]:.2f}"
        if p["rebound_resistance"]:
            sell_s += f"（MA20压制 ${p['rebound_resistance']:.2f}）"
        buy_s = f"${p['buy_zone'][0]:.2f}–${p['buy_zone'][1]:.2f}" if p["buy_zone"] else "🚫 禁止低吸/禁止补仓"
        t_sh_s = f"约 {p['t_shares']} 股" if p["t_shares"] > 0 else "轻仓试探"
        if p["overweight"] and p["trim_shares"] > 0:
            t_sh_s += f"（超重建议先减 >= {p['trim_shares']} 股）"

        reasons_html = ""
        if p["block_reasons"]:
            reasons_html = (
                "<p style='margin:4px 0 0;color:#b91c1c;font-size:12.5px;'><b>红线：</b>"
                + "；".join(html.escape(r) for r in p["block_reasons"])
                + "</p>"
            )

        cards_html.append(
            f"<div style='border-left:4px solid {border_col};background:{bg_col};padding:8px 10px;margin:8px 0;border-radius:4px;'>"
            f"<p style='margin:0 0 3px;font-size:14.5px;'><b>{html.escape(p['ticker'])}</b> ${p['price']:.2f}{html.escape(pm_txt)} ｜ {html.escape(p['regime_label'])}</p>"
            f"<p style='margin:0 0 3px;font-size:12.5px;color:#334155;'>持仓：{html.escape(sh_txt)}（{html.escape(wt_txt)}）｜ 成本 {cost_txt}（浮盈亏 {pnl_txt}）</p>"
            f"<p style='margin:0 0 3px;font-size:12px;color:#475569;'>均线/波动：MA20 {ma20_s} · MA50 {ma50_s} · 20日低 {l20_s} · ATR14 ${p['atr14']:.2f} ({p['atr14_pct']:.1f}%) · 60日回撤 {p['drawdown_60d_pct']:.1f}%</p>"
            f"<p style='margin:0 0 2px;font-size:12.5px;'><b>模式：</b>{html.escape(p['mode_label'])} ｜ <b>单次参考：</b>{html.escape(t_sh_s)}</p>"
            f"<p style='margin:0 0 2px;font-size:12.5px;'><b>高抛/反T区：</b>{html.escape(sell_s)} ｜ <b>低吸区：</b>{html.escape(buy_s)} ｜ <b>防守线：</b>${p['defense_price']:.2f}</p>"
            f"{reasons_html}"
            f"</div>"
        )

    body = (
        f"<div style='font-family:sans-serif;line-height:1.6;font-size:13.5px;'>"
        f"<p style='margin:0 0 4px;'><b>{html.escape(title)}</b></p>"
        f"<p style='margin:0 0 8px;font-size:12px;color:#475569;'>🕒 {bj_str} 北京时间 ｜ 📡 {html.escape(banner)}</p>"
        + "".join(cards_html)
        + "<div style='background:#f1f5f9;border-left:3px solid #334155;padding:7px 10px;margin-top:8px;font-size:12px;color:#1e293b;'>"
        "<b>📌 隔夜多日做 T 应急铁律：</b><br/>"
        "1) 先买没卖出去：次日<b>绝不补第二笔</b>；若跌破防守线，反抽微亏/平本先还仓位。<br/>"
        "2) 先卖没接回来：超重或下跌通道股卖飞就是减仓成功，<b>绝不追高</b>；多头轻仓股仅等回踩 MA5/MA20 再接。"
        "</div></div>"
    )
    return title, body


def render_premarket_card_text(plans, et_date, macro_snap=None):
    """生成纯文本版盘前行动卡（供 --dry-run 终端清晰预览）。"""
    banner = _format_macro_banner(macro_snap, et_date)
    lines = [
        f"=== 盘前行动卡 ({et_date} ET) | 实盘 {len(plans)} 只 ===",
        f"宏观水位: {banner}",
        "-" * 72,
    ]
    for p in plans:
        pm_txt = (
            f" | 盘前 ${p['premarket_price']:.2f} ({p['premarket_chg_pct']:+.1f}%)"
            if p["premarket_price"] is not None and p["premarket_chg_pct"] is not None
            else ""
        )
        cost_txt = f"${p['avg_cost']:.2f}" if p["avg_cost"] else "未知"
        pnl_txt = f"{p['pnl_pct']:+.1f}%" if p["pnl_pct"] is not None else "N/A"
        wt_txt = f"{p['weight_pct']:.1f}%" if p["weight_pct"] is not None else "N/A"
        sh_txt = f"{int(p['shares'])}" if p["shares"] and float(p["shares"]).is_integer() else str(p["shares"])
        ma20_s = f"${p['sma20']:.2f}" if p["sma20"] is not None else "N/A"
        ma50_s = f"${p['sma50']:.2f}" if p["sma50"] is not None else "N/A"
        l20_s = f"${p['low20']:.2f}" if p["low20"] is not None else "N/A"
        buy_s = f"${p['buy_zone'][0]:.2f}-${p['buy_zone'][1]:.2f}" if p["buy_zone"] else "禁止低吸/禁止补仓"
        sell_s = f"${p['sell_zone'][0]:.2f}-${p['sell_zone'][1]:.2f}"
        if p["rebound_resistance"]:
            sell_s += f" (MA20压制 ${p['rebound_resistance']:.2f})"
        lines.append(
            f"[{p['ticker']}] 现价 ${p['price']:.2f}{pm_txt} | {p['regime_label']} | 持仓 {sh_txt}股 ({wt_txt}) | 成本 {cost_txt} ({pnl_txt})"
        )
        lines.append(
            f"  均线: MA20={ma20_s} MA50={ma50_s} 20日低={l20_s} ATR14=${p['atr14']:.2f}({p['atr14_pct']:.1f}%) 60日回撤={p['drawdown_60d_pct']:.1f}% RSI14={p['rsi14']}"
        )
        lines.append(
            f"  策略: {p['mode_label']} | 建议单次 {p['t_shares']} 股"
            + (f" (超重需先减>={p['trim_shares']}股)" if p["overweight"] else "")
        )
        lines.append(f"  区间: 高抛/反T {sell_s} | 低吸 {buy_s} | 防守线 ${p['defense_price']:.2f}")
        if p["block_reasons"]:
            lines.append("  红线: " + "；".join(p["block_reasons"]))
        lines.append(f"  纪律: {p['t_rule_text']}")
        lines.append("")
    lines.append("隔夜做T铁律: 1) 先买被套绝不补第二笔; 2) 超重/下跌卖飞绝不追高接回。")
    return "\n".join(lines)


def maybe_send_premarket_action_card(
    plans,
    et_date,
    macro_snap,
    access_token,
    push_token,
    processed_ids,
    send_pushplus_fn=None,
    append_log_fn=None,
    force=False,
):
    """美东盘前窗口推送 1 条实盘行动卡并按日幂等去重。"""
    if not plans:
        return 0
    ev_id = f"TRADE_PREMARKET_{et_date}"
    if ev_id in processed_ids and not force:
        return 0

    title, html_body = render_premarket_card_html(plans, et_date, macro_snap=macro_snap)
    if send_pushplus_fn and push_token:
        send_pushplus_fn(push_token, title, html_body)
    processed_ids.add(ev_id)

    if append_log_fn and access_token:
        bj_now = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
        summary_lines = [
            f"{p['ticker']} ${p['price']:.2f} {p['regime']} {p['mode']}"
            + (f" trim={p['trim_shares']}" if p["overweight"] else "")
            for p in plans
        ]
        try:
            append_log_fn(access_token, [
                bj_now,
                "PORTFOLIO",
                f"TradeAdvisor {et_date}",
                "盘前行动卡",
                8,
                title + "\n" + " | ".join(summary_lines),
                "",
                "https://biotech-desk-neo664.web.app",
                ev_id,
            ])
        except Exception as ale:
            print(f"[WARN] append_log failed for {ev_id}: {ale}")
    return 1


def evaluate_intraday_triggers(plan, tech, macro_snap=None, recent_official_syms=None):
    """盘中 4 类硬规则纪律触发检测（纯函数）。"""
    sym = plan["ticker"]
    price = float(tech["price"])
    prev_close = float(tech["prev_close"])
    if prev_close <= 0:
        return []
    day_chg_pct = (price - prev_close) / prev_close * 100.0
    low20 = tech.get("low20")
    sma20 = tech.get("sma20")
    recent_official_syms = {str(s).upper().strip() for s in (recent_official_syms or [])}

    xbi_chg = None
    if macro_snap and isinstance(macro_snap.get("XBI"), dict):
        xbi_chg = macro_snap["XBI"].get("chgPct")

    triggers = []

    # 1. BREAK_20D_LOW：破 20 日新低 · 禁补仓警告
    if low20 is not None and price < low20 and day_chg_pct <= -2.5:
        beta_noise = False
        if xbi_chg is not None and float(xbi_chg) <= -3.0:
            alpha = day_chg_pct - float(xbi_chg)
            if alpha > -2.0 and day_chg_pct > -5.0:
                beta_noise = True
        if not beta_noise:
            triggers.append({
                "kind": "BREAK_20D_LOW",
                "title": f"🚨【破20日新低 · 禁补仓】{sym} ${price:.2f} ({day_chg_pct:+.1f}%)",
                "advice": (
                    f"已跌破过去 20 日低点 ${low20:.2f}。"
                    f"{'；'.join(plan['block_reasons']) if plan['block_reasons'] else '严格禁止下跌破位时抄底补仓，等待企稳重回均线再评估。'}"
                ),
            })

    # 2. T_SELL_ZONE：触及高抛 / 反 T 减仓区
    sell_low = plan["sell_zone"][0]
    if not plan["add_allowed"]:
        hit_sell = (price >= sell_low and day_chg_pct >= 2.5) or (
            sma20 is not None and prev_close < sma20 and price >= sma20 * 0.99 and day_chg_pct >= 3.0
        )
        if hit_sell:
            trim_hint = f"（当前超重，优先高抛减仓 >= {plan['trim_shares']} 股）" if plan["overweight"] and plan["trim_shares"] > 0 else f"（参考反T高抛 {plan['t_shares']} 股）"
            triggers.append({
                "kind": "T_SELL_ZONE",
                "title": f"🟠【反T高抛 / 减仓区】{sym} ${price:.2f} ({day_chg_pct:+.1f}%)",
                "advice": (
                    f"已进入今日反T/减仓区（目标 >= ${sell_low:.2f}）{trim_hint}。"
                    f"严守先卖后买原则，若卖飞则直接当降仓处理，绝不追高接回。"
                ),
            })
    else:
        if price >= sell_low and day_chg_pct >= 3.5:
            triggers.append({
                "kind": "T_SELL_ZONE",
                "title": f"🟠【做T高抛兑现区】{sym} ${price:.2f} ({day_chg_pct:+.1f}%)",
                "advice": (
                    f"已触及今日做 T 高抛区（>= ${sell_low:.2f}），可高抛约 {plan['t_shares']} 股滚动兑现，"
                    f"保留底仓；若后续未回调至低吸区则勿追高。"
                ),
            })

    # 3. T_BUY_ZONE：多头/震荡回踩低吸做 T 区（严受三重硬闸门保护）
    if (
        plan["add_allowed"] is True
        and plan["buy_zone"] is not None
        and (low20 is None or price > low20 * 1.005)
        and sym not in recent_official_syms
    ):
        buy_low, buy_high = plan["buy_zone"]
        if price <= buy_high and day_chg_pct <= -3.0:
            triggers.append({
                "kind": "T_BUY_ZONE",
                "title": f"🟢【回踩低吸做T区】{sym} ${price:.2f} ({day_chg_pct:+.1f}%)",
                "advice": (
                    f"满足多头/震荡闸门且无当日官方利空，已进入低吸区（${buy_low:.2f}–${buy_high:.2f}），"
                    f"远离 20 日低点 ${low20 if low20 is not None else 0:.2f}。参考试做正T {plan['t_shares']} 股，"
                    f"严格控制次日若被套绝不补第二笔。"
                ),
            })

    # 4. TREND_RECLAIM：尝试重返 20 日均线
    if sma20 is not None and prev_close < sma20 and price >= sma20 * 1.015 and day_chg_pct >= 3.0:
        triggers.append({
            "kind": "TREND_RECLAIM",
            "title": f"✅【尝试重返20日线】{sym} ${price:.2f} ({day_chg_pct:+.1f}%)",
            "advice": (
                f"昨日仍在 20 日均线（${sma20:.2f}）下方，今日放量/强反弹站上 20 日线 +1.5%。"
                + (
                    f"注意单票仍超重（{plan['weight_pct']:.1f}%），反弹仍以先降仓为主。"
                    if plan["overweight"]
                    else "观察收盘能否稳住 MA20，若站稳且站上 MA50 可恢复双向做T。"
                )
            ),
        })

    return triggers


def check_intraday_trade_alerts(
    plans_with_tech,
    et_date,
    macro_snap,
    access_token,
    push_token,
    processed_ids,
    recent_official_syms=None,
    send_pushplus_fn=None,
    append_log_fn=None,
):
    """遍历实盘持仓检查盘中纪律触发，按 (日期, 股票, 信号类型) 去重推送并记入 Logs。"""
    sent_alerts = []
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    bj_str = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")

    xbi_q = (macro_snap or {}).get("XBI") or {}
    xbi_s = f"XBI {xbi_q['chgPct']:+.1f}%" if xbi_q.get("chgPct") is not None else "XBI N/A"

    for plan, tech in plans_with_tech:
        sym = plan["ticker"]
        hits = evaluate_intraday_triggers(
            plan, tech, macro_snap=macro_snap, recent_official_syms=recent_official_syms
        )
        for tr in hits:
            kind = tr["kind"]
            ev_id = f"TRADE_ALERT_{et_date}_{sym}_{kind}"
            if ev_id in processed_ids:
                continue

            wt_s = f"{plan['weight_pct']:.1f}%" if plan["weight_pct"] is not None else "N/A"
            cost_s = f"${plan['avg_cost']:.2f}" if plan["avg_cost"] else "N/A"
            pnl_s = f"{plan['pnl_pct']:+.1f}%" if plan["pnl_pct"] is not None else "N/A"
            body_html = (
                f"<div style='font-family:sans-serif;line-height:1.65;font-size:14px;'>"
                f"<p style='margin:0 0 6px;'><b>{html.escape(tr['title'])}</b></p>"
                f"<p style='margin:0 0 8px;font-size:12.5px;color:#475569;'>🕒 {bj_str} 北京时间 ｜ 📡 实盘纪律引擎（{html.escape(xbi_s)}）</p>"
                f"<p style='margin:0 0 6px;'>持仓：成本 {cost_s}（浮盈亏 {pnl_s}）｜ 仓位 {wt_s} ｜ 状态 {html.escape(plan['regime_label'])}</p>"
                f"<p style='background:#f8fafc;border-left:3px solid #0f172a;padding:8px 10px;'><b>💡 纪律执行：</b>{html.escape(tr['advice'])}</p>"
                f"</div>"
            )
            if send_pushplus_fn and push_token:
                send_pushplus_fn(push_token, tr["title"], body_html)
            processed_ids.add(ev_id)
            sent_alerts.append({"ticker": sym, "kind": kind, "title": tr["title"], "id": ev_id})

            if append_log_fn and access_token:
                bj_now = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
                try:
                    append_log_fn(access_token, [
                        bj_now,
                        sym,
                        f"TradeAdvisor {kind}",
                        "交易纪律",
                        8,
                        f"{tr['title']}\n{tr['advice']}",
                        "",
                        f"https://finance.yahoo.com/quote/{sym}",
                        ev_id,
                    ])
                except Exception as ale:
                    print(f"[WARN] append_log failed for {ev_id}: {ale}")
    return sent_alerts


def _resolve_max_weight(config):
    raw = str((config or {}).get("TRADE_MAX_SINGLE_WEIGHT_PCT") or "").strip()
    if raw:
        try:
            v = float(raw)
            if 5.0 <= v <= 100.0:
                return v
        except Exception:
            pass
    return DEFAULT_MAX_SINGLE_WEIGHT_PCT


def _build_holding_plans(portfolio, config, et_date, include_catalysts=True):
    holdings = []
    for s in (portfolio or []):
        pos = parse_ibkr_position(s)
        if pos["is_holding"]:
            holdings.append(pos)
    if not holdings:
        return [], {}

    max_wt = _resolve_max_weight(config)
    et_date_obj = datetime.date.fromisoformat(et_date)

    macro_snap = {}
    try:
        import macro_sentinel
        macro_snap = macro_sentinel.fetch_macro_market_snapshot(timeout=5) or {}
    except Exception:
        macro_snap = {}

    def _fetch_one(pos):
        sym = pos["ticker"]
        tech = fetch_technical_snapshot(sym, timeout=8)
        cats = fetch_upcoming_catalysts(sym, et_date_obj, timeout=4) if include_catalysts else []
        return pos, tech, cats

    plans_with_tech = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_fetch_one, p) for p in holdings]
        for fut in as_completed(futs):
            try:
                pos, tech, cats = fut.result()
                if tech:
                    plan = evaluate_holding_rules(
                        pos, tech, max_single_weight_pct=max_wt, upcoming_catalysts=cats
                    )
                    plans_with_tech.append((plan, tech))
            except Exception as fe:
                print(f"[WARN] TradeAdvisor fetch failed: {fe}")

    plans_with_tech.sort(key=lambda item: (item[0]["risk_rank"], -(item[0]["weight_pct"] or 0.0), item[0]["ticker"]))
    return plans_with_tech, macro_snap


def run_trade_advisor(
    portfolio,
    config,
    access_token,
    processed_ids,
    send_pushplus_fn=None,
    append_log_fn=None,
    recent_official_syms=None,
    force_premarket=False,
    force_intraday=False,
    now_utc=None,
):
    """交易风控与做 T 纪律引擎统一主入口（带严格时间窗与节流保护）。"""
    global _LAST_ADVISOR_RUN_TS, _LAST_ADVISOR_MODE

    if str((config or {}).get("TRADE_ADVISOR_ENABLED", "YES")).strip().upper() == "NO":
        return {"skipped": "disabled"}

    in_pre, et_date = is_premarket_card_window(now_utc)
    in_intra, _ = is_intraday_advisor_window(now_utc)
    do_pre = in_pre or force_premarket
    do_intra = in_intra or force_intraday

    if not do_pre and not do_intra:
        return {"skipped": "outside_window"}

    # 盘前窗幂等早退：今日行动卡已发且无需跑盘中，零网络请求立即返回
    if do_pre and not do_intra and f"TRADE_PREMARKET_{et_date}" in processed_ids and not force_premarket:
        return {"skipped": "premarket_already_sent"}

    now_ts = time.time()
    mode_tag = "pre" if do_pre else "intra"
    min_interval = 180 if do_pre else 600
    if not (force_premarket or force_intraday):
        if _LAST_ADVISOR_MODE == mode_tag and (now_ts - _LAST_ADVISOR_RUN_TS < min_interval):
            return {"skipped": "throttled"}

    _LAST_ADVISOR_RUN_TS = now_ts
    _LAST_ADVISOR_MODE = mode_tag

    plans_with_tech, macro_snap = _build_holding_plans(portfolio, config, et_date, include_catalysts=True)
    if not plans_with_tech:
        return {"skipped": "no_holdings"}

    push_token = str((config or {}).get("PUSHPLUS_TOKEN") or "").strip()
    pre_sent = 0
    intra_alerts = []

    if do_pre:
        plans = [p for p, _ in plans_with_tech]
        pre_sent = maybe_send_premarket_action_card(
            plans,
            et_date,
            macro_snap,
            access_token,
            push_token,
            processed_ids,
            send_pushplus_fn=send_pushplus_fn,
            append_log_fn=append_log_fn,
            force=force_premarket,
        )

    if do_intra:
        intra_alerts = check_intraday_trade_alerts(
            plans_with_tech,
            et_date,
            macro_snap,
            access_token,
            push_token,
            processed_ids,
            recent_official_syms=recent_official_syms,
            send_pushplus_fn=send_pushplus_fn,
            append_log_fn=append_log_fn,
        )

    return {
        "et_date": et_date,
        "holdings_evaluated": len(plans_with_tech),
        "premarket_sent": pre_sent,
        "intraday_alerts": intra_alerts,
    }


def _cli_main():
    parser = argparse.ArgumentParser(description="IBKR 实盘确定性交易风控与做 T 纪律预览")
    parser.add_argument("--dry-run", action="store_true", help="仅终端打印计算结果，不发微信、不写 Sheet")
    args = parser.parse_args()
    if not args.dry_run:
        print("请使用 --dry-run 运行本地预览（正式自动推送由 monitor.py 在云端调度）。")
        return 1

    import monitor
    access_token = monitor.get_google_access_token()
    config, portfolio, _, _ = monitor.load_sheet_state(access_token)
    et_date = gemini_client.eastern_now().strftime("%Y-%m-%d")
    plans_with_tech, macro_snap = _build_holding_plans(portfolio, config, et_date, include_catalysts=True)
    if not plans_with_tech:
        print("[INFO] Portfolio 中未发现已同步的 IBKR 实盘持仓。")
        return 0
    plans = [p for p, _ in plans_with_tech]
    print(render_premarket_card_text(plans, et_date, macro_snap=macro_snap))
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
