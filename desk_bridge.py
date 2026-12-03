#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Biotech Research Desk <-> US Stock Catalyst Monitor 实时云端桥接器
-----------------------------------------------------------------
设计铁律：
1. 纯 Python 标准库零外部依赖，绝不拖慢或破坏 GitHub Actions 现有环境。
2. 所有网络请求均设严格短超时（4~8s），外层全异常隔离：
   即使 Firebase 凭据失效或网络抖动，也绝不抛出异常影响微信 PushPlus 与 Sheet 主链路。
3. 严格遵守研究台《第 0 条严谨无损铁律》与先审后入原则：
   - 实时提醒（alerts）、公司公告（events）、一线专业媒体（media）去重后增量追加；
   - 重大结构化变动与云盘投研文献拆解一律写入 proposals/{id}（status="pending"），
     由用户在研究台前端「去审核」后确认写入，绝不覆盖本人判断或自动改写核心字段。
"""

import datetime
import hashlib
import json
import math
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID") or "biotech-desk-neo664"
DATABASE_ID = "(default)"
SPREADSHEET_ID = os.environ.get(
    "SPREADSHEET_ID", "1pIKfEy9UNPs32W5gBFJu3N5doqU-SKCvIBDjX-TMwGQ"
)

_TOKEN_CACHE = {"token": "", "exp": 0.0}
_TICKER_CACHE = {"ts": 0.0, "docs": {}, "comp_map": {}}
_BENCH_CACHE = {"ts": 0.0, "docs": {}}
_IR_HB_DATE = ""


def _ensure_local_proxy():
    if "HTTPS_PROXY" not in os.environ and "https_proxy" not in os.environ:
        try:
            with socket.create_connection(("127.0.0.1", 20808), timeout=0.3):
                os.environ["HTTPS_PROXY"] = "http://127.0.0.1:20808"
                os.environ["HTTP_PROXY"] = "http://127.0.0.1:20808"
        except OSError:
            pass


def _load_oauth_creds():
    raw = (os.environ.get("FIREBASE_OAUTH_JSON") or "").strip()
    if raw:
        try:
            c = json.loads(raw)
            if c.get("client_id") and c.get("client_secret") and c.get("refresh_token"):
                return c
        except Exception:
            return None
    return None


def is_enabled():
    if _load_oauth_creds():
        return True
    cfg_path = os.path.expanduser("~/.config/configstore/firebase-tools.json")
    return os.path.isfile(cfg_path)


def get_firestore_token(timeout=8):
    now = time.time()
    if _TOKEN_CACHE["token"] and now < _TOKEN_CACHE["exp"] - 120:
        return _TOKEN_CACHE["token"]

    _ensure_local_proxy()
    creds = _load_oauth_creds()
    if creds:
        data = urllib.parse.urlencode({
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
            "refresh_token": creds["refresh_token"],
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        tok = payload.get("access_token") or ""
        if not tok:
            raise RuntimeError("OAuth2 refresh returned empty access_token")
        _TOKEN_CACHE["token"] = tok
        _TOKEN_CACHE["exp"] = now + float(payload.get("expires_in", 3600))
        return tok

    cfg_path = os.path.expanduser("~/.config/configstore/firebase-tools.json")
    if os.path.isfile(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        tok = (cfg.get("tokens") or {}).get("access_token") or ""
        if tok:
            _TOKEN_CACHE["token"] = tok
            _TOKEN_CACHE["exp"] = now + 1800
            return tok

    raise RuntimeError("No Firebase OAuth credentials available")


def to_fs_val(v):
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return {"nullValue": None}
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, list):
        return {"arrayValue": {"values": [to_fs_val(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {str(k): to_fs_val(val) for k, val in v.items()}}}
    return {"stringValue": str(v)}


def from_fs_val(v):
    if not isinstance(v, dict):
        return v
    if "nullValue" in v:
        return None
    if "booleanValue" in v:
        return bool(v["booleanValue"])
    if "integerValue" in v:
        return int(v["integerValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "stringValue" in v:
        return v["stringValue"]
    if "timestampValue" in v:
        return v["timestampValue"]
    if "arrayValue" in v:
        return [from_fs_val(x) for x in (v["arrayValue"].get("values") or [])]
    if "mapValue" in v:
        fields = v["mapValue"].get("fields") or {}
        return {k: from_fs_val(val) for k, val in fields.items()}
    return None


def _fs_base_url():
    proj = os.environ.get("FIREBASE_PROJECT_ID") or PROJECT_ID
    return f"https://firestore.googleapis.com/v1/projects/{proj}/databases/{DATABASE_ID}/documents"


def _fs_request(url, method="GET", body=None, timeout=8):
    tok = get_firestore_token(timeout=timeout)
    headers = {"Authorization": f"Bearer {tok}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code == 401 and _load_oauth_creds():
            _TOKEN_CACHE["token"] = ""
            _TOKEN_CACHE["exp"] = 0.0
            tok2 = get_firestore_token(timeout=timeout)
            headers["Authorization"] = f"Bearer {tok2}"
            req2 = urllib.request.Request(url, data=body, method=method, headers=headers)
            with urllib.request.urlopen(req2, timeout=timeout) as resp2:
                return resp2.status, resp2.read().decode("utf-8")
        raise


def get_doc(col, doc_id, timeout=8):
    url = f"{_fs_base_url()}/{urllib.parse.quote(col)}/{urllib.parse.quote(doc_id)}"
    try:
        _, raw = _fs_request(url, timeout=timeout)
        item = json.loads(raw)
        fields = item.get("fields") or {}
        return {k: from_fs_val(v) for k, v in fields.items()}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def patch_doc(col, doc_id, data, timeout=8):
    url = f"{_fs_base_url()}/{urllib.parse.quote(col)}/{urllib.parse.quote(doc_id)}"
    body = json.dumps({"fields": {str(k): to_fs_val(v) for k, v in data.items()}}, ensure_ascii=False).encode("utf-8")
    status, _ = _fs_request(url, method="PATCH", body=body, timeout=timeout)
    return status


def delete_doc(col, doc_id, timeout=8):
    url = f"{_fs_base_url()}/{urllib.parse.quote(col)}/{urllib.parse.quote(doc_id)}"
    status, _ = _fs_request(url, method="DELETE", timeout=timeout)
    return status


def list_collection(col, timeout=8):
    docs = {}
    page_token = ""
    while True:
        qs = "pageSize=100" + (f"&pageToken={urllib.parse.quote(page_token)}" if page_token else "")
        url = f"{_fs_base_url()}/{urllib.parse.quote(col)}?{qs}"
        _, raw = _fs_request(url, timeout=timeout)
        payload = json.loads(raw)
        for item in payload.get("documents") or []:
            doc_id = item["name"].rsplit("/", 1)[-1]
            fields = item.get("fields") or {}
            docs[doc_id] = {k: from_fs_val(v) for k, v in fields.items()}
        page_token = payload.get("nextPageToken") or ""
        if not page_token:
            break
    return docs


def _refresh_caches(force=False, timeout=4):
    now = time.time()
    if not force and _TICKER_CACHE["docs"] and now - _TICKER_CACHE["ts"] < 600:
        return _TICKER_CACHE["docs"], _TICKER_CACHE["comp_map"]
    docs = list_collection("tickers", timeout=timeout)
    comp_map = {}
    for sym, t_doc in docs.items():
        for comp in (t_doc.get("competitors") or []):
            co = str(comp.get("company") or "").strip()
            asset = str(comp.get("asset") or "").strip()
            for kw in (co, asset):
                if not kw or len(kw) < 3:
                    continue
                for part in re.split(r"[,;/()（）\s]+", kw):
                    p = part.strip().upper()
                    if len(p) >= 3 and p not in ("INC", "LTD", "CORP", "PHARMA", "THERAPEUTICS", "BIOSCIENCES"):
                        comp_map.setdefault(p, set()).add(sym)
    # Explicit well-known RNAi/biotech competitor ticker links
    comp_map.setdefault("WVE", set()).add("ARWR")
    comp_map.setdefault("WAVE", set()).add("ARWR")
    comp_map.setdefault("IONS", set()).add("ARWR")
    comp_map.setdefault("IONIS", set()).add("ARWR")
    comp_map.setdefault("VDPHL01", set()).add("ABSI")
    _TICKER_CACHE["ts"] = now
    _TICKER_CACHE["docs"] = docs
    _TICKER_CACHE["comp_map"] = comp_map
    return docs, comp_map


def get_desk_ruler_context(ticker, timeout=4):
    """
    能力 A：从研究台读取已预设的 Beat / Meet / Miss 标尺与共享基准库对照，
    供 monitor.py 微信深度解读直接引用。任何异常或超时均静默返回空字符串。
    """
    if not is_enabled():
        return ""
    try:
        tk = str(ticker or "").upper().strip()
        docs, _ = _refresh_caches(timeout=timeout)
        t_doc = docs.get(tk)
        if not t_doc:
            return ""
        lines = []
        reads = ((t_doc.get("expect") or {}).get("reads")) or []
        for r in reads[:3]:
            cat = r.get("cat") or r.get("short") or "核心读出"
            lines.append(f"• 事件：{cat}")
            if r.get("co"):
                lines.append(f"  - 公司定调：{r['co']}")
            if r.get("sell"):
                lines.append(f"  - 卖方门槛：{r['sell']}")
            if r.get("beat"):
                lines.append(f"  - BEAT（超预期）：{r['beat']}")
            if r.get("meet"):
                lines.append(f"  - MEET（符合线）：{r['meet']}")
            if r.get("miss"):
                lines.append(f"  - MISS（不及线）：{r['miss']}")

        bench_id = t_doc.get("benchLib")
        if bench_id:
            now = time.time()
            if bench_id not in _BENCH_CACHE["docs"] or now - _BENCH_CACHE["ts"] > 1800:
                bdoc = get_doc("benchlib", bench_id, timeout=timeout)
                if bdoc:
                    _BENCH_CACHE["docs"][bench_id] = bdoc
                    _BENCH_CACHE["ts"] = now
            bdoc = _BENCH_CACHE["docs"].get(bench_id)
            if bdoc:
                unit = bdoc.get("unit") or ""
                brows = [row for row in (bdoc.get("rows") or []) if row.get("bench") or row.get("basis") == "相对安慰剂"][:5]
                if brows:
                    lines.append(f"• 共享基准库（{bdoc.get('name', bench_id)}，单位 {unit}）：")
                    for row in brows:
                        lines.append(f"  - {row.get('drug','')} ({row.get('tp','') or str(row.get('wk',''))+'周'}): {row.get('val','')} [{row.get('basis','')}] ({row.get('src','')})")

        cats = [c for c in (t_doc.get("catalysts") or []) if c.get("status") != "已发生" and c.get("owner") != "competitor"][:6]
        if cats:
            lines.append("• 研究台既有催化剂排期：")
            for c in cats:
                lines.append(f"  - 既有排期：{c.get('title','')} ｜ 原定显示时间：{c.get('label') or c.get('date') or '待定'}")

        if not lines:
            return ""
        return "【生科标的研究台 · 预设 Beat/Meet/Miss 判定标尺与既有排期】\n" + "\n".join(lines)
    except Exception:
        return ""


def _today_bj():
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")


def _norm(s):
    return re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", str(s or "").lower())


def _parse_json_safe(raw):
    """兼容 Gemini 返回的带 ```json ... ``` 包裹或前后附带说明文本的 JSON。"""
    txt = str(raw or "").strip()
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt)
    try:
        return json.loads(txt)
    except Exception:
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def _is_dup_item(existing_list, url, title, title_keys=("title",)):
    n_url = str(url or "").strip()
    n_tit = _norm(title)
    for item in (existing_list or [])[:40]:
        if n_url and n_url != "https://mail.google.com/mail/u/0/#inbox" and str(item.get("url") or "").strip() == n_url:
            return True
        for k in title_keys:
            if n_tit and _norm(item.get(k)) == n_tit:
                return True
    return False


def _map_alert_kind(ev, category):
    sec_mode = ev.get("sec_mode", "")
    if sec_mode == "form4" or "内部人" in str(category):
        return "内部人"
    if sec_mode == "s3_424b" or "融资" in str(category):
        return "融资"
    if ev.get("is_official"):
        return "公告"
    return "媒体"


def _is_pro_media(source_str):
    s = str(source_str or "")
    if any(k in s for k in ("Seeking Alpha", "TipRanks")):
        return False
    return any(k in s for k in ("STAT", "Endpoints", "Fierce", "BioCentury", "BioSpace", "FDA", "Clinical Trials Arena", "BioPharma Dive", "MedCity", "Nature", "BioWorld", "GEN"))


def sync_event_to_desk(ev, facts, deep_text="", call_gemini_fn=None, api_key="", timeout=8):
    """
    能力 B：事件在微信推送完成后，增量写入研究台 Firestore（alerts / events / media / proposals）。
    """
    if not is_enabled():
        return False
    stock = ev.get("stock") or {}
    tk = str(stock.get("ticker") or "").upper().strip()
    if not tk:
        return False

    docs, comp_map = _refresh_caches(timeout=4)
    bj_today = _today_bj()
    pub_dt = ev.get("published_at")
    ev_date = pub_dt.strftime("%Y-%m-%d") if hasattr(pub_dt, "strftime") else bj_today
    url = str(ev.get("url") or "").strip()
    title_cn = str(facts.get("title_cn") or ev.get("title") or "").strip()
    body_cn = str(facts.get("body_cn") or "").strip()
    category = str(facts.get("category") or "最新动态").strip()
    score = int(facts.get("impact_score") or 6)
    is_official = bool(ev.get("is_official"))
    sec_mode = ev.get("sec_mode", "")

    # 1. 若标的在研究台已建档
    if tk in docs:
        t_doc = get_doc("tickers", tk, timeout=timeout) or docs[tk]
        changed = False

        # (a) 写入未读提醒 alerts（官方事件或 score >= 7 重要媒体）
        if is_official or score >= 7:
            alerts = list(t_doc.get("alerts") or [])
            if not _is_dup_item(alerts, url, title_cn):
                kind = _map_alert_kind(ev, category)
                level = "高" if score >= 8 else "中"
                summary_snippet = re.sub(r"\s+", " ", (deep_text or body_cn)).strip()[:260]
                alerts.insert(0, {
                    "date": bj_today,
                    "kind": kind,
                    "level": level,
                    "read": "no",
                    "title": title_cn[:120],
                    "detail": f"【{ev.get('source', '')} · 评分 {score}/10】{summary_snippet}",
                    "url": url,
                })
                t_doc["alerts"] = alerts[:80]
                changed = True

        # (b) 官方公告写入 events（公司公告，严格采用 V2 detail + 五段式 docs 结构）
        if is_official:
            events = list(t_doc.get("events") or [])
            if not _is_dup_item(events, url, title_cn):
                if sec_mode in ("10q_10k",):
                    ev_type = "财报"
                elif sec_mode in ("s3_424b",):
                    ev_type = "融资"
                elif sec_mode in ("form4",):
                    ev_type = "内部人"
                elif sec_mode in ("8k_items", "general"):
                    ev_type = "SEC申报"
                elif any(k in category for k in ("临床",)) or re.search(r"(?i)\b(clinical|trial|phase\s*[123i]+|interim|topline|data|present|wcirdc|aha|easl|ash|asco)\b", ev.get("title", "")):
                    ev_type = "临床"
                elif any(k in category for k in ("监管",)):
                    ev_type = "监管"
                elif "业绩" in category:
                    ev_type = "财报"
                else:
                    ev_type = "公告"
                detail_txt = re.sub(r"\s+", " ", (deep_text or body_cn)).strip()[:600]
                src_short = str(ev.get("source") or "公司公告").split("|")[0].strip()[:32]
                doc_kind = f"SEC {ev.get('sec_form')}" if ev.get("sec_form") else "新闻稿"
                events.insert(0, {
                    "date": ev_date,
                    "type": ev_type,
                    "title": title_cn[:120],
                    "detail": detail_txt,
                    "url": url,
                    "docs": [f"{doc_kind} |  | {ev_date} | {src_short} | {url}"] if url else [],
                })
                t_doc["events"] = events[:100]
                mon = t_doc.setdefault("monitor", {})
                fetched = mon.setdefault("fetched", {})
                if sec_mode:
                    fetched["sec"] = bj_today
                else:
                    fetched["ir"] = bj_today
                changed = True

        # (c) 专业生科媒体写入 media（媒体舆情）
        elif _is_pro_media(ev.get("source")) and score >= 6:
            media_list = list(t_doc.get("media") or [])
            if not _is_dup_item(media_list, url, title_cn):
                outlet = str(ev.get("source") or "").replace("生科权威媒体：", "").replace("生科行业媒体：", "").replace(" RSS", "").strip()
                media_list.insert(0, {
                    "date": ev_date,
                    "outlet": outlet[:40],
                    "tier": "一线专业",
                    "title": title_cn[:120],
                    "sentiment": "正面" if score >= 8 and "利空" not in body_cn else ("负面" if "利空" in body_cn or "风险" in title_cn else "中性"),
                    "summary": re.sub(r"\s+", " ", body_cn).strip()[:300],
                    "url": url,
                    "full": "是" if ev.get("has_substantive_body") else "否",
                })
                t_doc["media"] = media_list[:80]
                mon = t_doc.setdefault("monitor", {})
                mon.setdefault("fetched", {})["media"] = bj_today
                changed = True

        # (c.5) 官方临床/会议/监管/财报重大公告 -> 自动联动更新既有催化剂排期（直接联动 01 结论卡 · 下一个关键事件）
        extra_warn_items = []
        is_cat_candidate = is_official and (
            score >= 7
            or any(k in category for k in ("临床", "监管", "事项预告", "合作", "业绩"))
            or bool(re.search(r"(?i)\b(present|data|readout|topline|interim|phase\s*[123i]+|pdufa|fda|snda|nda|bla|trial|conference|webinar)\b", ev.get("title", "")))
        )
        if is_cat_candidate and call_gemini_fn and api_key:
            cat_changed, cat_warns = _auto_link_catalyst_from_official_event(
                tk, t_doc, ev, facts, call_gemini_fn, api_key
            )
            if cat_changed:
                changed = True
            if cat_warns:
                extra_warn_items.extend(cat_warns)

        if changed:
            patch_doc("tickers", tk, t_doc, timeout=timeout)
            _TICKER_CACHE["docs"][tk] = t_doc

        # (d) 重大事件 / 7+ 分官方公告 / Form 4 / 融资申报 / SEC 红旗硬规则 -> 生成待审核提案 proposals
        redflag_items = _build_sec_redflag_items(ev, ev_date, title_cn, body_cn) + extra_warn_items
        should_propose = bool(redflag_items) or (is_official and (sec_mode in ("s3_424b", "form4") or score >= 7 or is_cat_candidate))
        if should_propose:
            _create_event_proposal(tk, t_doc, ev, facts, deep_text, call_gemini_fn, api_key, timeout=timeout, preset_items=redflag_items)
        return True

    # 2. 若不在研究台建档，检查是否为某研究台标的竞品（如 WVE -> ARWR）
    targets = set(comp_map.get(tk, set()))
    blob_up = f"{ev.get('title','')} {stock.get('company','')}".upper()
    for kw, syms in comp_map.items():
        if kw in blob_up:
            targets.update(syms)

    for target_sym in targets:
        if target_sym not in docs or score < 6:
            continue
        t_doc = get_doc("tickers", target_sym, timeout=timeout) or docs[target_sym]
        alerts = list(t_doc.get("alerts") or [])
        comp_title = f"[竞品 {tk}] {title_cn[:95]}"
        if not _is_dup_item(alerts, url, comp_title):
            alerts.insert(0, {
                "date": bj_today,
                "kind": "竞品",
                "level": "高" if score >= 8 else "中",
                "read": "no",
                "title": comp_title,
                "detail": f"关联竞品 {tk}（{stock.get('company','')}）最新动态：{re.sub(r'\\s+', ' ', body_cn)[:220]}",
                "url": url,
            })
            t_doc["alerts"] = alerts[:80]
            patch_doc("tickers", target_sym, t_doc, timeout=timeout)
    return True


def _normalize_insight_topic(text):
    t = str(text or "")
    if any(k in t for k in ("患者", "医生", "KOL", "依从")):
        return "医生与患者"
    if any(k in t for k in ("疗效", "终点", "p值", "ORR", "入组", "筛败")):
        return "疗效门槛"
    if any(k in t for k in ("竞品", "竞争", "Oxervate", "一线")):
        return "竞争格局"
    if any(k in t for k in ("安全", "给药", "剂量", "滴眼", "吸入")):
        return "安全与给药"
    if any(k in t for k in ("可信度", "延期", "兑现")):
        return "管理层可信度"
    return "商业化"


VALID_PROPOSAL_TARGETS = {
    "expect.views", "expect.reads", "expect.insights",
    "banks", "catalysts", "competitors", "compLog", "warn", "sources",
    "insiders", "inst.holders", "inst.overhang", "pipeline",
    "finance", "finance.quarters", "finance.raises", "finance.debt",
    "valuation", "management.people", "management.flags", "patent.items",
    "market.assumptions", "market.pains", "market.studies", "market.voices",
    "market.analogs", "market.gtm", "market.funnel",
    "mna.buyers", "mna.signals", "mna.comps",
}


def _to_opt_number(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return None if (math.isnan(val) or math.isinf(val)) else val
    s = str(val).strip()
    if not s or len(s) > 24:
        return None
    m = re.match(r"^\$?\s*(-?\d+(?:\.\d+)?)\s*(?:美元|USD|\$)?$", s, re.I)
    if not m:
        return None
    num = float(m.group(1))
    return int(num) if num.is_integer() else num


def _sanitize_view_fields(f, cat_fallback="", default_date="", default_src="", default_url=""):
    allowed = {
        "cat", "side", "src", "date", "venue", "eff", "frame", "args",
        "safety", "focus", "tone", "chg", "toneWhy", "diffStatus", "diffNote", "full", "url",
    }
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    if not out.get("cat") and cat_fallback:
        out["cat"] = cat_fallback
    if not out.get("args") and f and f.get("text"):
        out["args"] = str(f["text"]).strip()
    if out.get("side") not in ("公司", "投行", "买方 / KOL"):
        out["side"] = "投行" if "研报" in str(default_src or "") else "公司"
    if out.get("tone") not in ("极度乐观", "乐观", "中性", "谨慎", "悲观"):
        out.pop("tone", None)
    if out.get("chg") not in ("上调", "不变", "下调", "首次"):
        out.pop("chg", None)
    if default_src and not out.get("src"):
        out["src"] = default_src
    if default_date and not out.get("date"):
        out["date"] = default_date
    if out.get("full") not in ("是", "否（摘要 / 截图）"):
        out["full"] = "是"
    if default_url and not out.get("url"):
        out["url"] = default_url
    return out


def _sanitize_insight_fields(f, cat_fallback="", default_date="", default_src="", reason_fallback=""):
    allowed = {"topic", "claim", "evidence", "sowhat", "src", "date", "mod"}
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    if not out.get("claim"):
        out["claim"] = str((f or {}).get("title") or cat_fallback or "核心结论").strip()
    if not out.get("evidence") and (f or {}).get("ev"):
        out["evidence"] = str(f["ev"]).strip()
    if not out.get("evidence") and ((f or {}).get("reason") or reason_fallback):
        out["evidence"] = str((f or {}).get("reason") or reason_fallback).strip()
    if not out.get("sowhat") and (f or {}).get("take"):
        out["sowhat"] = str(f["take"]).strip()
    valid_topics = {"医生与患者", "疗效门槛", "竞争格局", "安全与给药", "商业化", "管理层可信度"}
    if out.get("topic") not in valid_topics:
        out["topic"] = _normalize_insight_topic(f"{out.get('claim','')} {out.get('evidence','')} {out.get('sowhat','')}")
    valid_mods = {"", "comp", "mkt", "bv", "ins", "warn", "thesis", "bench"}
    if out.get("mod") not in valid_mods:
        topic_mod_map = {"竞争格局": "comp", "商业化": "mkt", "管理层可信度": "ins"}
        out["mod"] = topic_mod_map.get(out["topic"], "")
    if default_src and not out.get("src"):
        out["src"] = default_src
    if default_date and not out.get("date"):
        out["date"] = default_date
    return out


def _sanitize_bank_fields(f, default_date="", default_url=""):
    allowed = {
        "date", "firm", "bullV", "bearV", "analyst", "action", "rating", "vsMe",
        "ptOld", "ptNew", "thesis", "assumptions", "pos", "peak", "peakBasis",
        "method", "basisSrc", "url",
    }
    raw = dict(f or {})
    out = {k: v for k, v in raw.items() if k in allowed and v not in (None, "")}
    if not out.get("firm"):
        return {}
    extra_assumptions = []
    for num_k, lbl in (("ptOld", "原目标价"), ("ptNew", "新目标价"), ("bullV", "牛市情景"), ("bearV", "熊市情景")):
        if num_k in out:
            raw_v = out[num_k]
            parsed_num = _to_opt_number(raw_v)
            if parsed_num is not None:
                out[num_k] = parsed_num
            else:
                out.pop(num_k, None)
                s_v = str(raw_v).strip()
                if num_k in ("bullV", "bearV") and s_v and s_v != "未说明":
                    extra_assumptions.append(f"{lbl}：{s_v}")
    if extra_assumptions:
        base_a = str(out.get("assumptions") or "").strip()
        joined = "；".join(extra_assumptions)
        out["assumptions"] = f"{base_a}；{joined}".strip("；") if base_a else joined

    valid_actions = {"催化剂观察", "首次覆盖", "上调评级", "下调评级", "重申", "上调目标价", "下调目标价", "停止覆盖"}
    act = str(out.get("action") or "").strip()
    if act in ("维持", "维持评级"):
        out["action"] = "重申"
    elif act and act not in valid_actions:
        out["action"] = "重申"
    if out.get("vsMe") not in ("未评估", "一致", "部分一致", "分歧"):
        out.pop("vsMe", None)
    if default_date and not out.get("date"):
        out["date"] = default_date
    if default_url and not out.get("url"):
        out["url"] = default_url
    if not out.get("basisSrc"):
        out["basisSrc"] = "研报全文"
    return out


def _sanitize_read_fields(f):
    allowed = {"cat", "short", "co", "sell", "meet", "beat", "miss", "implied", "note", "bName", "bWk", "bLo", "bHi", "bEnd", "bGrp"}
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    for nk in ("bWk", "bLo", "bHi"):
        if nk in out:
            n = _to_opt_number(out[nk])
            if n is not None:
                out[nk] = n
            else:
                out.pop(nk, None)
    return out


def _sanitize_catalyst_fields(f, default_date=""):
    allowed = {
        "title", "short", "tier", "owner", "who", "type", "date", "label",
        "confirmed", "impact", "atUtc", "timePlan", "metrics", "timeNote", "watch", "surprise",
    }
    raw = dict(f or {})
    if not raw.get("title") and raw.get("event"):
        raw["title"] = raw["event"]
    out = {k: v for k, v in raw.items() if k in allowed and v not in (None, "")}
    if not out.get("title"):
        return {}
    raw_dt = str(out.get("date") or "").strip()
    if raw_dt and not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_dt):
        out.setdefault("label", raw_dt)
        m_ym = re.match(r"^(\d{4})-(\d{2})$", raw_dt)
        m_q = re.match(r"^(\d{4})-?Q([1-4])$", raw_dt, re.I)
        m_h = re.match(r"^(\d{4})-?H([12])$", raw_dt, re.I)
        if m_ym:
            yr, mo = int(m_ym.group(1)), int(m_ym.group(2))
            last_day = 28 if mo == 2 else (30 if mo in (4, 6, 9, 11) else 31)
            out["date"] = f"{yr:04d}-{mo:02d}-{last_day:02d}"
        elif m_q:
            yr, q = int(m_q.group(1)), int(m_q.group(2))
            q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[q]
            out["date"] = f"{yr:04d}-{q_end}"
        elif m_h:
            yr, h = int(m_h.group(1)), int(m_h.group(2))
            out["date"] = f"{yr:04d}-06-30" if h == 1 else f"{yr:04d}-12-31"
        elif default_date:
            out["date"] = default_date
        else:
            out.pop("date", None)
    out.setdefault("tier", "关键")
    if out["tier"] not in ("关键", "观察"):
        out["tier"] = "关键"
    out.setdefault("owner", "self")
    if out["owner"] not in ("self", "competitor"):
        out["owner"] = "self"
    valid_types = {"临床数据", "临床启动", "监管", "财报", "学术会议", "融资", "合作", "竞品数据", "其他"}
    if out.get("type") not in valid_types:
        out["type"] = "临床数据"
    out.setdefault("confirmed", "no")
    if out["confirmed"] not in ("yes", "no"):
        out["confirmed"] = "no"
    if out.get("impact") not in ("高", "中", "低"):
        out["impact"] = "高"
    if default_date and not out.get("date"):
        out["date"] = default_date
    return out


def _sanitize_warn_fields(f, default_date="", default_url=""):
    allowed = {"date", "type", "level", "title", "before", "after", "detail", "url"}
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    if not out.get("title"):
        return {}
    if out.get("level") not in ("高", "中", "低"):
        out["level"] = "中"
    if default_date and not out.get("date"):
        out["date"] = default_date
    if default_url and not out.get("url"):
        out["url"] = default_url
    return out


def _sanitize_comp_log_fields(f, default_date="", default_url=""):
    allowed = {"date", "asset", "etype", "change", "url", "impact"}
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    if not out.get("change"):
        return {}
    if out.get("etype") not in ("竞品进展", "第三方评论"):
        out["etype"] = "第三方评论"
    if default_date and not out.get("date"):
        out["date"] = default_date
    if default_url and not out.get("url"):
        out["url"] = default_url
    return out


def _sanitize_competitor_fields(f):
    allowed = {
        "asset", "company", "rights", "indication", "phase", "status", "since",
        "lastUpdate", "watch", "indK", "tgt", "trialId", "readout", "impact",
        "mechanism", "design", "result", "bench", "mapRule", "note", "pos", "posCo",
    }
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    if not out.get("asset"):
        return {}
    if out.get("status") and out["status"] not in ("推进中", "完成未披露", "进展不明", "停滞", "终止", "已获批"):
        out.pop("status", None)
    return out


def _sanitize_market_fields(target, f, default_src=""):
    schema = {
        "market.gtm": ({"lever", "detail", "src"}, ("lever", "detail")),
        "market.assumptions": ({"a", "seg", "ev", "indep", "status", "src"}, ("a",)),
        "market.pains": ({"tx", "seg", "who", "point", "data", "src"}, ("tx", "point")),
        "market.studies": ({"name", "seg", "date", "sponsor", "sample", "timing", "findings", "bias", "src"}, ("name",)),
        "market.voices": ({"who", "seg", "claim", "quote", "src"}, ("who", "claim")),
        "market.analogs": ({"name", "claim", "fit", "misfit", "src"}, ("name",)),
        "market.funnel": ({"seg", "layer", "n", "note", "src"}, ("layer",)),
    }
    if target not in schema:
        return {}
    allowed, req_keys = schema[target]
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    if "seg" in allowed and out.get("seg") not in ("男性", "女性", "男女合计"):
        out["seg"] = "男女合计"
    if target == "market.assumptions":
        if out.get("indep") not in ("是", "否"):
            out["indep"] = "否"
        if out.get("status") not in ("待验证", "部分验证", "已验证", "被证伪"):
            out["status"] = "待验证"
    elif target == "market.studies" and "findings" in out:
        if isinstance(out["findings"], str):
            out["findings"] = [ln.strip() for ln in out["findings"].splitlines() if ln.strip()]
        elif not isinstance(out["findings"], list):
            out.pop("findings", None)
    elif target == "market.voices" and out.get("who") not in ("医生", "患者", "KOL", "管理层", "投行"):
        out["who"] = "投行"
    elif target == "market.funnel" and "n" in out:
        n = _to_opt_number(out["n"])
        if n is not None:
            out["n"] = n
        else:
            out.pop("n", None)
    if default_src and "src" in allowed and not out.get("src"):
        out["src"] = default_src
    for rk in req_keys:
        if not out.get(rk):
            return {}
    return out


def has_desk_ticker(sym, timeout=6):
    if not is_enabled():
        return False
    tk = str(sym or "").upper().strip()
    if not tk:
        return False
    docs, _ = _refresh_caches(timeout=timeout)
    if tk in docs:
        return True
    return bool(get_doc("tickers", tk, timeout=timeout))


def notify_competitor_webcast(sym, company, conf_title, summary, pdf_link, timeout=8):
    """非研究台建档标的（如 WVE 等竞品）完成大会转译后，向关联的研究台标的发送 alerts 提醒。"""
    if not is_enabled():
        return 0
    tk = str(sym or "").upper().strip()
    docs, comp_map = _refresh_caches(timeout=timeout)
    targets = set(comp_map.get(tk, set()))
    blob_up = f"{conf_title} {company}".upper()
    for kw, syms in comp_map.items():
        if kw in blob_up:
            targets.update(syms)
    bj_today = _today_bj()
    sent = 0
    for target_sym in targets:
        if target_sym not in docs:
            continue
        t_doc = get_doc("tickers", target_sym, timeout=timeout) or docs[target_sym]
        alerts = list(t_doc.get("alerts") or [])
        comp_title = f"[竞品 {tk} 纪要] {str(conf_title or tk)[:85]}"
        if not _is_dup_item(alerts, pdf_link, comp_title):
            alerts.insert(0, {
                "date": bj_today,
                "kind": "竞品",
                "level": "中",
                "read": "no",
                "title": comp_title,
                "detail": f"竞品 {tk}（{company}）Webcast 已自动转译为双语全文 PDF：{re.sub(r'\\s+', ' ', str(summary or ''))[:220]}",
                "url": pdf_link or "",
            })
            t_doc["alerts"] = alerts[:80]
            patch_doc("tickers", target_sym, t_doc, timeout=timeout)
            sent += 1
    return sent


def normalize_proposal_items(raw_items, default_date="", default_src="", default_url=""):
    """将 Gemini 返回的提案项强校验并拆平为研究台 openReview() 可直接渲染的 {action, target, reason, fields}。"""
    out = []
    seen_sources = set()

    def _add_source(title, url, reason="自动归档来源"):
        t = str(title or "").strip()
        u = str(url or default_url or "").strip()
        if not t or (t, u) in seen_sources:
            return
        seen_sources.add((t, u))
        out.append({
            "action": "add",
            "target": "sources",
            "reason": reason,
            "fields": {"title": t, "url": u} if u else {"title": t},
        })

    def _expand_raw(items_seq):
        expanded = []
        for it in (items_seq or []):
            if not isinstance(it, dict):
                continue
            target = str(it.get("target") or "").strip()
            fields = it.get("fields")
            if ("|" in target or target not in VALID_PROPOSAL_TARGETS) and isinstance(fields, dict):
                sub_hits = []
                for sub_k, sub_v in fields.items():
                    if sub_k in VALID_PROPOSAL_TARGETS:
                        if isinstance(sub_v, list):
                            for elem in sub_v:
                                if isinstance(elem, dict):
                                    sub_hits.append({"action": it.get("action", "add"), "target": sub_k, "reason": it.get("reason", ""), "fields": elem})
                        elif isinstance(sub_v, dict):
                            sub_hits.append({"action": it.get("action", "add"), "target": sub_k, "reason": it.get("reason", ""), "fields": sub_v})
                if sub_hits:
                    expanded.extend(sub_hits)
                    continue
            expanded.append(it)
        return expanded

    for it in _expand_raw(raw_items):
        if not isinstance(it, dict):
            continue
        target = str(it.get("target") or "").strip()
        fields = it.get("fields")
        action = str(it.get("action") or "add").strip()
        reason = str(it.get("reason") or "").strip()

        if target and isinstance(fields, dict) and fields:
            if target not in VALID_PROPOSAL_TARGETS:
                continue
            item_idx = it.get("index")
            has_idx = isinstance(item_idx, int) and not isinstance(item_idx, bool) and item_idx >= 0
            def _mk(tgt, rsn, flds):
                obj = {"action": action if (action == "update" and has_idx) else "add", "target": tgt, "reason": rsn, "fields": flds}
                if obj["action"] == "update":
                    obj["index"] = item_idx
                return obj

            if target == "expect.views":
                clean_f = _sanitize_view_fields(fields, "", default_date, default_src, default_url)
                if clean_f.get("cat") and (clean_f.get("args") or clean_f.get("eff") or clean_f.get("frame")):
                    out.append(_mk(target, reason or "提取自核心预期", clean_f))
            elif target == "expect.reads":
                clean_f = _sanitize_read_fields(fields)
                if clean_f and (action == "update" and has_idx or clean_f.get("cat")):
                    out.append(_mk(target, reason or "更新读出预期门槛", clean_f))
            elif target == "expect.insights":
                clean_f = _sanitize_insight_fields(fields, "", default_date, default_src, reason_fallback=reason)
                if clean_f.get("claim") and (clean_f.get("evidence") or clean_f.get("sowhat")):
                    out.append(_mk(target, reason or "提取自核心洞见", clean_f))
            elif target == "banks":
                clean_f = _sanitize_bank_fields(fields, default_date, default_url)
                if clean_f:
                    out.append(_mk(target, reason or "提取自投行研报", clean_f))
            elif target == "sources":
                _add_source(fields.get("title"), fields.get("url"), reason or "自动归档文献来源")
            elif target == "catalysts":
                if action == "update" and has_idx:
                    out.append(_mk(target, reason or "官方公告更新催化剂排期", fields))
                else:
                    clean_f = _sanitize_catalyst_fields(fields, default_date)
                    if clean_f.get("title"):
                        out.append(_mk(target, reason or "披露新催化剂/时间窗", clean_f))
            elif target == "warn":
                clean_f = _sanitize_warn_fields(fields, default_date, default_url)
                if clean_f.get("title"):
                    out.append(_mk(target, reason or "风险/口径预警信号", clean_f))
            elif target == "compLog":
                clean_f = _sanitize_comp_log_fields(fields, default_date, default_url)
                if clean_f:
                    out.append(_mk(target, reason or "竞品动态/第三方评论", clean_f))
            elif target == "competitors":
                clean_f = _sanitize_competitor_fields(fields)
                if clean_f:
                    out.append(_mk(target, reason or "竞品信息更新", clean_f))
            elif target.startswith("market."):
                clean_f = _sanitize_market_fields(target, fields, default_src)
                if clean_f:
                    out.append(_mk(target, reason or "市场与商业化信息", clean_f))
            else:
                out.append(_mk(target, reason, fields))
            continue

        # 兼容嵌套结构拆平：{"cat": ..., "expect": {"views": [...], "insights": ...}, "sources": [...]}
        cat_name = str(it.get("cat") or "").strip()
        exp_obj = it.get("expect") if isinstance(it.get("expect"), dict) else {}
        for v in (exp_obj.get("views") or []):
            if not isinstance(v, dict):
                continue
            clean_v = _sanitize_view_fields(v, cat_name, default_date, default_src, default_url)
            if clean_v.get("cat") and (clean_v.get("args") or clean_v.get("eff") or clean_v.get("frame")):
                out.append({
                    "action": "add",
                    "target": "expect.views",
                    "reason": f"提取「{clean_v['cat']}」官方口径",
                    "fields": clean_v,
                })
        ins_raw = exp_obj.get("insights")
        if isinstance(ins_raw, str) and ins_raw.strip():
            sowhat_txt = ins_raw.strip()
            claim_txt = sowhat_txt.replace("AI 判断：", "").split("；")[0].split("。")[0][:90].strip()
            clean_i = _sanitize_insight_fields(
                {"claim": claim_txt or f"{cat_name} 核心判断", "sowhat": sowhat_txt, "evidence": (exp_obj.get("views") or [{}])[0].get("text", "")[:260]},
                cat_name,
                default_date,
                default_src,
            )
            out.append({
                "action": "add",
                "target": "expect.insights",
                "reason": f"提炼「{cat_name or clean_i['claim']}」研究洞见",
                "fields": clean_i,
            })
        elif isinstance(ins_raw, list):
            for sub_i in ins_raw:
                if isinstance(sub_i, dict):
                    clean_i = _sanitize_insight_fields(sub_i, cat_name, default_date, default_src)
                    if clean_i.get("claim"):
                        out.append({"action": "add", "target": "expect.insights", "reason": "提炼研究洞见", "fields": clean_i})
        for s in (it.get("sources") or []):
            if isinstance(s, dict):
                _add_source(s.get("title"), s.get("url"), "自动归档 Webcast 双语对照全文 PDF")
    return out


def _build_sec_redflag_items(ev, ev_date, title_cn, body_cn):
    """P3-B：按 SEC 表格类型与 8-K Item 代码确定性映射研究台 WTYPES 红旗预警，不依赖模型发挥。"""
    form = str(ev.get("sec_form") or "").upper().strip()
    sec_items = [str(x).strip() for x in (ev.get("sec_items") or []) if str(x).strip()]
    url = str(ev.get("url") or "").strip()
    tk = str((ev.get("stock") or {}).get("ticker") or "").upper().strip()
    hits = []

    if form.startswith("NT "):
        hits.append(("披露方式异常", "高", f"{tk} 延迟申报 {form}"))
    elif form in ("25", "25-NSE", "15-12G", "15-12B"):
        hits.append(("融资与资金", "高", f"{tk} 提交 {form}（退市/注销登记风险）"))

    item_rules = {
        "4.01": ("审计或会计", "高", "更换独立审计师"),
        "4.02": ("审计或会计", "高", "既往财务报表不可依赖（重述风险）"),
        "1.02": ("合作变化", "高", "终止重大实质性协议"),
        "1.03": ("融资与资金", "高", "破产或接管程序"),
        "2.04": ("融资与资金", "高", "债务加速到期或违约触发"),
        "3.01": ("融资与资金", "高", "退市通知或未满足继续挂牌标准"),
        "2.05": ("研发重点转移", "中", "业务重组或退出相关费用"),
        "2.06": ("研发重点转移", "中", "重大资产减值"),
        "5.02": ("关键人员变动", "中", "高管/董事任免或离职"),
    }
    for code in sec_items:
        if code in item_rules:
            wtype, lv, desc = item_rules[code]
            if code == "5.02" and re.search(r"(?i)\b(CEO|Chief Executive|CFO|Chief Financial|CMO|Chief Medical|CSO|resign|terminat)\b", str(ev.get("body_en") or "") + " " + title_cn):
                lv = "高"
            hits.append((wtype, lv, f"{tk} 8-K Item {code}：{desc}"))

    out = []
    for wtype, lv, tit in hits:
        out.append({
            "action": "add",
            "target": "warn",
            "reason": f"SEC 硬规则红旗自动拦截（{form or '8-K'}）",
            "fields": {
                "date": ev_date,
                "type": wtype,
                "level": lv,
                "title": tit[:120],
                "before": "正常履约/合规状态",
                "after": title_cn[:180],
                "detail": re.sub(r"\s+", " ", str(body_cn or title_cn)).strip()[:320],
                "url": url,
            },
        })
    return out


def _auto_link_catalyst_from_official_event(tk, t_doc, ev, facts, call_gemini_fn, api_key):
    """
    官方临床/会议/监管公告到达后，自动比对研究台现有未发生自持催化剂：
    若该公告锁定或细化了某条既有催化剂的展示日期/会议窗口（不含 by='本人' 或 ★），
    直接自动更新该催化剂的 date/label/confirmed/timeNote（严格保持 title 原字不变以不断开 expect.reads），
    从而实现「03 催化剂」与「01 结论卡 · 下一个关键事件」的实时自动联动。
    """
    cats = t_doc.get("catalysts") or []
    pending_cats = []
    for idx, c in enumerate(cats):
        if c.get("owner") != "competitor" and c.get("status") != "已发生":
            pending_cats.append({
                "index": idx,
                "title": c.get("title", ""),
                "short": c.get("short", ""),
                "date": c.get("date", ""),
                "label": c.get("label", ""),
                "confirmed": c.get("confirmed", "no"),
                "protected": bool(c.get("by") == "本人" or "★" in str(c.get("title", ""))),
            })
    if not pending_cats:
        return False, []

    ev_date = ev.get("published_at").strftime("%Y-%m-%d") if hasattr(ev.get("published_at"), "strftime") else _today_bj()
    mm_dd = f"{int(ev_date[5:7])}/{int(ev_date[8:10])}" if re.match(r"^\d{4}-\d{2}-\d{2}$", ev_date) else ev_date
    url = str(ev.get("url") or "").strip()

    prompt = f"""你是生物医药研究台的数据联动引擎。{tk} 刚刚发布了一篇官方公告，请判断它是否**锁定或更新了**下方既有待发生催化剂的具体会议/读出/审评日期或时间窗口。

【既有待发生催化剂】：
{json.dumps(pending_cats[:10], ensure_ascii=False)}

【最新官方公告】（发布日期 {ev_date}）：
标题：{facts.get('title_cn', '')} ({ev.get('title', '')})
正文：
{str(facts.get('body_cn') or ev.get('body_en') or '')[:5500]}

⚠️ 规则：
1. 仅当公告**明确给出了**某个既有催化剂的具体会议展示日期、数据读出日期、电话会日期或新的官方时间窗口时，才输出更新对象；若只是泛泛提及或完全无关，返回 `{{"updates":[]}}`。
2. 绝对禁止修改或重命名原有 `title`！只填写需要更新的排期字段。
3. 若公告原文写明了具体钟点（如 `6:00 PM PT`、`7:45 PM PT`、`8:00 am ET`、`4:30 PM EST`），请严格按时区换算为标准 UTC ISO 时间戳（11月–次年3月初美国冬令时 EST=UTC-5 / PST=UTC-8；3月–11月初夏令时 EDT=UTC-4 / PDT=UTC-7），填写 `"at_utc"`（主/首场 UTC 时间）与 `"time_plan"`（多场次精确时刻表，每行格式 `"场次名称 | YYYY-MM-DDTHH:MM:00Z | 原时区时间说明"`）；未写具体钟点则留空。
4. 若出现明确时间推迟（新日期晚于原估计窗口），设 `"is_delay": true` 并写 `"delay_reason"`。
5. 只返回 JSON：`{{"updates": [{{"index": 0, "new_date": "YYYY-MM-DD", "new_label": "简洁时间标签(含具体日期/会议/电话会)", "new_short": "可选10字内短名", "confirmed": "yes", "at_utc": "可选YYYY-MM-DDTHH:MM:00Z", "time_plan": ["可选: 场次 | YYYY-MM-DDTHH:MM:00Z | 原时区说明"], "time_note_prefix": "一句话客观排期事实与摘要编号（公司公告 {mm_dd}）", "co_read_prefix": "若涉及关键读出，补充一两句公司官方最新披露排期", "is_delay": false, "delay_reason": ""}}]}}`。"""

    changed = False
    warns = []
    try:
        raw, _ = call_gemini_fn(api_key, prompt, expect_json=True)
        if not raw:
            return False, []
        parsed = _parse_json_safe(raw)
        for u in (parsed.get("updates") or []):
            idx = u.get("index")
            if not isinstance(idx, int) or idx < 0 or idx >= len(cats):
                continue
            cat = cats[idx]
            if cat.get("by") == "本人" or "★" in str(cat.get("title", "")):
                continue
            new_date = str(u.get("new_date") or "").strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", new_date):
                continue
            old_date = str(cat.get("date") or "")
            old_label = str(cat.get("label") or "")
            if u.get("is_delay") and old_date and new_date > old_date:
                warns.append({
                    "action": "add",
                    "target": "warn",
                    "reason": f"官方公告更新 {cat.get('short') or cat.get('title')} 排期推迟",
                    "fields": {
                        "date": ev_date,
                        "type": "时间表推迟",
                        "level": "高" if cat.get("impact") == "高" else "中",
                        "title": f"{cat.get('short') or cat.get('title')} 时间表调整：{old_label or old_date} → {u.get('new_label') or new_date}",
                        "before": old_label or old_date,
                        "after": str(u.get("new_label") or new_date),
                        "detail": str(u.get("delay_reason") or u.get("time_note_prefix") or "")[:300],
                        "url": url,
                    },
                })
            cat["date"] = new_date
            if u.get("new_label"):
                cat["label"] = str(u["new_label"]).strip()[:80]
            if u.get("new_short"):
                cat["short"] = str(u["new_short"]).strip()[:20]
            cat["confirmed"] = "yes" if u.get("confirmed", "yes") == "yes" else cat.get("confirmed", "no")
            at_utc = str(u.get("at_utc") or "").strip()
            if re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?Z$", at_utc):
                cat["atUtc"] = at_utc
            tp_raw = u.get("time_plan") or []
            if isinstance(tp_raw, list) and tp_raw:
                valid_tp = []
                for ln in tp_raw:
                    parts = [p.strip() for p in re.split(r"[|｜]", str(ln or ""))]
                    if len(parts) >= 2 and re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?Z$", parts[1]):
                        valid_tp.append(" | ".join(parts[:3]))
                if valid_tp:
                    cat["timePlan"] = valid_tp
                    if not cat.get("atUtc"):
                        cat["atUtc"] = valid_tp[0].split(" | ")[1]
            prefix = str(u.get("time_note_prefix") or "").strip()
            if prefix:
                old_tn = str(cat.get("timeNote") or "").strip()
                if prefix[:24] not in old_tn:
                    cat["timeNote"] = f"{prefix}；{old_tn}".strip("；") if old_tn else prefix
            co_prefix = str(u.get("co_read_prefix") or "").strip()
            if co_prefix:
                for rd in ((t_doc.get("expect") or {}).get("reads") or []):
                    if rd.get("cat") == cat.get("title") and rd.get("by") != "本人":
                        old_co = str(rd.get("co") or "").strip()
                        if co_prefix[:20] not in old_co:
                            rd["co"] = f"{co_prefix}（公司公告 {mm_dd}）。{old_co}".strip("。") if old_co else f"{co_prefix}（公司公告 {mm_dd}）"
            changed = True
            print(f"[INFO] Auto-linked catalyst [{tk}] #{idx} '{cat.get('title','')[:30]}' -> {new_date} ({cat.get('label','')})")
    except Exception as e:
        print(f"[WARN] Auto catalyst link error for {tk}: {e}")
    return changed, warns


def _create_event_proposal(tk, t_doc, ev, facts, deep_text, call_gemini_fn, api_key, timeout=8, preset_items=None):
    cat_titles = [c.get("title") for c in (t_doc.get("catalysts") or []) if c.get("title")]
    url = str(ev.get("url") or "").strip()
    ev_date = ev.get("published_at").strftime("%Y-%m-%d") if hasattr(ev.get("published_at"), "strftime") else _today_bj()
    items = list(preset_items or [])
    if call_gemini_fn and api_key:
        prompt = f"""请严格按照《生科标的研究台 genSpec》规范，将下面 {tk} 刚刚发布的官方动态抽取为 JSON 格式的「待审核提案 items」。
⚠️ 铁律：
1. 严格保留数字、剂量、时间点、样本量、对照组、金额、股数、价格与括号出处（如 `（公司8-K {ev_date[5:].replace('-','/')}）`），绝不编造！
2. 每条 item 的 `target` 只能取单个合法模块名之一：`"warn"`、`"insiders"`、`"expect.insights"`、`"catalysts"`，**严禁使用 `|` 拼接多个模块**！
   - 风险预警写 `target="warn"`；内部人 Form 4 写 `target="insiders"`；重要洞见写 `target="expect.insights"`（必填 `topic/claim/evidence/sowhat`）；全新独立催化剂（现有名称：{json.dumps(cat_titles[:6], ensure_ascii=False)}，勿重复新建同名项）写 `target="catalysts"`（若含具体钟点，同步换算 UTC 填入 `fields.atUtc` 与 `fields.timePlan`）。
3. 返回格式：{{"items":[{{"action":"add","target":"expect.insights","reason":"一句话依据","fields":{{...}}}}]}}。若无实质条目返回 {{"items":[]}}。

【来源】：{ev.get('source','')} | 日期：{ev_date} | 链接：{url}
【标题】：{facts.get('title_cn','')} ({ev.get('title','')})
【精译内容】：{str(facts.get('body_cn',''))[:5000]}
【深度解读】：{str(deep_text or '')[:2000]}"""
        try:
            raw, _ = call_gemini_fn(api_key, prompt, expect_json=True)
            if raw:
                parsed = _parse_json_safe(raw)
                ai_items = normalize_proposal_items(
                    parsed.get("items") or [],
                    default_date=ev_date,
                    default_src=str(ev.get("source") or ""),
                    default_url=url,
                )
                items.extend(ai_items)
        except Exception as pe:
            print(f"[WARN] Event proposal AI parse failed for {tk}: {pe}")
    if not items:
        return
    try:
        prop_id = "mon_" + tk.lower() + "_" + hashlib.sha1(f"{ev.get('id','')}_{url}".encode("utf-8")).hexdigest()[:12]
        prop_doc = {
            "id": prop_id,
            "sym": tk,
            "status": "pending",
            "source": f"哨兵实时捕获 · {ev.get('source','')}",
            "note": f"自动提取自 {facts.get('title_cn','')[:50]}",
            "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "items": items[:10],
        }
        patch_doc("proposals", prop_id, prop_doc, timeout=timeout)
    except Exception as we:
        print(f"[WARN] Event proposal Firestore write failed for {tk}: {we}")


def sync_vault_doc_to_desk(
    ticker,
    role_label,
    fname,
    summary,
    bilingual_md,
    pdf_link,
    raw_link,
    api_keys,
    call_gemini_fn,
    deadline=None,
    timeout=8,
    existing_prop_id=None,
    preserve_created_at=None,
    skip_alert=False,
):
    """
    能力 C：Google Drive 投研库完成新文件双语 PDF 翻译后，
    向研究台发送未读提醒并按 V2 全模块规则生成一条 pending proposals 待审核单。
    """
    if not is_enabled():
        return False

    tk = str(ticker or "").upper().strip()
    docs, _ = _refresh_caches(timeout=4)
    if tk not in docs:
        return False

    t_doc = get_doc("tickers", tk, timeout=timeout) or docs[tk]
    bj_today = _today_bj()

    # 1. 先给研究台顶部 alerts 发一条新资料提示（耗时 <1s，即使临近 deadline 也先送达）
    if not skip_alert:
        alerts = list(t_doc.get("alerts") or [])
        alert_title = f"云盘新译文献入库：{fname[:75]}"
        if not _is_dup_item(alerts, pdf_link, alert_title):
            alerts.insert(0, {
                "date": bj_today,
                "kind": "资料库",
                "level": "中",
                "read": "no",
                "title": alert_title,
                "detail": f"【{role_label}】已生成左英右中对照 PDF 并提炼核心结构化提案（待审核）：{re.sub(r'\\s+', ' ', str(summary or ''))[:220]}",
                "url": pdf_link or raw_link or "",
            })
            t_doc["alerts"] = alerts[:80]
            patch_doc("tickers", tk, t_doc, timeout=timeout)

    if deadline and deadline - time.time() < 25:
        print(f"[INFO] Deferring vault proposal extraction for {tk} ({fname}) to next self-heal pass.")
        return False

    # 2. 构造标的现有 V2 数据摘要，注入 Prompt 供模型查重与对齐 cat
    existing_brief = {
        "catalysts": [
            {"i": i, "title": c.get("title", ""), "date": c.get("date", ""), "label": c.get("label", ""), "status": c.get("status", "")}
            for i, c in enumerate(t_doc.get("catalysts") or [])
        ][:18],
        "expect.reads": [
            {"i": i, "cat": r.get("cat", ""), "short": r.get("short", ""), "co": str(r.get("co", ""))[:120], "sell": str(r.get("sell", ""))[:120]}
            for i, r in enumerate(((t_doc.get("expect") or {}).get("reads")) or [])
        ][:12],
        "banks": [
            {"i": i, "date": b.get("date", ""), "firm": b.get("firm", ""), "rating": b.get("rating", ""), "ptNew": b.get("ptNew")}
            for i, b in enumerate(t_doc.get("banks") or [])
        ][:8],
        "competitors": [
            {"i": i, "asset": c.get("asset", ""), "company": c.get("company", "")}
            for i, c in enumerate(t_doc.get("competitors") or [])
        ][:12],
        "market.gtm": [
            {"lever": g.get("lever", ""), "src": g.get("src", "")}
            for g in (((t_doc.get("market") or {}).get("gtm")) or [])
        ][:8],
        "market.assumptions": [
            {"a": str(a.get("a", ""))[:80], "seg": a.get("seg", "")}
            for a in (((t_doc.get("market") or {}).get("assumptions")) or [])
        ][:8],
    }
    cat_titles = [c["title"] for c in existing_brief["catalysts"] if c.get("title")]
    is_internal = "内部" in str(role_label)
    side_hint = "公司" if is_internal else "投行"
    excerpt = str(bilingual_md or summary or "")[:18000]

    prompt = f"""你是《生科标的研究台 V2》的投研资料结构化引擎。请根据研究台 V2 规则与【第 0 条严谨无损铁律】，把下面 {tk} 文献拆解为可写入各模块的独立 `items` 数组。

⚠️ 严格规则（务必逐条遵守）：
1. **每条 item 只能对应 1 个模块**，`target` 必须是以下单个字符串之一，**严禁用 `|` 拼接多个模块，也严禁在 `fields` 里嵌套模块数组**：
   - `"banks"`：投行评级与估值（`date`, `firm`, `action` 仅限 催化剂观察/首次覆盖/上调评级/下调评级/重申/上调目标价/下调目标价/停止覆盖, `rating`, `ptOld` 纯数字, `ptNew` 纯数字, `bullV` 纯数字, `bearV` 纯数字, `analyst`, `pos`, `peak`, `peakBasis`, `method`, `thesis`, `assumptions`, `basisSrc`, `url`；⚠️ `ptOld/ptNew/bullV/bearV` 没写具体美元数字就省略，文字情景写进 `assumptions`）
   - `"expect.views"`：预期来源（`cat` 必须严格选用现有读出名：{json.dumps(cat_titles[:8], ensure_ascii=False)}；`side` 填 `"{side_hint}"`；`src`；`date`；`venue`；`eff` 数字+口径；`frame` 定调；`args` 核心论点；`safety`；`focus`；`tone` 极度乐观/乐观/中性/谨慎/悲观；`full` 填 `"是"`；`url` 填 `"{pdf_link or raw_link}"`）
   - `"expect.reads"`：仅当原文写明**明确数字门槛**且现有 `expect.reads` 的 `sell`/`co` 尚无该数字时，用 `action:"update"` + `index` 补充 `sell`（或 `co`）并标出处
   - `"expect.insights"`：脱离单次读出的重要洞见（`topic` 仅限 `"医生与患者"|"疗效门槛"|"竞争格局"|"安全与给药"|"商业化"|"管理层可信度"`、`claim`、`evidence`、`sowhat` 只写原文结论、`src`、`date`、`mod` 只能填 `""` 或 `"comp"`/`"mkt"`/`"bv"`/`"ins"`/`"warn"`/`"bench"`，**禁止填人名**）
   - `"market.gtm"` / `"market.assumptions"` / `"market.pains"` / `"market.studies"` / `"market.voices"` / `"market.analogs"`：当文献包含商业化路径（如 DTC）、关键商业假设、现有治疗痛点、调研证据、医生/KOL 观点或类比市场，且「现有数据」尚无记录时补充（均需标 `seg`："男性"|"女性"|"男女合计" 及 `src`）
   - `"compLog"`：文献中提到的竞品最新数据或对比评价（`date`, `asset`, `etype` 投行研报转述填 `"第三方评论"`, `change`, `impact`）
   - `"catalysts"`：**先比对下方「现有数据.catalysts」**，已有催化剂绝对不要重复新建！仅当文献披露了现有清单完全没有的全新催化剂时才新建（`title`, `short`, `tier`, `owner`, `type`, `date` 为 `YYYY-MM-DD`, `label`, `confirmed`）
   - `"warn"`：仅当文献指出与公司既往口径矛盾、推迟或重大风险时记录（`date`, `type`, `level`, `title`, `before`, `after`, `detail`）
   - `"sources"`：必产 1 条文献来源卡（`fields`: `{{"title": "{fname}", "url": "{pdf_link or raw_link}"}}`）
2. 严谨无损：保留原文样本量(n=)、剂量组、评估周数、终点定义、对照组数值、统计 p 值、时间窗口；未提及的口径写「未说明」，严禁编造；不覆盖既有 SEC 财务正式数据。
3. 只返回如下格式的 JSON 对象（注意每个模块各自一条元素）：
{{
  "items": [
    {{"action": "add", "target": "banks", "reason": "提取投行评级与目标价", "fields": {{"date": "2026-11-12", "firm": "示例投行", "action": "重申", "rating": "Buy", "ptNew": 16}}}},
    {{"action": "add", "target": "expect.views", "reason": "提取 13 周读出预期", "fields": {{"cat": "...", "side": "{side_hint}", "src": "...", "date": "2026-11-12", "eff": "...", "args": "..."}}}},
    {{"action": "add", "target": "sources", "reason": "自动归档双语对照文献", "fields": {{"title": "{fname}", "url": "{pdf_link or raw_link}"}}}}
  ]
}}

【{tk} 现有研究台数据（查重基准）】：
{json.dumps(existing_brief, ensure_ascii=False)}

【文献名称】：{fname}
【口径分类】：{role_label}
【核心摘要】：{summary}
【正文节选】：
{excerpt}"""

    try:
        raw, _ = call_gemini_fn(api_keys, prompt, expect_json=True, deep_thinking=True)
        if not raw:
            return False
        parsed = _parse_json_safe(raw)
        items = normalize_proposal_items(
            parsed.get("items") or [],
            default_date=bj_today,
            default_src=fname,
            default_url=pdf_link or raw_link or "",
        )
        if not items:
            return False
        prop_id = existing_prop_id or (
            "vault_" + tk.lower() + "_" + hashlib.sha1(f"{fname}_{pdf_link}".encode("utf-8")).hexdigest()[:12]
        )
        prop_doc = {
            "id": prop_id,
            "sym": tk,
            "status": "pending",
            "source": f"Google Drive 投研库 · {role_label}",
            "note": f"自动解析自《{fname}》（附双语对照 PDF）",
            "createdAt": preserve_created_at or datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "items": items[:20],
        }
        patch_doc("proposals", prop_id, prop_doc, timeout=timeout)
        return True
    except Exception as ve:
        print(f"[WARN] Vault proposal sync failed for {tk} ({fname}): {ve}")
        return False


def _extract_drive_file_id(url):
    s = str(url or "").strip()
    m = re.search(r"/file/d/([A-Za-z0-9_-]{10,})", s)
    if m:
        return m.group(1)
    m2 = re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", s)
    return m2.group(1) if m2 else ""


def find_unsynced_vault_candidates(access_token, lookback_days=7, timeout=10):
    """只读巡检近 N 天内已入 Google Sheet Vault 表但缺失 Firestore proposals 的记录。"""
    if not is_enabled():
        return []
    docs, _ = _refresh_caches(timeout=6)
    all_props = list_collection("proposals", timeout=timeout)

    sheet_url = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}/values/Vault!A2:I500"
    req = urllib.request.Request(sheet_url, headers={"Authorization": f"Bearer {access_token}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        rows = json.loads(resp.read().decode("utf-8")).get("values", [])

    cutoff_dt = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8) - datetime.timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    candidates = []
    seen_prop_ids = set()
    for row in reversed(rows):
        if len(row) < 6:
            continue
        ts_str = str(row[0] or "").strip()
        if ts_str[:10] < cutoff_dt:
            continue
        tk = str(row[1] or "").strip().upper()
        if not tk or tk not in docs:
            continue
        role_label = str(row[2] or "").strip()
        fname = str(row[3] or "").strip()
        summary = str(row[4] or "").strip()
        pdf_link = str(row[5] or "").strip()
        raw_link = str(row[7] or "").strip() if len(row) > 7 else ""
        if not fname:
            continue
        prop_id = "vault_" + tk.lower() + "_" + hashlib.sha1(f"{fname}_{pdf_link}".encode("utf-8")).hexdigest()[:12]
        if prop_id in all_props or prop_id in seen_prop_ids:
            continue
        pdf_fid = _extract_drive_file_id(pdf_link)
        already_by_name_or_link = any(
            str(pdoc.get("sym") or "").upper() == tk
            and (
                (pid.startswith("vault_") and fname in str(pdoc.get("note") or ""))
                or (pdf_fid and pdf_fid in json.dumps(pdoc, ensure_ascii=False))
            )
            for pid, pdoc in all_props.items()
        )
        if already_by_name_or_link:
            continue
        seen_prop_ids.add(prop_id)
        candidates.append({
            "prop_id": prop_id,
            "ticker": tk,
            "role_label": role_label,
            "fname": fname,
            "summary": summary,
            "pdf_link": pdf_link,
            "raw_link": raw_link,
            "ts": ts_str,
        })
    return candidates


def reconcile_unsynced_vault_docs_to_desk(
    access_token,
    api_keys,
    call_gemini_fn,
    download_bytes_fn,
    deadline=None,
    max_reconcile=2,
    lookback_days=7,
):
    """云端断点自愈：自动补齐近 N 天已写入 Vault 表但尚未进入研究台 proposals 的文献。"""
    if not is_enabled() or not api_keys:
        return 0
    if deadline and deadline - time.time() < 55:
        return 0
    try:
        candidates = find_unsynced_vault_candidates(access_token, lookback_days=lookback_days)
    except Exception as e:
        print(f"[WARN] reconcile_unsynced_vault_docs_to_desk scan failed: {e}")
        return 0

    healed = 0
    for c in candidates[:max_reconcile]:
        if deadline and deadline - time.time() < 45:
            break
        tk = c["ticker"]
        fname = c["fname"]
        full_txt = ""
        fid = _extract_drive_file_id(c["raw_link"]) or _extract_drive_file_id(c["pdf_link"])
        if fid and download_bytes_fn:
            try:
                raw_bytes = download_bytes_fn(access_token, {"id": fid, "mimeType": "application/pdf"})
                if raw_bytes[:4] == b"%PDF":
                    import pymupdf
                    doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
                    full_txt = "\n".join(pg.get_text("text") for pg in doc)
                else:
                    full_txt = raw_bytes.decode("utf-8", errors="replace")
            except Exception as de:
                print(f"[WARN] Self-heal download failed for {fname}, falling back to summary: {de}")
        if not full_txt or len(full_txt.strip()) < 80:
            full_txt = c["summary"]

        ok = sync_vault_doc_to_desk(
            ticker=tk,
            role_label=c["role_label"],
            fname=fname,
            summary=c["summary"],
            bilingual_md=full_txt,
            pdf_link=c["pdf_link"],
            raw_link=c["raw_link"],
            api_keys=api_keys,
            call_gemini_fn=call_gemini_fn,
            deadline=deadline,
            existing_prop_id=c["prop_id"],
        )
        if ok:
            healed += 1
            print(f"[INFO] Self-healed missing Desk proposal for {tk}: {fname}")
    return healed


def _norm_conf_key(text):
    return re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", str(text or "").lower())


def upsert_ticker_session(
    sym,
    conf_title,
    event_date,
    fmt="炉边谈话",
    time_et="",
    url="",
    ann_date="",
    status="自动预约中",
    note="",
    timeout=8,
):
    """将参会预告或官网巡检发现同步写入 tickers/{sym}.sessions，避免人工重复建档或催取文字稿。"""
    try:
        if not is_enabled() or not has_desk_ticker(sym, timeout=6):
            return False
        tk = str(sym or "").upper().strip()
        if not tk or not event_date:
            return False
        t_doc = get_doc("tickers", tk, timeout=timeout)
        if not t_doc:
            return False
        sessions = list(t_doc.get("sessions") or [])
        norm_new = _norm_conf_key(conf_title)
        same_date_idxs = [i for i, x in enumerate(sessions) if str(x.get("date") or "") == str(event_date)]
        match_idx = None
        for idx in same_date_idxs:
            norm_old = _norm_conf_key(sessions[idx].get("conf"))
            if norm_new and norm_old and (norm_new[:14] in norm_old or norm_old[:14] in norm_new):
                match_idx = idx
                break
        if match_idx is None and len(same_date_idxs) == 1:
            match_idx = same_date_idxs[0]

        if match_idx is not None:
            old = dict(sessions[match_idx])
            if old.get("status") in ("已完成", "跳过"):
                return True
            if status:
                old["status"] = status
            if url and (not old.get("url") or len(str(url)) > len(str(old.get("url") or ""))):
                old["url"] = str(url).strip()
            if note and not old.get("note"):
                old["note"] = note
            sessions[match_idx] = old
        else:
            sessions.append({
                "conf": str(conf_title or f"{tk} Webcast").strip()[:120],
                "fmt": str(fmt or "炉边谈话"),
                "date": str(event_date),
                "time": str(time_et or ""),
                "url": str(url or ""),
                "ann": str(ann_date or _today_bj()),
                "status": str(status or "自动预约中"),
                "note": str(note or "已由云端监测自动预约，会后自动抓流转译"),
            })
        t_doc["sessions"] = sessions
        patch_doc("tickers", tk, t_doc, timeout=timeout)
        _TICKER_CACHE["docs"][tk] = t_doc
        return True
    except Exception:
        return False


def complete_ticker_session(sym, conf_title, event_date, dual_pdf_link="", summary_note="", timeout=8):
    """Webcast 转译完成（或确认无回放自动归档）后，自动回写 tickers/{sym}.sessions 与 events[].docs。"""
    try:
        if not is_enabled() or not has_desk_ticker(sym, timeout=6):
            return False
        tk = str(sym or "").upper().strip()
        t_doc = get_doc("tickers", tk, timeout=timeout)
        if not t_doc:
            return False
        today_iso = _today_bj()
        sessions = list(t_doc.get("sessions") or [])
        norm_new = _norm_conf_key(conf_title)
        same_date_idxs = [i for i, x in enumerate(sessions) if str(x.get("date") or "") == str(event_date)]
        match_idx = None
        for idx in same_date_idxs:
            if sessions[idx].get("status") in ("已完成", "跳过"):
                continue
            norm_old = _norm_conf_key(sessions[idx].get("conf"))
            if norm_new and norm_old and (norm_new[:14] in norm_old or norm_old[:14] in norm_new):
                match_idx = idx
                break
        if match_idx is None:
            for idx in same_date_idxs:
                if sessions[idx].get("status") not in ("已完成", "跳过"):
                    match_idx = idx
                    break

        changed = False
        if match_idx is not None:
            old = dict(sessions[match_idx])
            if dual_pdf_link:
                old["status"] = "已完成"
                old["done"] = today_iso
                old["url"] = dual_pdf_link
                old["note"] = summary_note or f"云端已自动转写英文逐字稿并生成双栏 [译].pdf，提取条目已送入待审核（{today_iso}）"
            else:
                old["status"] = "跳过"
                old["done"] = today_iso
                old["note"] = summary_note or f"云端巡检官网 IR 确认未提供公开音频回放链接（{today_iso} 自动归档）"
            sessions[match_idx] = old
            t_doc["sessions"] = sessions
            changed = True

        if dual_pdf_link:
            events = list(t_doc.get("events") or [])
            ev_idx = next((i for i, e in enumerate(events) if str(e.get("date") or "")[:10] == str(event_date)), -1)
            if ev_idx < 0 and match_idx is not None and sessions[match_idx].get("ann"):
                ann = str(sessions[match_idx].get("ann"))[:10]
                ev_idx = next((i for i, e in enumerate(events) if str(e.get("date") or "")[:10] == ann), -1)
            if ev_idx >= 0:
                ev_obj = dict(events[ev_idx])
                docs_list = list(ev_obj.get("docs") or [])
                line = f"纪要 |  | {event_date} | Webcast 双语对照全文 · {conf_title} | {dual_pdf_link}"
                if not any(dual_pdf_link in str(d) for d in docs_list):
                    docs_list.append(line)
                    ev_obj["docs"] = docs_list
                    events[ev_idx] = ev_obj
                    t_doc["events"] = events
                    changed = True

        if changed:
            patch_doc("tickers", tk, t_doc, timeout=timeout)
            _TICKER_CACHE["docs"][tk] = t_doc
        return changed
    except Exception:
        return False


def record_ir_heartbeat(tickers, timeout=6):
    """每日最多写一次 Firestore：将实时新闻/邮件巡检心跳同步到 monitor.fetched.ir。"""
    global _IR_HB_DATE
    try:
        if not is_enabled():
            return 0
        utc_today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        if _IR_HB_DATE == utc_today:
            return 0
        hb = get_doc("macro", "ir_heartbeat", timeout=timeout) or {}
        if hb.get("date") == utc_today:
            _IR_HB_DATE = utc_today
            return 0

        bj_today = _today_bj()
        docs, _ = _refresh_caches(timeout=4)
        updated = 0
        seen = set()
        for sym in (tickers or []):
            tk = str(sym or "").upper().strip()
            if not tk or tk in seen or tk not in docs:
                continue
            seen.add(tk)
            t_doc = get_doc("tickers", tk, timeout=timeout) or docs[tk]
            mon = dict(t_doc.get("monitor") or {})
            fetched = dict(mon.get("fetched") or {})
            if fetched.get("ir") != bj_today:
                fetched["ir"] = bj_today
                mon["fetched"] = fetched
                t_doc["monitor"] = mon
                patch_doc("tickers", tk, t_doc, timeout=timeout)
                _TICKER_CACHE["docs"][tk] = t_doc
                updated += 1
        patch_doc("macro", "ir_heartbeat", {"date": utc_today, "bjDate": bj_today, "updated": updated}, timeout=timeout)
        _IR_HB_DATE = utc_today
        return updated
    except Exception:
        return 0
