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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID") or "biotech-desk-neo664"
DATABASE_ID = "(default)"
SPREADSHEET_ID = os.environ.get(
    "SPREADSHEET_ID", "1pIKfEy9UNPs32W5gBFJu3N5doqU-SKCvIBDjX-TMwGQ"
)

_CACHE_LOCK = threading.RLock()
_TOKEN_CACHE = {"token": "", "exp": 0.0}
_TICKER_CACHE = {"ts": 0.0, "docs": {}, "comp_map": {}}
_BENCH_CACHE = {"ts": 0.0, "docs": {}}
_RADAR_CACHE = {"ts": 0.0, "doc": None}
_IR_HB_DATE = ""
_ASYNC_EXECUTOR = None
_ASYNC_FUTURES = []
_COMP_STOPWORDS = frozenset({
    "INC", "LTD", "CORP", "CO", "PLC", "LLC", "LP", "NV", "SA", "AG", "AB",
    "PHARMA", "PHARMACEUTICAL", "PHARMACEUTICALS", "THERAPEUTICS", "BIOSCIENCES",
    "BIOTECH", "BIOTECHNOLOGY", "BIOPHARMA", "BIO", "MED", "MEDICAL", "MEDICINE",
    "RNA", "DNA", "LAB", "LABS", "NEW", "ONE", "DRUG", "DRUGS", "GENE", "GENES",
    "CELL", "CELLS", "PHASE", "TRIAL", "TRIALS", "STUDY", "GROUP", "HOLDINGS",
    "SCIENCES", "SCIENCE", "LIFE", "HEALTH", "HEALTHCARE", "ONCOLOGY", "GENETICS",
    "GENOMICS", "IMMUNOLOGY", "CLINICAL", "RESEARCH", "LABORATORIES", "TECHNOLOGIES",
    "TECHNOLOGY", "DISCOVERY", "DISCOVERIES", "SOLUTIONS", "SYSTEMS", "PRODUCTS",
    "GLOBAL", "INTERNATIONAL", "COMPANY", "LIMITED", "CORPORATION", "HOLDING",
    "PARTNERS", "VENTURES", "THERAPY", "THERAPIES", "BIOLOGICS", "MEDICINES",
    "SCIENTIFIC", "CONFERENCE", "ANNUAL", "INVESTOR", "RESULT", "RESULTS",
    "UPDATE", "CALL", "WEBCAST",
})


def _ensure_local_proxy():
    if os.environ.get("ENABLE_LOCAL_PROXY") != "1":
        return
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
    with _CACHE_LOCK:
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
        with _CACHE_LOCK:
            _TOKEN_CACHE["token"] = tok
            _TOKEN_CACHE["exp"] = now + float(payload.get("expires_in", 3600))
        return tok

    cfg_path = os.path.expanduser("~/.config/configstore/firebase-tools.json")
    if os.path.isfile(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        tokens_obj = cfg.get("tokens") or {}
        tok = tokens_obj.get("access_token") or ""
        exp_raw = tokens_obj.get("expires_at")
        exp_ts = None
        if exp_raw:
            try:
                exp_num = float(exp_raw)
                exp_ts = exp_num / 1000.0 if exp_num > 1e12 else exp_num
            except Exception:
                exp_ts = None
        if exp_ts is not None and now >= exp_ts - 60:
            raise RuntimeError("Local firebase-tools.json access_token expired; run 'firebase login'")
        if tok:
            with _CACHE_LOCK:
                _TOKEN_CACHE["token"] = tok
                _TOKEN_CACHE["exp"] = exp_ts if exp_ts is not None else (now + 300)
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
    last_err = None
    for attempt in range(3):
        tok = get_firestore_token(timeout=timeout)
        headers = {"Authorization": f"Bearer {tok}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 401 and _load_oauth_creds() and attempt == 0:
                with _CACHE_LOCK:
                    _TOKEN_CACHE["token"] = ""
                    _TOKEN_CACHE["exp"] = 0.0
                continue
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
                continue
            raise
    raise last_err


def get_doc_with_meta(col, doc_id, timeout=8):
    url = f"{_fs_base_url()}/{urllib.parse.quote(col)}/{urllib.parse.quote(doc_id)}"
    try:
        _, raw = _fs_request(url, timeout=timeout)
        item = json.loads(raw)
        fields = item.get("fields") or {}
        return {k: from_fs_val(v) for k, v in fields.items()}, item.get("updateTime") or ""
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, ""
        raise


def get_doc(col, doc_id, timeout=8):
    doc, _ = get_doc_with_meta(col, doc_id, timeout=timeout)
    return doc


def patch_doc(col, doc_id, data, timeout=8, update_mask=None, expected_update_time=None):
    base_url = f"{_fs_base_url()}/{urllib.parse.quote(col)}/{urllib.parse.quote(doc_id)}"
    qs_parts = []
    if update_mask:
        mask_fields = [str(f) for f in update_mask if str(f)]
        payload_data = {k: data[k] for k in mask_fields if k in data}
        for mf in mask_fields:
            qs_parts.append(("updateMask.fieldPaths", mf))
    else:
        payload_data = data
    if expected_update_time:
        qs_parts.append(("currentDocument.updateTime", str(expected_update_time)))
    url = base_url + (("?" + urllib.parse.urlencode(qs_parts)) if qs_parts else "")
    body = json.dumps({"fields": {str(k): to_fs_val(v) for k, v in payload_data.items()}}, ensure_ascii=False).encode("utf-8")
    status, _ = _fs_request(url, method="PATCH", body=body, timeout=timeout)
    return status


def query_proposals_by_status(statuses, timeout=10):
    """使用 Firestore :runQuery 按状态精准查询 proposals，失败时优雅降级为 list_collection。"""
    st_list = [str(s) for s in (statuses or []) if str(s)]
    if not st_list:
        return list_collection("proposals", timeout=timeout)
    if len(st_list) == 1:
        where = {
            "fieldFilter": {
                "field": {"fieldPath": "status"},
                "op": "EQUAL",
                "value": {"stringValue": st_list[0]},
            }
        }
    else:
        where = {
            "fieldFilter": {
                "field": {"fieldPath": "status"},
                "op": "IN",
                "value": {"arrayValue": {"values": [{"stringValue": s} for s in st_list]}},
            }
        }
    q_url = f"{_fs_base_url()}:runQuery"
    q_body = json.dumps({
        "structuredQuery": {
            "from": [{"collectionId": "proposals"}],
            "where": where,
        }
    }, ensure_ascii=False).encode("utf-8")
    try:
        _, raw = _fs_request(q_url, method="POST", body=q_body, timeout=timeout)
        rows = json.loads(raw) or []
        docs = {}
        for row in rows:
            item = row.get("document")
            if not item or not item.get("name"):
                continue
            doc_id = item["name"].rsplit("/", 1)[-1]
            fields = item.get("fields") or {}
            docs[doc_id] = {k: from_fs_val(v) for k, v in fields.items()}
        return docs
    except Exception as qe:
        print(f"[WARN] Firestore runQuery proposals failed ({qe}), falling back to list_collection")
        all_docs = list_collection("proposals", timeout=timeout)
        st_set = set(st_list)
        return {pid: d for pid, d in all_docs.items() if d.get("status") in st_set}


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
    with _CACHE_LOCK:
        if not force and _TICKER_CACHE["docs"] and now - _TICKER_CACHE["ts"] < 600:
            return dict(_TICKER_CACHE["docs"]), dict(_TICKER_CACHE["comp_map"])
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
                    if len(p) >= 4 and p not in _COMP_STOPWORDS:
                        comp_map.setdefault(p, set()).add(sym)
    # Explicit well-known RNAi/biotech competitor ticker links
    comp_map.setdefault("WVE", set()).add("ARWR")
    comp_map.setdefault("WAVE", set()).add("ARWR")
    comp_map.setdefault("IONS", set()).add("ARWR")
    comp_map.setdefault("IONIS", set()).add("ARWR")
    comp_map.setdefault("VDPHL01", set()).add("ABSI")
    with _CACHE_LOCK:
        _TICKER_CACHE["ts"] = now
        _TICKER_CACHE["docs"] = docs
        _TICKER_CACHE["comp_map"] = comp_map
        return dict(_TICKER_CACHE["docs"]), dict(_TICKER_CACHE["comp_map"])


def _match_comp_kw(kw, blob_up):
    return bool(re.search(rf"\b{re.escape(kw)}\b", blob_up))


def get_desk_ruler_context(ticker, timeout=4):
    """
    能力 A：从研究台读取已预设的 Beat / Meet / Miss 标尺与共享基准库对照，
    供 monitor.py 微信深度解读直接引用。任何异常或超时均静默返回空字符串。
    """
    if not is_enabled():
        return ""
    try:
        tk = str(ticker or "").upper().strip()
        if not tk:
            return ""
        with _CACHE_LOCK:
            cached_doc = _TICKER_CACHE["docs"].get(tk) if (time.time() - _TICKER_CACHE["ts"] < 600) else None
        t_doc = cached_doc or get_doc("tickers", tk, timeout=min(3, timeout))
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
            with _CACHE_LOCK:
                bdoc = _BENCH_CACHE["docs"].get(bench_id) if (now - _BENCH_CACHE["ts"] <= 1800) else None
            if bdoc is None:
                bdoc = get_doc("benchlib", bench_id, timeout=min(3, timeout))
                if bdoc:
                    with _CACHE_LOCK:
                        _BENCH_CACHE["docs"][bench_id] = bdoc
                        _BENCH_CACHE["ts"] = now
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
        t_doc = get_doc("tickers", tk, timeout=timeout) or dict(docs[tk])
        new_alert = None
        new_event = None
        new_media = None
        fetched_key = None

        # (a) 写入未读提醒 alerts（官方事件或 score >= 7 重要媒体）
        if is_official or score >= 7:
            alerts = list(t_doc.get("alerts") or [])
            if not _is_dup_item(alerts, url, title_cn):
                kind = _map_alert_kind(ev, category)
                level = "高" if score >= 8 else "中"
                summary_snippet = re.sub(r"\s+", " ", (deep_text or body_cn)).strip()[:260]
                new_alert = {
                    "date": bj_today,
                    "kind": kind,
                    "level": level,
                    "read": "no",
                    "title": title_cn[:120],
                    "detail": f"【{ev.get('source', '')} · 评分 {score}/10】{summary_snippet}",
                    "url": url,
                }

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
                new_event = {
                    "date": ev_date,
                    "type": ev_type,
                    "title": title_cn[:120],
                    "detail": detail_txt,
                    "url": url,
                    "docs": [f"{doc_kind} |  | {ev_date} | {src_short} | {url}"] if url else [],
                }
                fetched_key = "sec" if sec_mode else "ir"

        # (c) 专业生科媒体写入 media（媒体舆情）
        elif _is_pro_media(ev.get("source")) and score >= 6:
            media_list = list(t_doc.get("media") or [])
            if not _is_dup_item(media_list, url, title_cn):
                outlet = str(ev.get("source") or "").replace("生科权威媒体：", "").replace("生科行业媒体：", "").replace(" RSS", "").strip()
                new_media = {
                    "date": ev_date,
                    "outlet": outlet[:40],
                    "tier": "一线专业",
                    "title": title_cn[:120],
                    "sentiment": "正面" if score >= 8 and "利空" not in body_cn else ("负面" if "利空" in body_cn or "风险" in title_cn else "中性"),
                    "summary": re.sub(r"\s+", " ", body_cn).strip()[:300],
                    "url": url,
                    "full": "是" if ev.get("has_substantive_body") else "否",
                }
                fetched_key = "media"

        # (c.5) 官方临床/会议/监管/财报重大公告 -> 自动联动更新既有催化剂排期（直接联动 01 结论卡 · 下一个关键事件）
        extra_warn_items = []
        cat_changed = False
        is_cat_candidate = is_official and (
            score >= 7
            or any(k in category for k in ("临床", "监管", "事项预告", "合作", "业绩"))
            or bool(re.search(r"(?i)\b(present|data|readout|topline|interim|phase\s*[123i]+|pdufa|fda|snda|nda|bla|trial|conference|webinar)\b", ev.get("title", "")))
        )
        if is_cat_candidate and call_gemini_fn and api_key:
            c_ch, cat_warns = _auto_link_catalyst_from_official_event(
                tk, t_doc, ev, facts, call_gemini_fn, api_key
            )
            if c_ch:
                cat_changed = True
            if cat_warns:
                extra_warn_items.extend(cat_warns)

        # (c.6) 官方临床读出 / 监管决定 / 财报结果落地 -> 高置信自动将对应催化剂标为「已发生」并填入结果，无需人工填表收口
        if is_official and call_gemini_fn and api_key:
            if _auto_close_catalyst_on_official_readout(tk, t_doc, ev, facts, deep_text, call_gemini_fn, api_key):
                cat_changed = True

        # 写入前重读最新文档并仅带 update_mask 提交本函数修改的字段，防止覆盖同时段前端编辑或并发写入
        if new_alert or new_event or new_media or cat_changed:
            for _retry in range(2):
                fresh_doc, fresh_upd = get_doc_with_meta("tickers", tk, timeout=timeout)
                target_doc = dict(fresh_doc) if fresh_doc is not None else dict(t_doc)
                update_fields = []
                if new_alert:
                    al = list(target_doc.get("alerts") or [])
                    if not _is_dup_item(al, url, title_cn):
                        al.insert(0, new_alert)
                        target_doc["alerts"] = al[:80]
                        update_fields.append("alerts")
                if new_event:
                    evl = list(target_doc.get("events") or [])
                    if not _is_dup_item(evl, url, title_cn):
                        evl.insert(0, new_event)
                        target_doc["events"] = evl[:100]
                        update_fields.append("events")
                if new_media:
                    mdl = list(target_doc.get("media") or [])
                    if not _is_dup_item(mdl, url, title_cn):
                        mdl.insert(0, new_media)
                        target_doc["media"] = mdl[:80]
                        update_fields.append("media")
                if fetched_key:
                    mon = dict(target_doc.get("monitor") or {})
                    fetched = dict(mon.get("fetched") or {})
                    if fetched.get(fetched_key) != bj_today:
                        fetched[fetched_key] = bj_today
                        mon["fetched"] = fetched
                        target_doc["monitor"] = mon
                        update_fields.append("monitor")
                if cat_changed:
                    target_doc["catalysts"] = list(t_doc.get("catalysts") or [])
                    update_fields.append("catalysts")

                if not update_fields:
                    t_doc = target_doc
                    break
                try:
                    patch_doc(
                        "tickers",
                        tk,
                        target_doc,
                        timeout=timeout,
                        update_mask=update_fields,
                        expected_update_time=fresh_upd or None,
                    )
                    with _CACHE_LOCK:
                        _TICKER_CACHE["docs"][tk] = target_doc
                    t_doc = target_doc
                    break
                except urllib.error.HTTPError as pe:
                    if pe.code in (409, 412) and _retry == 0:
                        continue
                    raise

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
        if _match_comp_kw(kw, blob_up):
            targets.update(syms)

    for target_sym in targets:
        if target_sym not in docs or score < 6:
            continue
        t_doc = get_doc("tickers", target_sym, timeout=timeout) or dict(docs[target_sym])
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
            patch_doc("tickers", target_sym, t_doc, timeout=timeout, update_mask=["alerts"])
    return True


def submit_sync_event_async(ev, facts, deep_text="", call_gemini_fn=None, api_key="", timeout=8):
    """异步投递事件桥接任务，保证 monitor.py 微信推送主循环零阻塞。"""
    global _ASYNC_EXECUTOR
    if not is_enabled():
        return None
    with _CACHE_LOCK:
        if _ASYNC_EXECUTOR is None:
            _ASYNC_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="desk-sync")
        # 清理已完成的 future 避免内存堆积
        _ASYNC_FUTURES[:] = [f for f in _ASYNC_FUTURES if not f.done()]
        fut = _ASYNC_EXECUTOR.submit(
            sync_event_to_desk,
            ev,
            facts,
            deep_text=deep_text,
            call_gemini_fn=call_gemini_fn,
            api_key=api_key,
            timeout=timeout,
        )
        _ASYNC_FUTURES.append(fut)
        return fut


def flush_async_tasks(timeout=25):
    """退出前等待尚未落盘的异步桥接任务完成。"""
    with _CACHE_LOCK:
        pending = [f for f in _ASYNC_FUTURES if not f.done()]
    if not pending:
        return 0
    deadline = time.time() + float(timeout)
    done_cnt = 0
    for fut in pending:
        rem = max(0.5, deadline - time.time())
        try:
            fut.result(timeout=rem)
            done_cnt += 1
        except Exception as fe:
            print(f"[WARN] Async desk sync task finished with error/timeout: {fe}")
    with _CACHE_LOCK:
        _ASYNC_FUTURES[:] = [f for f in _ASYNC_FUTURES if not f.done()]
    return done_cnt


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
    "banks", "catalysts", "competitors", "compLog", "warn", "sources", "bench",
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
    if out.get("diffStatus") not in ("始终如一", "补充细化", "口径变化", "首次披露"):
        out.pop("diffStatus", None)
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
    # 防免责声明通用模板污染：若未给出具体美元目标价，且估值方法疑似抄自通用模板，则移除 method
    if not out.get("ptNew") and out.get("method"):
        m_str = str(out["method"])
        if (
            ("EV/EBITDA" in m_str and "P/E" in m_str)
            or any(tag in m_str for tag in ("Life Science Tools", "Disclosures", "通用"))
        ):
            out.pop("method", None)
    return out


def _sanitize_finance_quarter_fields(f, default_url=""):
    allowed = {"period", "end", "cash", "opcf", "rd", "sga", "netLoss", "revenue", "src", "url"}
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    period = str(out.get("period") or "").strip()
    if not period:
        return {}
    out["period"] = period
    if out.get("end") and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(out["end"]).strip()):
        out.pop("end", None)
    for nk in ("cash", "opcf", "rd", "sga", "netLoss", "revenue"):
        if nk in out:
            n = _to_opt_number(out[nk])
            if n is not None:
                out[nk] = n
            else:
                out.pop(nk, None)
    if default_url and not out.get("url"):
        out["url"] = default_url
    return out


def _sanitize_read_fields(f):
    allowed = {"cat", "short", "co", "sell", "meet", "beat", "miss", "implied", "note", "actual", "result", "bName", "bWk", "bLo", "bHi", "bEnd", "bGrp"}
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    res = str(out.get("result") or "").strip()
    if res:
        if any(k in res for k in ("超预期", "Beat", "BEAT")):
            out["result"] = "超预期"
        elif any(k in res for k in ("不及", "Miss", "MISS", "低于")):
            out["result"] = "不及"
        elif any(k in res for k in ("符合", "Meet", "MEET")):
            out["result"] = "符合"
        else:
            out.pop("result", None)
    for nk in ("bWk", "bLo", "bHi"):
        if nk in out:
            n = _to_opt_number(out[nk])
            if n is not None:
                out[nk] = n
            else:
                out.pop(nk, None)
    return out


def _normalize_catalyst_date_str(raw_dt):
    """将 2027 Q2 / 2027-Q2 / 2027 H1 / 2027-06 / Q2 2027 等转为 (YYYY-MM-DD, label_hint)。"""
    s = str(raw_dt or "").strip()
    if not s:
        return "", ""
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s, ""
    m_ym = re.match(r"^(\d{4})-(\d{2})$", s)
    m_q1 = re.match(r"^(\d{4})[\s\-_]*Q([1-4])$", s, re.I)
    m_q2 = re.match(r"^Q([1-4])[\s\-_]*(\d{4})$", s, re.I)
    m_h1 = re.match(r"^(\d{4})[\s\-_]*H([12])$", s, re.I)
    m_h2 = re.match(r"^H([12])[\s\-_]*(\d{4})$", s, re.I)
    if m_ym:
        yr, mo = int(m_ym.group(1)), int(m_ym.group(2))
        last_day = 28 if mo == 2 else (30 if mo in (4, 6, 9, 11) else 31)
        return f"{yr:04d}-{mo:02d}-{last_day:02d}", s
    if m_q1:
        yr, q = int(m_q1.group(1)), int(m_q1.group(2))
        q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[q]
        return f"{yr:04d}-{q_end}", f"{yr} Q{q}"
    if m_q2:
        q, yr = int(m_q2.group(1)), int(m_q2.group(2))
        q_end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[q]
        return f"{yr:04d}-{q_end}", f"{yr} Q{q}"
    if m_h1:
        yr, h = int(m_h1.group(1)), int(m_h1.group(2))
        return f"{yr:04d}-06-30" if h == 1 else f"{yr:04d}-12-31", f"{yr} H{h}"
    if m_h2:
        h, yr = int(m_h2.group(1)), int(m_h2.group(2))
        return f"{yr:04d}-06-30" if h == 1 else f"{yr:04d}-12-31", f"{yr} H{h}"
    return "", s


def _sanitize_catalyst_update_fields(f):
    allowed = {"status", "outcome", "grade", "date", "label", "timeNote", "confirmed", "atUtc", "timePlan", "metrics", "short", "tier"}
    out = {}
    for k, v in (f or {}).items():
        if k not in allowed or v is None:
            continue
        if v == "" and k not in ("atUtc",):
            continue
        out[k] = v
    if out.get("tier") is not None and out.get("tier") not in ("关键", "观察"):
        out.pop("tier", None)
    if out.get("date"):
        norm_dt, lbl_hint = _normalize_catalyst_date_str(out["date"])
        if norm_dt:
            out["date"] = norm_dt
            if lbl_hint and not out.get("label"):
                out["label"] = lbl_hint
        else:
            if lbl_hint and not out.get("label"):
                out["label"] = lbl_hint
            out.pop("date", None)
    if out.get("confirmed") is not None and out.get("confirmed") not in ("yes", "no"):
        out["confirmed"] = "yes" if str(out["confirmed"]).lower() in ("true", "1", "是", "确定") else "no"
    st = str(out.get("status") or "").strip()
    if st:
        if st in ("待发生", "已发生", "推迟", "取消"):
            out["status"] = st
        elif any(k in st for k in ("发生", "读出", "完成", "获批", "已")):
            out["status"] = "已发生"
        else:
            out.pop("status", None)
    gr = str(out.get("grade") or "").strip()
    if gr:
        if gr in ("好", "中", "坏"):
            out["grade"] = gr
        elif any(k in gr for k in ("超预期", "积极", "正面", "良")):
            out["grade"] = "好"
        elif any(k in gr for k in ("不及", "差", "失败", "负面")):
            out["grade"] = "坏"
        else:
            out["grade"] = "中"
    return out


def _sanitize_bench_fields(f, default_url=""):
    allowed = {"grp", "drug", "kind", "mech", "trial", "pop", "endpoint", "wk", "net", "netHi", "basis", "safety", "comp", "note", "url"}
    out = {k: v for k, v in (f or {}).items() if k in allowed and v not in (None, "")}
    if not out.get("drug"):
        return {}
    for nk in ("wk", "net", "netHi"):
        if nk in out:
            n = _to_opt_number(out[nk])
            if n is not None:
                out[nk] = n
            else:
                out.pop(nk, None)
    if default_url and not out.get("url"):
        out["url"] = default_url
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
    company_up = str(company or "").upper()
    for kw, syms in comp_map.items():
        if kw not in _COMP_STOPWORDS and _match_comp_kw(kw, company_up):
            targets.update(syms)
    bj_today = _today_bj()
    sent = 0
    for target_sym in targets:
        if target_sym not in docs:
            continue
        t_doc = get_doc("tickers", target_sym, timeout=timeout) or dict(docs[target_sym])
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
            patch_doc("tickers", target_sym, t_doc, timeout=timeout, update_mask=["alerts"])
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
                    clean_f = _sanitize_catalyst_update_fields(fields)
                    if clean_f:
                        out.append(_mk(target, reason or "官方公告更新/收口催化剂", clean_f))
                else:
                    clean_f = _sanitize_catalyst_fields(fields, default_date)
                    if clean_f.get("title"):
                        out.append(_mk(target, reason or "披露新催化剂/时间窗", clean_f))
            elif target == "bench":
                clean_f = _sanitize_bench_fields(fields, default_url)
                if clean_f:
                    out.append(_mk(target, reason or "新增临床基准对照行", clean_f))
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
            elif target == "finance.quarters":
                clean_f = _sanitize_finance_quarter_fields(fields, default_url)
                if clean_f:
                    out.append(_mk(target, reason or "财报季度财务数据", clean_f))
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


_READOUT_RESULT_RE = re.compile(
    r"(?i)\b(?:"
    r"interim\s+(?:clinical\s+)?(?:data|results|analysis)|"
    r"top[\s-]?line\s+(?:data|results)|"
    r"positive\s+(?:clinical\s+)?(?:data|results)|"
    r"met\s+(?:the\s+)?primary\s+endpoint|achieved\s+(?:statistical|meaningful|greater|significant)|"
    r"demonstrated\s+(?:statistically|meaningful|greater|significant|robust|potent)|"
    r"(?:fda|ec)\s+(?:approv(?:e|es|ed|al)|grants?\s+(?:full\s+|accelerated\s+)?approval|issues?\s+complete\s+response|crl|accept(?:s|ed|ance)?\s+(?:snda|nda|bla))|"
    r"chmp\s+(?:positive|adopts?\s+positive\s+opinion)|"
    r"phase\s*[123i]+(?:/[123i]+)?\s+(?:trial\s+)?(?:interim\s+|top[\s-]?line\s+)?results|"
    r"reports?\s+(?:first|second|third|fourth|q[1-4]|full[\s-]?year).*?(?:financial|operating)\s+results"
    r")\b"
)
_SCHEDULE_ONLY_RE = re.compile(
    r"(?i)\b(?:"
    r"to\s+present|will\s+present|to\s+report\s+.*?results|will\s+report|"
    r"schedules?\s+(?:conference|webcast|investor)|to\s+host\s+.*?(?:call|webcast|conference)|"
    r"announces?\s+date\s+for|upcoming\s+(?:conference|webcast|presentation)|abstracts?\s+accepted"
    r")\b"
)


def _is_actual_readout_or_decision(ev, facts):
    """区分实际已落地公布的临床数据/监管决定/财报结果，与纯粹的未来参会/电话会日程预告。"""
    title_en = str((ev or {}).get("title") or "")
    body_en = str((ev or {}).get("body_en") or "")[:3000]
    title_cn = str((facts or {}).get("title_cn") or "")
    category = str((facts or {}).get("category") or "")
    combined_title = f"{title_en} {title_cn}"

    if _SCHEDULE_ONLY_RE.search(title_en) and not _READOUT_RESULT_RE.search(title_en):
        return False
    if category == "事项预告" and not _READOUT_RESULT_RE.search(title_en):
        return False
    if _READOUT_RESULT_RE.search(title_en) or _READOUT_RESULT_RE.search(body_en[:1200]):
        return True
    if any(k in title_cn for k in ("公布", "临床数据", "顶线", "中期结果", "获批", "批准", "完整回复函", "正面意见")) and not any(k in title_cn for k in ("预告", "将于", "日程", "将公布", "壁报入选")):
        return True
    if any(k in category for k in ("临床数据", "监管与上市", "经营业绩")) and re.search(r"\d+(?:\.\d+)?\s*(?:%|mg|周|week|月|month)", str((facts or {}).get("body_cn") or "")):
        return True
    return False


def _supersede_hollow_ir_proposals(tk, new_prop_id, ev, facts, timeout=8):
    """完整官方新闻稿生成提案后，自动将 90 分钟内同标的空壳 IR/简讯提案标为 dismissed。"""
    try:
        src = str((ev or {}).get("source") or "")
        body_len = max(len(str((facts or {}).get("body_cn") or "")), len(str((ev or {}).get("body_en") or "")))
        if not (ev or {}).get("has_substantive_body") or body_len < 350:
            return 0
        if "IR 邮件" in src and body_len < 1500:
            return 0
        all_props = query_proposals_by_status(["pending"], timeout=timeout)
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        now_iso = now_utc.isoformat()
        dismissed = 0
        for pid, pdoc in all_props.items():
            if pid == new_prop_id:
                continue
            if str(pdoc.get("sym") or "").upper() != tk:
                continue
            if pdoc.get("status") != "pending":
                continue
            c_raw = str(pdoc.get("createdAt") or "").strip()
            if not c_raw:
                continue
            try:
                c_dt = datetime.datetime.fromisoformat(c_raw.replace("Z", "+00:00"))
                if c_dt.tzinfo is None:
                    c_dt = c_dt.replace(tzinfo=datetime.timezone.utc)
                diff_sec = abs((now_utc - c_dt).total_seconds())
                if diff_sec > 5400:
                    continue
            except Exception:
                continue
            old_src = str(pdoc.get("source") or "")
            old_note = str(pdoc.get("note") or "")
            old_items = pdoc.get("items") or []
            old_blob = json.dumps(old_items, ensure_ascii=False)
            is_hollow = (
                ("IR" in old_src or "官网" in old_src)
                and len(old_items) <= 2
                and (
                    "仅提及初步" in old_blob
                    or "未披露" in old_blob
                    or "空壳" in old_blob
                    or len(old_blob) < 600
                )
            )
            if not is_hollow:
                continue
            upd = {
                "status": "dismissed",
                "doneAt": now_iso,
                "applied": 0,
                "note": f"已被完整官方稿提案 {new_prop_id} 自动取代（原：{old_note[:60]}）",
            }
            patch_doc("proposals", pid, upd, timeout=timeout, update_mask=["status", "doneAt", "applied", "note"])
            dismissed += 1
            print(f"[INFO] Superseded hollow IR proposal {pid} with {new_prop_id} for {tk}")
        return dismissed
    except Exception as se:
        print(f"[WARN] Hollow proposal supersede skipped for {tk}: {se}")
        return 0


def _auto_close_catalyst_on_official_readout(tk, t_doc, ev, facts, deep_text, call_gemini_fn, api_key):
    """
    官方临床读出、监管决定或财报正式发布后，自动判定是否唯一对应既有待发生自持催化剂：
    若高置信命中（不含 by='本人' 或 ★），直接将 status 改为「已发生」、填入实测 outcome/grade 并清理过期倒计时，
    同时同步 expect.reads 实测字段，免去人工再点收口填表。
    """
    try:
        sec_mode = str((ev or {}).get("sec_mode") or "")
        is_readout = _is_actual_readout_or_decision(ev, facts) or sec_mode == "10q_10k"
        if not is_readout:
            return False
        cats = t_doc.get("catalysts") or []
        pending = []
        for idx, c in enumerate(cats):
            if c.get("owner") == "competitor" or c.get("status") in ("已发生", "取消"):
                continue
            if c.get("by") == "本人" or "★" in str(c.get("title", "")):
                continue
            pending.append({
                "index": idx,
                "title": c.get("title", ""),
                "short": c.get("short", ""),
                "type": c.get("type", ""),
                "date": c.get("date", ""),
            })
        if not pending:
            return False

        ev_date = ev.get("published_at").strftime("%Y-%m-%d") if hasattr(ev.get("published_at"), "strftime") else _today_bj()
        mm_dd = f"{int(ev_date[5:7])}/{int(ev_date[8:10])}" if re.match(r"^\d{4}-\d{2}-\d{2}$", ev_date) else ev_date
        reads = ((t_doc.get("expect") or {}).get("reads")) or []
        read_hints = [
            {"cat": r.get("cat", ""), "beat": str(r.get("beat") or "")[:120], "meet": str(r.get("meet") or "")[:120], "miss": str(r.get("miss") or "")[:120]}
            for r in reads if not r.get("result")
        ]

        prompt = f"""你是生物医药研究台的自动归档收口引擎。{tk} 刚刚发布了一篇正式公告（非日程预告），请判断是否直接落地并完成了下方某一条既有待发生催化剂。

【既有待发生自持催化剂】：
{json.dumps(pending[:10], ensure_ascii=False)}

【待判定预期标尺 (expect.reads)】：
{json.dumps(read_hints[:6], ensure_ascii=False)}

【最新正式公告】（日期 {ev_date}，来源 {ev.get('source','')}）：
标题：{facts.get('title_cn','')} ({ev.get('title','')})
内容：{str(facts.get('body_cn') or ev.get('body_en') or '')[:5500]}
解读：{str(deep_text or '')[:1200]}

⚠️ 规则：
1. 仅当这篇公告**明确兑现了**上述某条特定催化剂的最终读出/监管决定/季报年报业绩（高置信确定）时，才填写 `"confidence":"high"` 与 `"matched_index"`；若只是部分推进、早期小更新或不确定，务必设 `"confidence":"low"` 且 `"matched_index":null`。
2. `"outcome"` 保留关键数字、剂量、周数、样本量、对照组、金额与 `（来源 {mm_dd}）` 出处。
3. 严格返回 JSON：`{{"matched_index": null, "confidence": "high"|"low", "grade": "好"|"中"|"坏"|"", "read_result": "超预期"|"符合"|"不及"|"", "outcome": ""}}`。"""

        raw, _ = call_gemini_fn(api_key, prompt, expect_json=True)
        if not raw:
            return False
        parsed = _parse_json_safe(raw)
        if parsed.get("confidence") != "high":
            return False
        m_idx = parsed.get("matched_index")
        if not isinstance(m_idx, int) or isinstance(m_idx, bool) or m_idx < 0 or m_idx >= len(cats):
            return False
        cat = cats[m_idx]
        if cat.get("by") == "本人" or "★" in str(cat.get("title", "")) or cat.get("status") == "已发生":
            return False

        clean_upd = _sanitize_catalyst_update_fields({
            "status": "已发生",
            "grade": parsed.get("grade") or "",
            "outcome": str(parsed.get("outcome") or facts.get("body_cn") or facts.get("title_cn") or "")[:900],
            "atUtc": "",
        })
        cat.update({k: v for k, v in clean_upd.items() if k != "atUtc"})
        cat.pop("atUtc", None)
        cat.pop("timePlan", None)

        # 同步 expect.reads（仅当未本人填过时）
        for r in reads:
            if r.get("cat") == cat.get("title") and r.get("by") != "本人":
                r_clean = _sanitize_read_fields({
                    "result": parsed.get("read_result") or "",
                    "actual": clean_upd.get("outcome") or "",
                })
                if r_clean.get("actual") and not r.get("actual"):
                    r["actual"] = r_clean["actual"]
                if r_clean.get("result") and not r.get("result"):
                    r["result"] = r_clean["result"]

        # 写入一条轻提醒告知已自动关闭，不再留任何手动按钮
        alerts = list(t_doc.get("alerts") or [])
        al_tit = f"[已自动归档收口] {cat.get('short') or cat.get('title','')[:40]}"
        if not _is_dup_item(alerts, str(ev.get("url") or ""), al_tit):
            alerts.insert(0, {
                "date": _today_bj(),
                "kind": "公告",
                "level": "中",
                "read": "no",
                "title": al_tit[:110],
                "detail": f"云端已自动将催化剂标记为「已发生」并填入实测摘要：{str(cat.get('outcome') or '')[:220]}",
                "url": str(ev.get("url") or ""),
            })
            t_doc["alerts"] = alerts[:80]
        print(f"[INFO] Auto-closed catalyst [{tk}] #{m_idx} '{cat.get('title','')[:32]}' ({cat.get('grade','-')})")
        return True
    except Exception as ace:
        print(f"[WARN] Auto close catalyst skipped for {tk}: {ace}")
        return False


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
    if _is_actual_readout_or_decision(ev, facts):
        # 实际读出/决策落地交由读出收口提案闭环处理，避免把既有节点再改成未来排期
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
    all_cats = t_doc.get("catalysts") or []
    cat_titles = [c.get("title") for c in all_cats if c.get("title")]
    pending_cats = [
        {
            "index": idx,
            "title": c.get("title", ""),
            "short": c.get("short", ""),
            "date": c.get("date", ""),
            "type": c.get("type", ""),
            "status": c.get("status", "待发生"),
        }
        for idx, c in enumerate(all_cats)
        if c.get("status") not in ("已发生", "取消")
    ]
    all_reads = ((t_doc.get("expect") or {}).get("reads")) or []
    pending_reads = [
        {
            "index": idx,
            "cat": r.get("cat", ""),
            "short": r.get("short", ""),
            "beat": str(r.get("beat") or "")[:160],
            "meet": str(r.get("meet") or "")[:160],
            "miss": str(r.get("miss") or "")[:160],
        }
        for idx, r in enumerate(all_reads)
        if not r.get("result")
    ]
    is_readout = _is_actual_readout_or_decision(ev, facts)
    url = str(ev.get("url") or "").strip()
    ev_date = ev.get("published_at").strftime("%Y-%m-%d") if hasattr(ev.get("published_at"), "strftime") else _today_bj()
    mm_dd = f"{int(ev_date[5:7])}/{int(ev_date[8:10])}" if re.match(r"^\d{4}-\d{2}-\d{2}$", ev_date) else ev_date
    items = list(preset_items or [])
    if call_gemini_fn and api_key:
        closure_guide = ""
        if is_readout and (pending_cats or pending_reads):
            closure_guide = f"""
3. 【强制·读出收口闭环】：本次公告疑似是「已发生的临床读出/监管决定/财报落地」。请严格对照下方未收口列表，若本次内容直接兑现/读出了其中某条节点：
   - 必须输出一条 `action="update", target="catalysts", index=<序号>`：填入 `"status":"已发生"`、`"grade":"好"|"中"|"坏"`、以及 `"outcome"`（完整保留剂量、样本量、周数、百分比、对照组对比、安全性与 `（公司公告 {mm_dd}）` 出处）；
   - 若上方未收口读出预期列表中有对应 `cat` 一致的条目，**必须同步输出一条 `action="update", target="expect.reads", index=<序号>`**：对照 `beat/meet/miss` 标尺严谨判定 `"result":"超预期"|"符合"|"不及"` 并填入完整 `"actual"` 实测结果；
   - 若本次公告披露了可进入基准对照库的关键疗效数字，可补充一条 `action="add", target="bench"`（`drug/trial/pop/endpoint/wk/net/basis/safety/comp`）。

【尚未收口的催化剂列表 (catalysts)】：
{json.dumps(pending_cats[:10], ensure_ascii=False)}

【尚未收口的读出预期标尺 (expect.reads)】：
{json.dumps(pending_reads[:6], ensure_ascii=False)}"""
        prompt = f"""请严格按照《生科标的研究台 genSpec》规范，将下面 {tk} 刚刚发布的官方动态抽取为 JSON 格式的「待审核提案 items」。
⚠️ 铁律：
1. 严格保留数字、剂量、时间点、样本量、对照组、金额、股数、价格与括号出处（如 `（公司公告 {mm_dd}）`），绝不编造！
2. 每条 item 的 `target` 只能取单个合法模块名之一：`"warn"`、`"insiders"`、`"expect.insights"`、`"catalysts"`、`"expect.reads"`、`"bench"`，**严禁使用 `|` 拼接多个模块**！
   - 风险预警写 `target="warn"`；内部人 Form 4 写 `target="insiders"`；重要洞见写 `target="expect.insights"`（必填 `topic/claim/evidence/sowhat`）；全新独立催化剂（现有名称：{json.dumps(cat_titles[:6], ensure_ascii=False)}，勿重复新建同名项）写 `action="add", target="catalysts"`（若含具体钟点，同步换算 UTC 填入 `fields.atUtc` 与 `fields.timePlan`）；若本次官方公告更新/收窄/推迟了下方既有未发生催化剂的预期时间窗口，**必须**输出 `action="update", target="catalysts", index=<序号>` 并更新 `date`（`YYYY-MM-DD`，季度按季末如 Q2→`06-30`）、`label`（如 `2027 Q2`）、`confirmed`（`"yes"` 或 `"no"`）、`timeNote`（含日期与来源的最新口径）。{closure_guide}
4. 返回格式：{{"items":[{{"action":"update","target":"catalysts","index":0,"reason":"一句话依据","fields":{{...}}}}]}}。若无实质条目返回 {{"items":[]}}。

【来源】：{ev.get('source','')} | 日期：{ev_date} | 链接：{url}
【标题】：{facts.get('title_cn','')} ({ev.get('title','')})
【精译内容】：{str(facts.get('body_cn',''))[:5500]}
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
        is_off = bool(ev.get("is_official"))
        applied_items, remaining_items, applied_notes = ([], items, [])
        if is_off:
            applied_items, remaining_items, applied_notes = apply_tier_a_objective_items(
                tk,
                items,
                is_official_source=True,
                source_label=str(ev.get("source") or ""),
                doc_url=url,
                timeout=timeout,
            )
        prop_id = "mon_" + tk.lower() + "_" + hashlib.sha1(f"{ev.get('id','')}_{url}".encode("utf-8")).hexdigest()[:12]
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if remaining_items:
            note_prefix = f"已自动同步 {len(applied_items)} 项客观事实；" if applied_items else ""
            prop_doc = {
                "id": prop_id,
                "sym": tk,
                "status": "pending",
                "source": f"哨兵实时捕获 · {ev.get('source','')}",
                "note": f"{note_prefix}自动提取自 {facts.get('title_cn','')[:50]}",
                "createdAt": now_iso,
                "items": remaining_items[:12],
            }
        else:
            prop_doc = {
                "id": prop_id,
                "sym": tk,
                "status": "applied",
                "source": f"哨兵实时捕获 · {ev.get('source','')}",
                "note": f"已全自动同步 {len(applied_items)} 项客观事实至研究台：{ '；'.join(applied_notes)[:180] }",
                "createdAt": now_iso,
                "doneAt": now_iso,
                "items": applied_items[:12],
            }
        patch_doc("proposals", prop_id, prop_doc, timeout=timeout)
        _supersede_hollow_ir_proposals(tk, prop_id, ev, facts, timeout=timeout)
    except Exception as we:
        print(f"[WARN] Event proposal Firestore write failed for {tk}: {we}")


def _is_sec_official_source(source_label, fields_src=""):
    blob = f"{source_label} {fields_src}".upper()
    return any(k in blob for k in ("10-Q", "10-K", "8-K", "SEC"))


def apply_tier_a_objective_items(
    tk,
    items,
    is_official_source=False,
    source_label="",
    doc_url="",
    timeout=8,
):
    """
    档位 A 安全自动落库引擎：
    - 自动直接写入研究台（严格保护 by='本人' 或标题含 '★'，使用 updateMask + 乐观锁）：
      1) 官方来源对已有 catalysts 的 update（时间表/状态/结论，无损追加 timeNote）；
      2) sources 的 add（去重）；
      3) expect.views 的 add（时间轴追加，精确去重）；
      4) SEC 官方来源（10-Q/10-K/8-K/SEC）且尚不存在的 finance.quarters 的 add。
    - 其余所有主观/高风险模块一律留在 remaining_items 待人工审核。
    返回 (applied_items, remaining_items, applied_notes)。
    """
    if not items or not is_enabled():
        return [], list(items or []), []
    tk_up = str(tk or "").upper().strip()
    if not tk_up:
        return [], list(items or []), []

    for attempt in range(2):
        t_doc, upd_time = get_doc_with_meta("tickers", tk_up, timeout=timeout)
        if not isinstance(t_doc, dict):
            return [], list(items), []

        cats = [dict(c) for c in (t_doc.get("catalysts") or [])]
        sources = [dict(s) for s in (t_doc.get("sources") or [])]
        exp_obj = dict(t_doc.get("expect") or {})
        views = [dict(v) for v in (exp_obj.get("views") or [])]
        fin_obj = dict(t_doc.get("finance") or {})
        quarters = [dict(q) for q in (fin_obj.get("quarters") or [])]

        dirty_fields = set()
        applied_items = []
        remaining_items = []
        applied_notes = []

        for item in items:
            if not isinstance(item, dict):
                remaining_items.append(item)
                continue
            action = str(item.get("action") or "").strip().lower()
            target = str(item.get("target") or "").strip()
            fields = item.get("fields") if isinstance(item.get("fields"), dict) else {}

            # 1) 官方来源更新已有催化剂（时间表/状态/实测结论，严格保护 by='本人' / '★'）
            if target == "catalysts" and action == "update":
                if not is_official_source:
                    remaining_items.append(item)
                    continue
                idx = item.get("index")
                if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= len(cats):
                    remaining_items.append(item)
                    continue
                cat = cats[idx]
                if cat.get("by") == "本人" or "★" in str(cat.get("title") or ""):
                    remaining_items.append(item)
                    continue
                clean_upd = _sanitize_catalyst_update_fields(fields)
                if not clean_upd:
                    remaining_items.append(item)
                    continue
                today_iso = _today_bj()
                today_dt = datetime.date.fromisoformat(today_iso)

                # 远期催化剂防误收口护栏 & 空实证结论禁自动关闭
                if clean_upd.get("status") == "已发生" and cat.get("status") != "已发生":
                    raw_cat_dt = str(cat.get("date") or "")[:10]
                    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw_cat_dt):
                        try:
                            cat_dt = datetime.date.fromisoformat(raw_cat_dt)
                            delta_days = (cat_dt - today_dt).days
                            max_early_days = 14 if cat.get("confirmed") == "yes" else 60
                            if delta_days > max_early_days:
                                remaining_items.append(item)
                                continue
                        except ValueError:
                            pass
                    if len(str(clean_upd.get("outcome") or "").strip()) < 6:
                        remaining_items.append(item)
                        continue

                if cat.get("status") == "已发生":
                    # 受控重开被误收口的催化剂（仅允许未来日期 >= 今日，且严格受上方 by='本人'/'★' 保护）
                    reopen_dt = str(clean_upd.get("date") or "")[:10]
                    if (
                        clean_upd.get("status") == "待发生"
                        and re.match(r"^\d{4}-\d{2}-\d{2}$", reopen_dt)
                        and reopen_dt >= today_iso
                    ):
                        changed = False
                        for k, v in clean_upd.items():
                            if k in ("outcome", "grade"):
                                continue
                            if k == "timeNote":
                                old_note = str(cat.get("timeNote") or "").strip()
                                new_note = str(v).strip()
                                if new_note and new_note not in old_note:
                                    cat["timeNote"] = (f"{old_note}；{new_note}" if old_note else new_note)[:600]
                                    changed = True
                            elif k == "atUtc" and v == "":
                                if "atUtc" in cat:
                                    cat.pop("atUtc", None)
                                    changed = True
                            elif cat.get(k) != v:
                                cat[k] = v
                                changed = True
                        for clear_k in ("outcome", "grade"):
                            if clear_k in cat:
                                cat.pop(clear_k, None)
                                changed = True
                        if changed:
                            dirty_fields.add("catalysts")
                            t_lbl = str(clean_upd.get("label") or clean_upd.get("date") or "").strip()
                            c_name = str(cat.get("short") or cat.get("title") or f"#{idx}")[:30]
                            applied_notes.append(f"催化剂「{c_name}」已恢复为待发生（{t_lbl}）")
                        applied_items.append(item)
                        continue

                    # 已收口且已有实测结论的催化剂绝不重复覆写；仅当原 outcome 为空且本次补充了 outcome 时允许补填一次
                    if str(cat.get("outcome") or "").strip() or not clean_upd.get("outcome"):
                        applied_items.append(item)
                        continue

                changed = False
                for k, v in clean_upd.items():
                    if k == "timeNote":
                        old_note = str(cat.get("timeNote") or "").strip()
                        new_note = str(v).strip()
                        if new_note and new_note not in old_note:
                            merged = f"{old_note}；{new_note}" if old_note else new_note
                            cat["timeNote"] = merged[:600]
                            changed = True
                    elif k == "atUtc" and v == "":
                        if "atUtc" in cat:
                            cat.pop("atUtc", None)
                            changed = True
                    else:
                        if cat.get(k) != v:
                            cat[k] = v
                            changed = True
                if changed:
                    dirty_fields.add("catalysts")
                    t_lbl = str(clean_upd.get("label") or clean_upd.get("date") or clean_upd.get("status") or "").strip()
                    c_name = str(cat.get("short") or cat.get("title") or f"#{idx}")[:30]
                    applied_notes.append(f"催化剂「{c_name}」更新为 {t_lbl}")
                applied_items.append(item)
                continue

            # 2) 来源归档 sources add
            if target == "sources" and action == "add":
                s_title = str(fields.get("title") or "").strip()
                s_url = str(fields.get("url") or doc_url or "").strip()
                if not s_title and not s_url:
                    remaining_items.append(item)
                    continue
                s_key = (s_url.lower(), s_title.lower())
                exists = any(
                    (str(x.get("url") or "").strip().lower(), str(x.get("title") or "").strip().lower()) == s_key
                    or (s_url and str(x.get("url") or "").strip().lower() == s_url.lower())
                    for x in sources
                )
                if not exists:
                    new_src = {"title": s_title or s_url}
                    if s_url:
                        new_src["url"] = s_url
                    sources.insert(0, new_src)
                    sources = sources[:120]
                    dirty_fields.add("sources")
                applied_items.append(item)
                continue

            # 3) 预期管理时间轴 expect.views add
            if target == "expect.views" and action == "add":
                cat_v = str(fields.get("cat") or "").strip()
                has_core = any(str(fields.get(k) or "").strip() for k in ("eff", "args", "frame"))
                if not cat_v or not has_core:
                    remaining_items.append(item)
                    continue
                v_clean = _sanitize_view_fields(
                    fields,
                    cat_fallback=cat_v,
                    default_date=_today_bj(),
                    default_src=source_label,
                    default_url=doc_url,
                )
                v_key = (
                    str(v_clean.get("cat") or "").strip().lower(),
                    str(v_clean.get("side") or "").strip(),
                    str(v_clean.get("src") or "").strip().lower(),
                    str(v_clean.get("date") or "").strip(),
                )
                exists = any(
                    (
                        str(x.get("cat") or "").strip().lower(),
                        str(x.get("side") or "").strip(),
                        str(x.get("src") or "").strip().lower(),
                        str(x.get("date") or "").strip(),
                    ) == v_key
                    for x in views
                )
                if not exists:
                    views.insert(0, v_clean)
                    dirty_fields.add("expect")
                    applied_notes.append(f"新增预期视图「{v_clean.get('cat','')[:24]} · {v_clean.get('src','')[:18]}」")
                applied_items.append(item)
                continue

            # 4) SEC 季报实数 finance.quarters add
            if target == "finance.quarters" and action == "add":
                if not (is_official_source and _is_sec_official_source(source_label, fields.get("src", ""))):
                    remaining_items.append(item)
                    continue
                q_clean = _sanitize_finance_quarter_fields(fields, default_url=doc_url)
                period_u = str(q_clean.get("period") or "").strip().upper()
                if not period_u:
                    remaining_items.append(item)
                    continue
                exists = any(str(x.get("period") or "").strip().upper() == period_u for x in quarters)
                if not exists:
                    quarters.insert(0, q_clean)
                    dirty_fields.add("finance")
                    applied_notes.append(f"新增 SEC 季度实数 {q_clean['period']}")
                applied_items.append(item)
                continue

            # 其余所有模块留待人工审核
            remaining_items.append(item)

        if not dirty_fields:
            return applied_items, remaining_items, applied_notes

        patch_payload = {}
        if "catalysts" in dirty_fields:
            patch_payload["catalysts"] = cats
        if "sources" in dirty_fields:
            patch_payload["sources"] = sources
        if "expect" in dirty_fields:
            exp_obj["views"] = views
            patch_payload["expect"] = exp_obj
        if "finance" in dirty_fields:
            fin_obj["quarters"] = quarters
            patch_payload["finance"] = fin_obj

        alerts = [dict(a) for a in (t_doc.get("alerts") or [])]
        if applied_notes:
            note_summary = "；".join(applied_notes)[:280]
            al_title = f"[已自动同步研究台] {tk_up} · {len(applied_notes)}项客观更新"
            if not _is_dup_item(alerts, doc_url, al_title):
                alerts.insert(0, {
                    "date": _today_bj(),
                    "kind": "自动更新",
                    "level": "中",
                    "read": "no",
                    "title": al_title,
                    "detail": note_summary,
                    "url": doc_url or "",
                })
                patch_payload["alerts"] = alerts[:80]
                dirty_fields.add("alerts")

        try:
            patch_doc(
                "tickers",
                tk_up,
                patch_payload,
                timeout=timeout,
                update_mask=sorted(dirty_fields),
                expected_update_time=upd_time or None,
            )
            return applied_items, remaining_items, applied_notes
        except urllib.error.HTTPError as he:
            if he.code in (409, 412) and attempt == 0:
                print(f"[INFO] Optimistic lock retry for Tier-A auto-apply on {tk_up} (HTTP {he.code})")
                continue
            print(f"[WARN] Tier-A auto-apply HTTP error for {tk_up}: {he}")
            return [], list(items), []
        except Exception as e:
            print(f"[WARN] Tier-A auto-apply failed for {tk_up}: {e}")
            return [], list(items), []

    return [], list(items), []


_TIMELINE_HINT_RE = re.compile(
    r"(?i)(\b202[5-9]\b|\b203[0-5]\b|\bQ[1-4]\b|\b[1-4]Q\b|\bH[12]\b|\b[12]H\b|"
    r"first half|second half|early\s+202|mid[\-\s]?202|late\s+202|quarter|"
    r"week\s*\d+|\d+[\-\s]?week|month|timeline|guidance|expect(?:ed|s)?|readout|poc|proof of concept|topline|interim)"
)


def _select_timeline_relevant_excerpt(source_text, max_chars=16000):
    txt = str(source_text or "").strip()
    if len(txt) <= max_chars:
        return txt
    chunks = [c.strip() for c in re.split(r"\n{2,}", txt) if c.strip()]
    picked = []
    used = 0
    for c in chunks:
        if _TIMELINE_HINT_RE.search(c):
            if used + len(c) + 2 > max_chars:
                picked.append(c[: max(0, max_chars - used)])
                break
            picked.append(c)
            used += len(c) + 2
    if not picked:
        return txt[:max_chars]
    return "\n\n".join(picked)


def sync_official_catalyst_timelines_from_text(
    tk,
    source_title,
    source_date,
    source_text,
    source_url,
    api_keys,
    call_gemini_fn,
    timeout=8,
):
    """
    官方电话会/IR/Deck/SEC 文本专项高召回催化剂时间表同步器：
    仅检查未发生、自持且未由本人锁定(by!='本人'且不含★)的既有催化剂，
    若管理层明确给出更新后的最新时间窗口（confidence=='high'），自动走档位 A 落库并无损追加 timeNote。
    """
    if not is_enabled() or not source_text or not call_gemini_fn or not api_keys:
        return []
    tk_up = str(tk or "").upper().strip()
    t_doc = get_doc("tickers", tk_up, timeout=timeout)
    if not isinstance(t_doc, dict):
        return []

    pending = []
    for idx, c in enumerate(t_doc.get("catalysts") or []):
        if c.get("owner") == "competitor" or c.get("status") in ("已发生", "取消"):
            continue
        if c.get("by") == "本人" or "★" in str(c.get("title") or ""):
            continue
        pending.append({
            "index": idx,
            "title": c.get("title", ""),
            "short": c.get("short", ""),
            "date": c.get("date", ""),
            "label": c.get("label", ""),
            "timeNote": str(c.get("timeNote") or "")[:200],
        })
    if not pending:
        return []

    excerpt = _select_timeline_relevant_excerpt(source_text, max_chars=16000)
    src_dt = str(source_date or _today_bj())[:10]
    prompt = f"""你是生物医药研究台的催化剂时间表精确校准引擎。请只关注一件事：检查下方公司**官方一手材料**（{tk_up} | {source_title} | {src_dt}）中，管理层是否对既有未发生催化剂给出了**明确更新、收窄、推迟或提前的最新预期时间窗口**。

【现有未发生自持催化剂（含 index）】：
{json.dumps(pending[:14], ensure_ascii=False)}

【官方材料时间相关节选】：
{excerpt}

⚠️ 严格规则：
1. 仅当管理层明确给出了**与现有 `label` / `date` 实质不同**的最新时间窗口（如从 `early '27` / `2027 年初` 明确改为 `Q2 2027`），且高置信度确定对应同一里程碑时，才输出 `"confidence": "high"`；
2. 维持原口径不变、未提及或模棱两可时，一律返回 `{{"updates": []}}`，**绝不编造或胡乱覆盖**；
3. `date` 按 `YYYY-MM-DD` 填写（季度填季末：Q1=`03-31`, Q2=`06-30`, Q3=`09-30`, Q4=`12-31`；半年填 `06-30`/`12-31`；仅精确到日才设 `confirmed:"yes"`，季度/半年一律 `confirmed:"no"`）；
4. `label` 填简洁中文/英文标签（如 `"2027 Q2"`），`timeNote` 填 `"[{src_dt} {str(source_title)[:24]}] <管理层最新时间口径及英文原话简引>"`。
5. 只返回一个合法 JSON 对象：
{{"updates":[{{"index":0,"confidence":"high","date":"2027-06-30","label":"2027 Q2","confirmed":"no","timeNote":"...","quote":"..."}}]}}"""

    try:
        raw, _ = _call_analyst_gemini(call_gemini_fn, api_keys, prompt, expect_json=True)
        if not raw:
            return []
        parsed = _parse_json_safe(raw)
        updates = parsed.get("updates") or []
    except Exception as e:
        print(f"[WARN] Official catalyst timeline sync LLM failed for {tk_up}: {e}")
        return []

    upd_items = []
    for u in updates:
        if not isinstance(u, dict) or u.get("confidence") != "high":
            continue
        idx = u.get("index")
        if not isinstance(idx, int) or isinstance(idx, bool):
            continue
        fields = {
            "date": u.get("date") or "",
            "label": u.get("label") or "",
            "confirmed": u.get("confirmed") or "no",
            "timeNote": u.get("timeNote") or "",
        }
        if not fields["date"] and not fields["label"]:
            continue
        upd_items.append({
            "action": "update",
            "target": "catalysts",
            "index": idx,
            "reason": f"{source_title} ({src_dt}) 官方更新：{str(u.get('quote') or '')[:120]}",
            "fields": fields,
        })

    if not upd_items:
        return []
    _, _, notes = apply_tier_a_objective_items(
        tk_up,
        upd_items,
        is_official_source=True,
        source_label=f"{source_title} ({src_dt})",
        doc_url=source_url,
        timeout=timeout,
    )
    return notes


_BRIEF_NOISE_KEYS = {
    "url", "lastActUrl", "gcUrl", "atmUrl", "shelfUrl", "stageUrl", "runwayGuideUrl",
}
_DISCLOSURE_HEADING_RE = re.compile(
    r"(?im)^[ \t]*(?:"
    r"IMPORTANT\s+DISCLOSURES|ANALYST\s+CERTIFICATION|APPENDIX\s*:\s*IMPORTANT\s+DISCLOSURES|"
    r"REGULATORY\s+DISCLOSURES|REQUIRED\s+DISCLOSURES|DISTRIBUTION\s+OF\s+RATINGS|"
    r"CONFLICTS\s+OF\s+INTEREST|OTHER\s+DISCLOSURES|IMPORTANT\s+RESEARCH\s+DISCLOSURES"
    r")\b"
)
_CONDITIONAL_VAL_RE = re.compile(r"(?im)^[ \t]*VALUATION\s+METHODOLOGY\s+AND\s+RISKS\b")
_COMPLIANCE_TERMS_RE = re.compile(
    r"(?i)\b(?:FINRA|SIPC|Rating\s+System|Distribution\s+of\s+Ratings|"
    r"Analyst\s+Certification|Investment\s+Banking)\b"
)


def extract_clean_pdf_text_for_desk(src_doc_or_bytes, max_chars=34000):
    """
    无损按页提取并净化 PDF 正文：
    - 第 1-2 页完整保留所有表格数字、目标价、PoS、EPS、现金与英文原句；
    - 仅从第 3 页起识别末尾通用法律披露/免责页并截断或跳过。
    """
    pages_raw = []
    if isinstance(src_doc_or_bytes, str):
        text = src_doc_or_bytes.strip()
        if not text:
            return ""
        return text[:max_chars]

    if isinstance(src_doc_or_bytes, (bytes, bytearray)):
        raw_bytes = bytes(src_doc_or_bytes)
        if raw_bytes[:4] == b"%PDF":
            import pymupdf
            doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
            try:
                for idx in range(min(len(doc), 60)):
                    pg = doc[idx]
                    try:
                        txt = pg.get_text("text", sort=True)
                    except TypeError:
                        txt = pg.get_text("text")
                    pages_raw.append((idx + 1, txt or ""))
            finally:
                doc.close()
        else:
            txt = raw_bytes.decode("utf-8", errors="replace").strip()
            return txt[:max_chars]
    elif hasattr(src_doc_or_bytes, "__len__") and hasattr(src_doc_or_bytes, "__getitem__"):
        doc = src_doc_or_bytes
        for idx in range(min(len(doc), 60)):
            pg = doc[idx]
            try:
                txt = pg.get_text("text", sort=True)
            except TypeError:
                txt = pg.get_text("text")
            pages_raw.append((idx + 1, txt or ""))
    else:
        return ""

    out_parts = []
    total_len = 0
    for pno, txt in pages_raw:
        page_txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
        if not page_txt:
            continue

        if pno >= 3:
            match_pos = None
            m1 = _DISCLOSURE_HEADING_RE.search(page_txt)
            if m1:
                match_pos = m1.start()
            m2 = _CONDITIONAL_VAL_RE.search(page_txt)
            if m2 and _COMPLIANCE_TERMS_RE.search(page_txt):
                if match_pos is None or m2.start() < match_pos:
                    match_pos = m2.start()

            if match_pos is not None:
                prefix = page_txt[:match_pos].strip()
                if len(prefix) >= 200:
                    page_txt = f"{prefix}\n[本页后半段为通用法律披露，已截去]"
                else:
                    comp_hits = len(set(x.lower() for x in _COMPLIANCE_TERMS_RE.findall(page_txt)))
                    if comp_hits >= 2:
                        block = f"\n[第{pno}页：跳过通用法律披露/免责声明页]\n"
                        if total_len + len(block) > max_chars:
                            break
                        out_parts.append(block)
                        total_len += len(block)
                        continue

        block = f"\n[第{pno}页]\n{page_txt}\n"
        if total_len + len(block) > max_chars:
            rem = max_chars - total_len
            if rem > 120:
                out_parts.append(block[:rem] + "\n...[正文超长已截断]")
            break
        out_parts.append(block)
        total_len += len(block)

    return "".join(out_parts).strip()


def _clean_brief_val(val, max_len=550):
    if isinstance(val, str):
        s = val.strip()
        return (s[:max_len] + "…") if len(s) > max_len else s
    if isinstance(val, list):
        return [_clean_brief_val(x, max_len=max_len) for x in val]
    if isinstance(val, dict):
        cleaned = {}
        for k, v in val.items():
            if k in _BRIEF_NOISE_KEYS or str(k).startswith("_"):
                continue
            if v in (None, "", []):
                continue
            cleaned[k] = _clean_brief_val(v, max_len=max_len)
        return cleaned
    return val


def _pick_indexed_fields(seq, keys, limit=None, newest_first_by_date=False, max_len=240):
    if not isinstance(seq, list):
        return []
    indexed = [(i, item) for i, item in enumerate(seq) if isinstance(item, dict)]
    if newest_first_by_date:
        indexed.sort(key=lambda pair: (str(pair[1].get("date") or pair[1].get("end") or ""), pair[0]), reverse=True)
    if limit is not None:
        indexed = indexed[:limit]
    out = []
    for i, item in indexed:
        row = {"i": i}
        for k in keys:
            if item.get(k) not in (None, "", []):
                row[k] = _clean_brief_val(item.get(k), max_len=max_len)
        if len(row) > 1:
            out.append(row)
    return out


def _build_desk_existing_brief(tk, t_doc, bj_today):
    """对齐研究台 live_v.html impBrief(t)，向大模型注入分级压缩的完整既往底稿供查重与增量对比。"""
    t_doc = t_doc or {}
    exp = t_doc.get("expect") if isinstance(t_doc.get("expect"), dict) else {}
    mkt = t_doc.get("market") if isinstance(t_doc.get("market"), dict) else {}
    fin = t_doc.get("finance") if isinstance(t_doc.get("finance"), dict) else {}
    plat = t_doc.get("platform") if isinstance(t_doc.get("platform"), dict) else {}
    mna = t_doc.get("mna") if isinstance(t_doc.get("mna"), dict) else {}
    pat = t_doc.get("patent") if isinstance(t_doc.get("patent"), dict) else {}

    fin_obj_keys = (
        "asOf", "cash", "burn", "rd", "sga", "netLoss", "revenue",
        "runwayGuide", "runwayGuideDate", "runwayGuideSrc", "shelf", "atmSize", "atmLeft",
    )
    fin_summary = {
        k: _clean_brief_val(fin.get(k), max_len=150)
        for k in fin_obj_keys
        if fin.get(k) not in (None, "", [])
    }
    plat_summary = {
        k: _clean_brief_val(plat.get(k), max_len=120)
        for k in ("tagline", "core", "trend", "alert")
        if plat.get(k) not in (None, "", [])
    }

    raw_brief = {
        "symbol": tk,
        "name": _clean_brief_val(t_doc.get("name", ""), max_len=120),
        "today": bj_today,
        # 核心对比层（保真度优先）
        "catalysts": _pick_indexed_fields(
            t_doc.get("catalysts"),
            ("title", "short", "date", "label", "status", "confirmed", "owner", "who", "timeNote"),
            limit=16,
            max_len=140,
        ),
        "expect.reads": _pick_indexed_fields(
            exp.get("reads"),
            ("cat", "short", "co", "sell", "meet", "beat", "miss", "note"),
            limit=None,
            max_len=300,
        ),
        "expect.views": _pick_indexed_fields(
            exp.get("views"),
            ("cat", "side", "src", "date", "venue", "eff", "frame", "args", "safety", "focus", "tone", "chg", "diffStatus", "diffNote", "full"),
            limit=18,
            newest_first_by_date=True,
            max_len=240,
        ),
        "banks": _pick_indexed_fields(
            t_doc.get("banks"),
            ("date", "firm", "analyst", "action", "rating", "ptOld", "ptNew", "bullV", "bearV", "pos", "peak", "peakBasis", "method", "thesis", "assumptions", "basisSrc"),
            limit=20,
            newest_first_by_date=True,
            max_len=280,
        ),
        "pipeline": _pick_indexed_fields(
            t_doc.get("pipeline"),
            ("asset", "target", "indication", "phase", "trial", "next", "status", "route", "pos"),
            limit=None,
            max_len=160,
        ),
        "finance": fin_summary,
        "finance.quarters": _pick_indexed_fields(
            fin.get("quarters"),
            ("period", "end", "cash", "opcf", "rd", "sga", "netLoss", "revenue", "src"),
            limit=4,
            newest_first_by_date=True,
            max_len=120,
        ),
        # 查重防重复层（精简摘要）
        "expect.insights": _pick_indexed_fields(
            exp.get("insights"),
            ("topic", "claim", "evidence", "src", "date", "mod"),
            limit=18,
            max_len=120,
        ),
        "competitors": _pick_indexed_fields(
            t_doc.get("competitors"),
            ("asset", "company", "indication", "phase", "status", "readout"),
            limit=12,
            max_len=120,
        ),
        "compLog": _pick_indexed_fields(
            t_doc.get("compLog"),
            ("date", "asset", "etype", "change", "impact"),
            limit=8,
            newest_first_by_date=True,
            max_len=120,
        ),
        "market.assumptions": _pick_indexed_fields(mkt.get("assumptions"), ("a", "seg", "ev", "indep", "status", "src"), limit=8, max_len=100),
        "market.pains": _pick_indexed_fields(mkt.get("pains"), ("tx", "seg", "who", "point", "data", "src"), limit=8, max_len=100),
        "market.studies": _pick_indexed_fields(mkt.get("studies"), ("name", "seg", "date", "sponsor", "sample", "findings", "src"), limit=8, max_len=100),
        "market.voices": _pick_indexed_fields(mkt.get("voices"), ("who", "seg", "claim", "quote", "src"), limit=8, max_len=100),
        "market.analogs": _pick_indexed_fields(mkt.get("analogs"), ("name", "claim", "fit", "misfit", "src"), limit=8, max_len=100),
        "market.gtm": _pick_indexed_fields(mkt.get("gtm"), ("lever", "detail", "src"), limit=8, max_len=100),
        "market.funnel": _pick_indexed_fields(mkt.get("funnel"), ("seg", "layer", "n", "note", "src"), limit=8, max_len=100),
        "warn": _pick_indexed_fields(t_doc.get("warn"), ("date", "type", "level", "title", "before", "after"), limit=8, max_len=120),
        "platform": plat_summary,
        "mna.buyers": _pick_indexed_fields(mna.get("buyers"), ("name", "tier", "area", "gap", "loe", "src"), limit=6, max_len=100),
        "mna.signals": _pick_indexed_fields(mna.get("signals"), ("date", "kind", "title", "detail", "src"), limit=6, max_len=100),
        "patent.items": _pick_indexed_fields(pat.get("items"), ("no", "holder", "title", "kind", "side", "status", "expiry", "block"), limit=6, max_len=100),
    }
    return {k: v for k, v in raw_brief.items() if v not in (None, "", [], {})}


def _drop_redundant_sec_quarter_updates(items, t_doc, is_internal):
    """外部卖方研报禁止对已有 SEC 10-Q/10-K/8-K 来源的季度财报执行冗余 update。"""
    if is_internal or not items:
        return items
    quarters = ((t_doc or {}).get("finance") or {}).get("quarters") or []
    sec_indices = set()
    sec_periods = set()
    for i, q in enumerate(quarters):
        if not isinstance(q, dict):
            continue
        src_low = str(q.get("src") or "").lower()
        if any(tag in src_low for tag in ("10-q", "10-k", "8-k")):
            sec_indices.add(i)
            p = str(q.get("period") or "").strip().lower()
            if p:
                sec_periods.add(p)
    if not sec_indices and not sec_periods:
        return items

    kept = []
    for it in items:
        if (
            isinstance(it, dict)
            and it.get("target") == "finance.quarters"
            and it.get("action") == "update"
        ):
            idx = it.get("index")
            period_low = str((it.get("fields") or {}).get("period") or "").strip().lower()
            if idx in sec_indices or (period_low and period_low in sec_periods):
                continue
        kept.append(it)
    return kept


def _call_analyst_gemini(call_gemini_fn, api_keys, prompt, expect_json=True):
    """兼容支持 prefer_strongest 参数的 Gemini 调用器与旧版测试桩。"""
    try:
        return call_gemini_fn(
            api_keys,
            prompt,
            expect_json=expect_json,
            deep_thinking=True,
            prefer_strongest=True,
        )
    except TypeError as te:
        if "prefer_strongest" in str(te):
            return call_gemini_fn(
                api_keys,
                prompt,
                expect_json=expect_json,
                deep_thinking=True,
            )
        raise


_GOLD_FEW_SHOT = """【高分黄金范例（写法示范，严禁照抄其中具体标的数据）】：
1. `summary` 必须写清三段：① 一句话定位文献及真正增量变化；② `需要审核人注意：(1)... (2)...`（点明口径冲突、时间表变化、未说明统计口径或模型调整）；③ `未写入任何模块的页码与原因：...；现有已覆盖未重复写入的旧事实：...`。
   - 示范：`需要审核人注意：(1) 本文披露两个女性 PHL 开放标签队列（300mg 与 1200mg）已开始入组但数据时间待定（TBD）；(2) 机构对本项目未设目标价（Price Target: NA），已省略 ptNew 与通用估值法；(3) 2035 年 5.1 亿美元峰值与 65 天半衰期既往已有记录，未重复新建。未写入页码与原因：第 4–10 页通用披露与行业声明页。`
2. `banks` 示范（有完整三档拆解时，绝不丢失分适应症峰值与 PoS）：
   - `fields`: `{"date":"2026-11-12","firm":"示例投行","action":"重申","rating":"Buy","ptNew":16,"bullV":19,"bearV":4,"pos":"PHL 65%、内异症 60%","peak":"$3.2B（PHL $2.3B + 内异症 $900M）","peakBasis":"分情景概率调整：牛市 $19（PHL $2.7B/75% + 内异症 $1.0B/70%）；基准 $16（PHL $2.3B/65% + 内异症 $900M/60%）；熊市 $4（PHL $900M/25% + 内异症 $300M/20%）","thesis":"维持买入，$16 目标价不变，聚焦 13 周 4 项因果链信号与内异症验证","assumptions":"Q3 R&D/SG&A/现金更新；三档完整分拆如 peakBasis；FY26–28 EPS 模型修正（原→新）","basisSrc":"研报全文 11/12"}`
   - 若原文写 `Price Target: NA`，则省略 `ptNew` 与通用免责 `method`！
3. `expect.views` 示范（禁止把核对清单写浅或漏填对比字段）：
   - `eff`: `"13 周不设绝对发量门槛，看 4 项因果链核对清单：(1) SC 给药维持 >90% PRLR 持续受体占有率；(2) 干净安全/耐受性；(3) 客观生发指标相对安慰剂方向性分离；(4) 毛干粗细/色素沉着/毛囊生物学改善（原话：\"...\"）。是否扣除安慰剂具体量化值未说明"`
   - `frame`: `"压低 13 周绝对数值门槛预期，强调评估暴露量→受体占有率→早期生发信号的因果链，而非直接对比口服竞品 6 个月绝对发量（原话：\"...\"）"`
   - `chg`: `"不变"`，`toneWhy`: `"维持买入与 $16，首次看到全文补全三档情景与 4 项清单"`，`diffStatus`: `"补充细化"`，`diffNote`: `"对比 9/8 仅见 MarketBeat 摘要（旧峰值 22 亿）：本次全文确认总峰值上修至 $3.2B（PHL 2.3B/65%+内异症 0.9B/60%），并新增牛/熊拆分及 13 周 4 项核对清单"`"""


def extract_desk_proposal_items(
    tk,
    t_doc,
    role_label,
    fname,
    summary,
    source_text,
    pdf_link,
    raw_link,
    api_keys,
    call_gemini_fn,
    bj_today,
    extra_note="",
    deadline=None,
):
    """
    三步买方研究员流水线（3-Pass Pipeline）：
    Pass 1: 无损逐页买方阅读笔记（不喂旧库、零 JSON 负担，拉满数字与清单召回率）；
    Pass 2: 对照黄金范例与现有研究台底稿做 Delta 差异映射 + V2 结构化落库；
    Pass 3: 独立买方质检官复核补漏与去套话修复。
    """
    existing_brief = _build_desk_existing_brief(tk, t_doc, bj_today)
    cat_titles = [
        r.get("cat")
        for r in existing_brief.get("expect.reads") or []
        if r.get("cat")
    ]
    if not cat_titles:
        cat_titles = [
            c.get("title")
            for c in existing_brief.get("catalysts") or []
            if c.get("title")
        ]

    is_internal = "内部" in str(role_label or "")
    side_hint = "公司" if is_internal else "投行"
    doc_url = pdf_link or raw_link or ""
    excerpt = str(source_text or summary or "")[:34000]
    note_block = f"【补充场景说明】：{extra_note}\n" if extra_note else ""
    co_name = existing_brief.get("name") or tk

    # -------------------- Pass 1: 无损逐页买方阅读笔记 --------------------
    reading_memo = ""
    pass1_prompt = f"""你是一位顶级的生物科技买方（Buy-side）资深研究员。现在请你专心精读下面这份关于 {tk}（{co_name}）的英文/双语原始文献，生成一份**绝对无损、高密度的买方阅读笔记**（先不考虑研究台 JSON 格式，只管把原文每一页的硬核干货一滴不漏地摘出来）。

⚠️ 逐页精读必须拆透以下 6 大板块（每条务必标注【第 X 页】，关键数字/结论括号附 1 句核心英文原话，原文没写的写「原文未写明」绝不脑补）：
1. 【评级、目标价与三档情景估值拆解】：
   - 评级、目标价与变动方向（若原文写 `Price Target: NA` 或无目标价，必须明确写「无目标价(NA)」，**严禁抄录文末 `VALUATION METHODOLOGY / IMPORTANT DISCLOSURES` 的通用行业模板**）；
   - **必须完整写出牛/基/熊三档每股估值（$）以及每一档对应的分适应症峰值销售、年份、风险调整口径与成功概率 PoS 拆解**。
2. 【即将到来的临床/监管读出：核对清单、指标全表与定调】：
   - 逐项列出所有读出时间窗、读出前核对清单（例如 PK 暴露量、受体占有率 RO 百分比阈值如 >90%、安全性/耐受性、相对安慰剂方向性分离、毛干粗细/色素沉着/毛囊干细胞微环境与祖细胞生物学信号等）；
   - 逐项抄录**全部临床评价指标英文缩写全表**（如 `TAHC, TAHW, TAHD, PRO, repigmentation` 等）、样本量、剂量组（mg/频次）、评估周数、门槛数值及 1 句核心英文原话；
   - 写明原文如何定调（压低还是抬高预期、看暴露量→受体占有率→早期信号的因果链还是对比竞品）。
3. 【新队列、人群分层与时间表变化】：
   - 男性与女性队列、不同适应症必须**严格分开写**（如新开始入组的开放标签女性队列剂量 300mg / 1200mg、入组进度、数据时间窗或 TBD 等）；
   - 时间表相比常规预期有无提前、推迟或不确定性。
4. 【季度实数财务、现金跑道与卖方模型修正】：
   - Q3/最新季度现金与有价证券、R&D 费用（及同比 %）、SG&A（及同比 %）、净亏损、跑道指引（如 `H2:28`）；
   - ⚠️ 财务表格必须先核对表头单位（`$ in thousands` / `$000s` / `$K` 还是 `$ in millions` / `$M`），临床阶段生科公司营收常以千美元计，严禁把 `$837K`（`$0.84M`）错写成 `$837M`！
   - 卖方对 FY26/27/28 EPS、OpEx 或收入预测的具体上修/下修数字（旧值→新值）。
5. 【竞品数据、机制验证、商业化与 KOL 论据】：
   - 提到的竞品分子、临床机制验证证据（如内异症痛经/非经期盆腔痛减少同时保留性激素水平等具体结果）、定价/市场规模/痛点/商业化路径（如自费/DTC）或医生反馈。
6. 【页码索引与跳过的法律披露页】：
   - 按页总结哪些页已提取核心事实，哪些页是纯封面或文末 `Important Disclosures / Analyst Certification / FINRA / 通用估值免责模板` 应跳过。

【标的】：{tk}（{co_name}）
【文献名称】：{fname}
【口径分类】：{role_label}
{note_block}【前置摘要】：{summary}
【逐页净化原文】：
{excerpt}"""

    try:
        raw1, _ = _call_analyst_gemini(call_gemini_fn, api_keys, pass1_prompt, expect_json=False)
        if raw1 and len(str(raw1).strip()) >= 80:
            reading_memo = str(raw1).strip()[:18000]
    except Exception as e1:
        print(f"[WARN] Pass 1 reading memo skipped for {tk} ({fname}): {e1}")

    if deadline is not None and (deadline - time.time()) < 45:
        print(f"[INFO] Aborting Pass 2 for {tk} ({fname}) near deadline ({deadline - time.time():.1f}s left).")
        return [], ""

    doc_input_label = "Pass 1 买方无损阅读笔记" if reading_memo else "逐页净化原文"
    doc_input_body = reading_memo if reading_memo else excerpt

    # -------------------- Pass 2: 黄金范例引导 + Delta 差异映射落库 --------------------
    pass2_prompt = f"""你是《生科标的研究台 V2》的首席生物科技投研结构化引擎。请严格遵循研究台 V2 的 20 条严谨无损铁律与【Delta 增量对比优先原则】，把下面关于 {tk}（{co_name}）的【{doc_input_label}】与【现有研究台数据】交叉比对后，拆解为可写入各模块的独立 `items` 数组。

{_GOLD_FEW_SHOT}

⚠️ 一、格式硬约束（违反会导致前端无法渲染）：
1. **每条 item 只能对应 1 个模块**，`target` 必须是合法白名单之一，**严禁用 `|` 拼接多个模块，也严禁在 `fields` 里嵌套模块数组**。
2. 与「现有研究台数据」中某条是**同一件事但本篇带来了更具体细节或数值修正**时，用 `"action": "update"` + `"index": i`（取自下方 `i` 字段），并在原文字内容后**完整保留原内容再追加新内容并标出处（不删减原文字、不用低层级来源覆盖 SEC 原文已核定字段）**；纯新增事实用 `"action": "add"`。

⚠️ 二、Delta 增量对比与 20 条严谨铁律（逐条落实）：
1. **【预期管理第一铁律 · `expect.views` 绝对必产】与【静态模块查重边界】**：
   - **预期管理（`expect.views`）与评级（`banks`）属于「按时间轴追踪演进的核心账本」**：无论是**公司口径**（财报会/大会/Deck/新闻稿）还是**投行研报**，只要文献谈及任何即将到来的临床/监管/商业化读出（无论门槛数字是新增、细化、口径变化，还是重申维持不变！），**必须为每一个被讨论到的读出各新建 1 条当次日期的 `expect.views` 记录（一家一次一行）**！
   - 若同一篇文献同时讨论了 2 个读出（例如 13 周与 26 周，且均在 `expect.reads` 中），**两个读出必须各自产 1 条 `expect.views`**！
   - **严禁以“该机构/公司旧日期已录过”为由省略 `expect.views`**：若维持原口径不变，照样新建当次日期行并在 `diffStatus` 填 `"始终如一"`（或 `"补充细化"`/`"口径变化"`）、`diffNote` 逐项对比旧日期写明维持什么与新增/细化了什么。
   - **静态防重复边界**：只有 `catalysts`、`market.*`、`competitors`、已有 SEC 10-Q 的 `finance.quarters` 才严禁重复新建；`expect.views` 每次新研报/新会议必落新行！
2. **卖方研报 5 大必抓高信号支柱**（凡笔记/原文出现则必须无损拆透）：
   - **支柱 ① `banks`（投行评级与估值全拆解）**：
     - 字段：`date` (`YYYY-MM-DD`), `firm`（简短标准机构名，与既往 `banks` 一致，如 `TD Cowen` / `BTIG`）, `action`（仅限 `催化剂观察/首次覆盖/上调评级/下调评级/重申/上调目标价/下调目标价/停止覆盖`）, `rating`, `ptOld`（纯数字）, `ptNew`（纯数字，**若原文写 Price Target: NA 或无目标价则必须省略，绝不编造**）, `bullV`（纯数字）, `bearV`（纯数字）, `analyst`, `pos`（各适应症成功概率）, `peak`（峰值销售总额与分拆）, `peakBasis`（年份、是否风险调整、三档情景分适应症峰值与 PoS 等口径）, `method`（如 `rNPV / SOTP`；**严禁抄写文末 `VALUATION METHODOLOGY AND RISKS / IMPORTANT DISCLOSURES` 的通用免责模板！无目标价或无专属方法时省略 `method`**）, `thesis`（优先写本次增量核心变化，禁止公关套话）, `assumptions`（必须完整列出**牛/基/熊三档估值各自对应的分适应症峰值销售与 PoS 拆解**，以及 Q3 R&D/SG&A/现金/跑道与 FY26-28 EPS 模型修正）, `basisSrc`（`"研报全文 YYYY-MM-DD"`）, `url` (`"{doc_url}"`)。
   - **支柱 ② `expect.views`（预期来源，一家一次一行）与 `expect.reads`（仅补明确数字门槛）**：
     - `cat` 必须严格选用现有 `expect.reads` 或关键读出催化剂名之一：`{json.dumps(cat_titles[:10], ensure_ascii=False)}`；对不上具体读出的独立洞见改写 `expect.insights`。
     - `side` 填 `"{side_hint}"`；`src` 投行填简短机构名（与 `banks.firm` 一致），公司填场合名。
     - `eff`：**禁止草率填「未说明」**！凡给出多点读出核对清单（如受试者暴露量/PRLR 受体占有率 >90%/方向性分离/毛干粗细与毛囊生物学）、评价指标清单（如 `TAHC, TAHW, TAHD, PRO and repigmentation`）或具体门槛，**必须逐条无损写入 `eff` 并用括号附 1 句核心英文原话**；仅对确未交代的统计细节标注「未写明是否扣除安慰剂」等。
     - `frame`：写明对方如何定调（如压低 13 周绝对发量预期、强调暴露量→RO→早期信号因果链，附简短英文原话）。
     - `args` / `safety` / `focus`：写清支撑论点、剂量/安全性期望与焦点问题。
     - **必填演进字段**：`tone`（`极度乐观/乐观/中性/谨慎/悲观`）、`chg`（`上调/不变/下调/首次`）、`toneWhy`（措辞或动作依据）、`diffStatus`（`始终如一/补充细化/口径变化/首次披露`）、`diffNote`（逐项对比同机构过往视图：哪些维持不变、哪些是本篇新披露或修改）、`full`（`"是"`）、`url` (`"{doc_url}"`)。
     - 仅当原文给出了明确量化门槛且现有 `expect.reads` 缺失时，用 `action:"update"` + `index` 在保留原文字的前提下补充 `sell`（或 `co`）并标出处。
   - **支柱 ③ 新队列、试验设计与时间表变动（`pipeline` / `catalysts` / `warn`）**：
     - **男女队列及不同适应症严禁混写**，每条标明人群（男性 / 女性 / 适应症）。新开始入组的队列（如女性 PHL 开放标签队列与剂量 `300mg / 1200mg`、预期数据时间窗）必须精准提取！
     - **先比对 `catalysts`**：已有催化剂绝不重复新建；仅披露了全新未收录里程碑时才 `add`。
     - **官方时间表更新必出 `update`**：当公司官方在本次电话会/公告/财报中更新、收窄、推迟或明确了既有未发生催化剂的预期时间窗口（如从 `early '27` 更新为 `2027 Q2`），**必须**输出一条 `{{"action": "update", "target": "catalysts", "index": i, "reason": "管理层更新催化剂时间表（附原话出处）", "fields": {{"date": "YYYY-MM-DD", "label": "如 2027 Q2", "confirmed": "no", "timeNote": "本次最新官方口径（含日期与会议名）"}}}}`（季度按季末如 Q2→`06-30` 且 `confirmed:"no"`；明确具体日期才 `confirmed:"yes"`）。
     - **凡时间表推迟、入组变慢或与公司/机构既往口径矛盾**，必须同时写 `warn`（填 `before` / `after` / `detail`）。
   - **支柱 ④ 财务跑道与季度修正（`finance.quarters` / `banks.assumptions`）**：
     - 严禁用研报覆盖 SEC 10-Q/10-K 已核定的 `finance` 主表字段；若现有 `finance.quarters` 已存在该季度且 `src` 来自 SEC `10-Q` / `10-K` / `8-K`，**严禁再用卖方研报提议 `update` 该季度（哪怕仅追加来源也不允许）**；卖方模型 EPS/OpEx 调整写进 `banks.assumptions`。仅当该季度尚未收录且文献完整披露实际财报数字时，才新建 `finance.quarters`（`period`, `end`, `cash`, `opcf`, `rd`, `sga`, `netLoss`, `revenue`, `src`, `url`）。
   - **支柱 ⑤ 竞品对比、机制验证与商业化洞见（`compLog` / `competitors` / `market.*` / `expect.insights`）**：
     - 竞品动态与机制证据写入 `compLog`（投行转述填 `etype:"第三方评论"`，如涉及具体适应症如内异症/脱发需写清数字与样本）或补充 `competitors`；
     - 市场渗透/痛点/GTM/KOL 观点写入对应 `market.assumptions` / `market.pains` / `market.studies` / `market.voices` / `market.analogs` / `market.gtm` / `market.funnel`（标 `seg`: `"男性"|"女性"|"男女合计"` 与 `src`）；
     - 脱离单次读出的重要洞见写 `expect.insights`（`topic` 仅限 `"医生与患者"|"疗效门槛"|"竞争格局"|"安全与给药"|"商业化"|"管理层可信度"`、`sowhat` 只写原文结论不编造、`mod` 仅限 `""|"comp"|"mkt"|"bv"|"ins"|"warn"|"thesis"|"bench"`，**禁止填人名**）。
3. **大会/炉边谈话/电话会规则（Rule 16）**：默认全部算 `side:"公司"`，主持分析师提问写进 `focus` 不单独记观点；仅当主持人明确说出自己机构的独立判断/量化数字时，另记一行 `side:"投行"` 并在 `venue` 注明「大会主持口头表述，非研报」。
4. **反套话与逐条页码溯源**：
   - **严禁**输出无信息增量的套话（如「业绩平稳」「核心资产具备同类最佳潜力」「验证 AI 平台重要里程碑」）。
   - 每条 `reason` **必须写明页码与段落依据**（如 `第 1 页摘要及财务模型调整段`、`第 3 页 13 周读出 4 项核对清单`）。
   - 必产 1 条 `sources` 来源卡（`fields`: `{{"title": "{fname}", "url": "{doc_url}"}}`）。

三、返回格式（只返回一个合法 JSON 对象）：
{{
  "summary": "参照黄金范例三段式总结：核心增量 + 需要审核人注意：(1)... + 未写入页码与原因/现有已覆盖旧事实",
  "items": [
    {{"action": "add", "target": "banks", "reason": "第 1-2 页评级与三档估值/PoS 拆解", "fields": {{"date": "2026-11-12", "firm": "示例投行", "action": "重申", "rating": "Buy", "ptNew": 16, "bullV": 19, "bearV": 4, "pos": "...", "peak": "...", "peakBasis": "...", "assumptions": "..."}}}},
    {{"action": "add", "target": "expect.views", "reason": "第 3 页 13 周读出核对清单与定调", "fields": {{"cat": "...", "side": "{side_hint}", "src": "...", "date": "2026-11-12", "eff": "...", "frame": "...", "args": "...", "chg": "...", "tone": "...", "toneWhy": "...", "diffStatus": "...", "diffNote": "..."}}}},
    {{"action": "add", "target": "sources", "reason": "自动归档双语对照文献", "fields": {{"title": "{fname}", "url": "{doc_url}"}}}}
  ]
}}

【{tk} 现有研究台数据（查重与增量对比基准）】：
{json.dumps(existing_brief, ensure_ascii=False, separators=(",", ":"))}

【文献名称】：{fname}
【口径分类】：{role_label}
{note_block}【核心摘要】：{summary}
【{doc_input_label}】：
{doc_input_body}"""

    try:
        raw2, _ = _call_analyst_gemini(call_gemini_fn, api_keys, pass2_prompt, expect_json=True)
        if not raw2:
            return [], ""
        parsed2 = _parse_json_safe(raw2)
        raw_items2 = parsed2.get("items") or parsed2.get("proposals") or []
        pass2_items = normalize_proposal_items(
            raw_items2,
            default_date=bj_today,
            default_src=fname,
            default_url=doc_url,
        )
        pass2_items = _drop_redundant_sec_quarter_updates(pass2_items, t_doc, is_internal)
        pass2_summary = str(parsed2.get("summary") or "").strip()
        if not pass2_items:
            return [], ""
    except Exception as e2:
        print(f"[WARN] Pass 2 extraction failed for {tk} ({fname}): {e2}")
        return [], ""

    # -------------------- Pass 3: 独立买方质检官复核补漏 --------------------
    final_items, final_summary = pass2_items, pass2_summary
    if (deadline is None or (deadline - time.time()) >= 35) and reading_memo:
        core_brief_slice = {
            k: existing_brief[k]
            for k in ("symbol", "name", "banks", "expect.views", "expect.reads", "catalysts", "pipeline", "finance.quarters")
            if k in existing_brief
        }
        pass2_payload = {"summary": pass2_summary, "items": pass2_items}
        pass3_prompt = f"""你是《生科标的研究台 V2》的独立买方质检官（QC Auditor）。下面有三份材料：① Pass 1 无损买方阅读笔记（原文实锤）；② Pass 2 生成的结构化提案草稿 JSON；③ 研究台现有核心底稿。
请你以最苛刻的标准逐条核查草稿 JSON，直接输出**修补并完善后的最终 JSON 对象** `{{"summary":"...","items":[...]}}`。

⚠️ 必须逐项检查并直接修复以下 7 项高频毛病：
1. **`expect.views` 必产核查（最高优先级）**：核对 Pass 1 笔记提及的每一个即将到来的读出（13w/26w/Ph2/Ph3/监管等），确认草稿 JSON 已为**每一个被讨论到的读出**产出独立 `expect.views` 条目（含完整 `eff`+英文原句、`frame`、`args`、`chg`、`toneWhy`、`diffStatus`、`diffNote`）；**严禁以“旧日期已录过”为由省略 `expect.views`**！若漏掉任何一条，必须立刻补全！
2. **漏损硬数字与单位核对**：Pass 1 笔记里记到的牛/基/熊三档估值与分适应症峰值/PoS、Q3 R&D/现金/跑道/FY EPS 模型修正、新女性或男性队列剂量与入组进展，草稿 JSON 有无漏掉或写浅？如有，立刻无损补进对应 `banks.assumptions` / `banks.peakBasis` / `expect.views` / `expect.insights` / `pipeline` / `warn`！同时严查所有营收/现金/费用数字的单位（`$000s` 千美元 vs `$M` 百万美元），严禁把千美元错标为百万美元！
3. **`eff` 偷懒检查**：Pass 1 明确有读出核对清单（如 >90% RO、安全性、方向性分离、毛干与毛囊生物学）或评价指标全名（如 `TAHC, TAHW, TAHD, PRO, repigmentation`），草稿的 `expect.views.eff` 有无草率填成「未说明」或过度浓缩？如有，立刻全部无损补回并附 1 句英文原话！
4. **复读旧闻、演进对比与防 SEC 季度覆盖**：草稿有无把【现有核心底稿】同一投行旧研报早已录过的静态事实当作新发现重复新建？若 `finance.quarters` 已有 SEC `10-Q/10-K/8-K` 记录的同一季度，严禁再用卖方研报去 `update`（须删除该冗余条）！`expect.views` 是否完整填写了 `chg`、`toneWhy`、`diffStatus`、`diffNote`（写清相对上次报告变了什么）？如有缺漏，立刻补全并更新 `summary` 中的「需要审核人注意」清单！
5. **防免责模板污染**：若该机构无目标价（NA）而无 `ptNew`，草稿是否在 `banks.method` 错抄了通用估值模板（如 DCF/EV/EBITDA/P/E 等）？如有，必须删除 `method`！
6. **去套话与格式红线**：删除「业绩平稳」「同类最佳潜力」「验证 AI 平台重要里程碑」等空洞套话；确保每条 `reason` 标明页码，每条 `target` 仅为单个白名单模块（严禁 `|`），保留且仅保留 1 条 `sources` 卡（`title`: `"{fname}"`, `url`: `"{doc_url}"`）。
7. 只返回修复后的最终合法 JSON 对象 `{{"summary":"...","items":[...]}}`。

【Pass 1 无损买方阅读笔记】：
{reading_memo[:16000]}

【研究台现有核心底稿】：
{json.dumps(core_brief_slice, ensure_ascii=False, separators=(",", ":"))}

【Pass 2 草稿 JSON（待审核修补）】：
{json.dumps(pass2_payload, ensure_ascii=False, separators=(",", ":"))}"""

        try:
            raw3, _ = _call_analyst_gemini(call_gemini_fn, api_keys, pass3_prompt, expect_json=True)
            if raw3:
                parsed3 = _parse_json_safe(raw3)
                raw_items3 = parsed3.get("items") or parsed3.get("proposals") or []
                audited_items = normalize_proposal_items(
                    raw_items3,
                    default_date=bj_today,
                    default_src=fname,
                    default_url=doc_url,
                )
                audited_items = _drop_redundant_sec_quarter_updates(audited_items, t_doc, is_internal)
                audited_summary = str(parsed3.get("summary") or "").strip()
                if audited_items:
                    final_items, final_summary = audited_items, (audited_summary or pass2_summary)
        except Exception as e3:
            print(f"[WARN] Pass 3 QC audit skipped/fallback to Pass 2 for {tk} ({fname}): {e3}")

    # -------------------- 预期管理专项补拆兜底 (Expectation Views Rescue) --------------------
    if (
        cat_titles
        and not any(it.get("target") == "expect.views" for it in final_items)
        and (deadline is None or deadline - time.time() >= 25)
        and re.search(
            r"(?i)(读出|预期|门槛|口径|定调|readout|interim|topline|endpoint|PoC|PDUFA|13\s*[w周]|26\s*[w周]|Ph\s*[123])",
            doc_input_body,
        )
    ):
        existing_views_slice = (existing_brief.get("expect.views") or [])[:15]
        rescue_prompt = f"""你是《生科标的研究台 V2》的预期管理专项提取引擎。上述流程未能产出 `expect.views`，但本篇文献明确讨论了 {tk} 即将到来的读出/预期管理信息。
请**只生成缺失的 `expect.views` 条目数组**，严格遵守：
1. 对文献中每一个被讨论到的读出（只要匹配以下现有读出名之一），各产 1 条 `target:"expect.views"`（例如同时谈及 13 周与 26 周，则产 2 条！）；
2. `cat` 严格选用：`{json.dumps(cat_titles[:10], ensure_ascii=False)}`；
3. **严禁以旧日期已录过为由省略**：照样新建当次日期行，完整写明 `side` (`"{side_hint}"`)、`src`、`date`、`venue`、`eff`（含全部评价指标/核对清单与 1 句英文原话）、`frame`、`args`、`safety`、`focus`、`tone`、`chg`、`toneWhy`、`diffStatus`、`diffNote`（对比下方现有预期表写了哪些不变/细化/变化）、`full` (`"是"`)、`url` (`"{doc_url}"`)；
4. 只返回合法 JSON：{{"items":[{{"action":"add","target":"expect.views","reason":"第X页 预期管理补拆","fields":{{...}}}}]}}。

【现有 expect.views 对照】：
{json.dumps(existing_views_slice, ensure_ascii=False, separators=(",", ":"))}

【文献名称】：{fname}
【口径分类】：{role_label}
【{doc_input_label}】：
{doc_input_body[:14000]}"""
        try:
            raw_r, _ = _call_analyst_gemini(call_gemini_fn, api_keys, rescue_prompt, expect_json=True)
            if raw_r:
                parsed_r = _parse_json_safe(raw_r)
                raw_items_r = parsed_r.get("items") or parsed_r.get("proposals") or []
                rescue_norm = normalize_proposal_items(
                    raw_items_r,
                    default_date=bj_today,
                    default_src=fname,
                    default_url=doc_url,
                )
                rescue_views = [it for it in rescue_norm if it.get("target") == "expect.views"][:4]
                if rescue_views:
                    final_items = rescue_views + final_items
                    print(f"[INFO] Rescued {len(rescue_views)} expect.views items for {tk} ({fname})")
        except Exception as re_e:
            print(f"[WARN] Expect.views rescue skipped for {tk} ({fname}): {re_e}")

    return final_items, final_summary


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
            patch_doc("tickers", tk, t_doc, timeout=timeout, update_mask=["alerts"])

    if deadline and deadline - time.time() < 50:
        print(f"[INFO] Deferring vault proposal extraction for {tk} ({fname}) to next self-heal pass.")
        return False

    # 2. 按 V2 三步买方流水线拆解 + 档位 A 客观事实全自动落库
    is_official = "内部" in str(role_label or "")
    doc_url = pdf_link or raw_link or ""
    timeline_notes = []
    if is_official and (not deadline or deadline - time.time() >= 75):
        try:
            timeline_notes = sync_official_catalyst_timelines_from_text(
                tk=tk,
                source_title=fname,
                source_date=bj_today,
                source_text=bilingual_md or summary,
                source_url=doc_url,
                api_keys=api_keys,
                call_gemini_fn=call_gemini_fn,
                timeout=timeout,
            )
        except Exception as te:
            print(f"[WARN] Vault timeline sync skipped for {tk} ({fname}): {te}")

    try:
        items, prop_summary = extract_desk_proposal_items(
            tk=tk,
            t_doc=t_doc,
            role_label=role_label,
            fname=fname,
            summary=summary,
            source_text=bilingual_md,
            pdf_link=pdf_link,
            raw_link=raw_link,
            api_keys=api_keys,
            call_gemini_fn=call_gemini_fn,
            bj_today=bj_today,
            deadline=deadline,
        )
        if not items and not timeline_notes:
            return False
        applied_items, remaining_items, applied_notes = apply_tier_a_objective_items(
            tk,
            items or [],
            is_official_source=is_official,
            source_label=f"云盘 {role_label} · {fname}",
            doc_url=doc_url,
            timeout=timeout,
        )
        all_notes = list(timeline_notes) + list(applied_notes)
        prop_id = existing_prop_id or (
            "vault_" + tk.lower() + "_" + hashlib.sha1(f"{fname}_{pdf_link}".encode("utf-8")).hexdigest()[:12]
        )
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if remaining_items:
            prefix = f"✅ 已自动落库 {len(applied_items) + len(timeline_notes)} 项客观事实；以下 {len(remaining_items)} 项待审核：\n" if (applied_items or timeline_notes) else ""
            prop_doc = {
                "id": prop_id,
                "sym": tk,
                "status": "pending",
                "source": f"Google Drive 投研库 · {role_label}",
                "note": f"自动解析自《{fname}》（附双语对照 PDF）",
                "createdAt": preserve_created_at or now_iso,
                "items": remaining_items[:25],
            }
            if prop_summary or prefix:
                prop_doc["summary"] = (prefix + str(prop_summary or ""))[:1500]
        else:
            prop_doc = {
                "id": prop_id,
                "sym": tk,
                "status": "applied",
                "source": f"Google Drive 投研库 · {role_label}",
                "note": f"已全自动同步客观事实（{fname}）",
                "createdAt": preserve_created_at or now_iso,
                "doneAt": now_iso,
                "items": applied_items[:25],
            }
            prop_doc["summary"] = (f"✅ 已全自动落库：{ '；'.join(all_notes) }\n" + str(prop_summary or ""))[:1500]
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

    sheet_url = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}/values/Vault!A2:I"
    req = urllib.request.Request(sheet_url, headers={"Authorization": f"Bearer {access_token}"})
    with urllib.request.urlopen(req, timeout=min(10, max(6, timeout))) as resp:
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
                full_txt = extract_clean_pdf_text_for_desk(raw_bytes, max_chars=34000)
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
        patch_doc("tickers", tk, t_doc, timeout=timeout, update_mask=["sessions"])
        with _CACHE_LOCK:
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

        changed_fields = []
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
            changed_fields.append("sessions")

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
                    changed_fields.append("events")

        if changed_fields:
            patch_doc("tickers", tk, t_doc, timeout=timeout, update_mask=changed_fields)
            with _CACHE_LOCK:
                _TICKER_CACHE["docs"][tk] = t_doc
        return bool(changed_fields)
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
                patch_doc("tickers", tk, t_doc, timeout=timeout, update_mask=["monitor"])
                with _CACHE_LOCK:
                    _TICKER_CACHE["docs"][tk] = t_doc
                updated += 1
        patch_doc("macro", "ir_heartbeat", {"date": utc_today, "bjDate": bj_today, "updated": updated}, timeout=timeout)
        _IR_HB_DATE = utc_today
        return updated
    except Exception:
        return 0


def get_catalyst_radars(force=False, timeout=6):
    """带 10 分钟 TTL 缓存读取 Firestore macro/catalyst_radars；异常时安全返回空结构。"""
    now = time.time()
    with _CACHE_LOCK:
        if not force and _RADAR_CACHE["doc"] is not None and now - _RADAR_CACHE["ts"] < 600:
            return _RADAR_CACHE["doc"]
    if not is_enabled():
        return {"themes": []}
    try:
        doc = get_doc("macro", "catalyst_radars", timeout=timeout) or {"themes": []}
        if not isinstance(doc.get("themes"), list):
            doc["themes"] = []
        with _CACHE_LOCK:
            _RADAR_CACHE["doc"] = doc
            _RADAR_CACHE["ts"] = now
        return doc
    except Exception as e:
        print(f"[WARN] Failed to load catalyst_radars: {e}")
        with _CACHE_LOCK:
            return _RADAR_CACHE["doc"] or {"themes": []}


def get_ticker_context(sym, timeout=6):
    """获取受影响持仓标的的实测基线、判定标尺与竞品映射规则，供同靶点对比分析使用。"""
    if not is_enabled():
        return {}
    try:
        tk = str(sym or "").upper().strip()
        docs, _ = _refresh_caches(timeout=timeout)
        t_doc = docs.get(tk) or get_doc("tickers", tk, timeout=timeout)
        if not t_doc:
            return {}
        return {
            "sym": tk,
            "name": t_doc.get("name", ""),
            "nameZh": t_doc.get("nameZh", ""),
            "pipeline": (t_doc.get("pipeline") or [])[:5],
            "reads": ((t_doc.get("expect") or {}).get("reads") or [])[:5],
            "competitors": (t_doc.get("competitors") or [])[:12],
            "bench": (t_doc.get("bench") or [])[:8],
            "catalysts": [c for c in (t_doc.get("catalysts") or []) if c.get("status") != "取消"][:8],
        }
    except Exception:
        return {}


def sync_competitor_radar_hit(theme, comp, ev, facts, comp_analysis, timeout=8):
    """
    同靶点竞品事件命中雷达后：
    1. 向受影响持仓的 tickers/{sym}.alerts 与 tickers/{sym}.compLog 去重追加对比条目；
    2. 向 macro/catalyst_radars.themes[i].events 去重追加结构化横向对比记录。
    """
    if not is_enabled():
        return False
    bj_today = _today_bj()
    pub_dt = (ev or {}).get("published_at")
    ev_date = pub_dt.strftime("%Y-%m-%d") if hasattr(pub_dt, "strftime") else bj_today
    url = str((ev or {}).get("url") or "").strip()
    comp_tk = str((comp or {}).get("ticker") or (ev or {}).get("stock", {}).get("ticker") or "").upper().strip()
    comp_co = str((comp or {}).get("company") or "").strip()
    asset_name = str((comp or {}).get("asset") or comp_tk or comp_co).strip()
    title_cn = str((comp_analysis or {}).get("title_cn") or (facts or {}).get("title_cn") or (ev or {}).get("title") or "").strip()
    summary_cn = str((comp_analysis or {}).get("summary_cn") or "").strip()
    verdict = str((comp_analysis or {}).get("verdict") or "").strip()
    comparison_md = str((comp_analysis or {}).get("comparison_md") or "").strip()
    impact_raw = str((comp_analysis or {}).get("impact") or "中性").strip()
    if "利多" in impact_raw:
        impact_std = "利多本标的"
    elif "利空" in impact_raw:
        impact_std = "利空本标的"
    else:
        impact_std = "中性"

    theme_id = str((theme or {}).get("id") or "")
    theme_name = str((theme or {}).get("name") or "")
    holdings = [str(s).upper().strip() for s in ((theme or {}).get("holdings") or []) if str(s).strip()]
    docs, _ = _refresh_caches(timeout=4)

    # 1. 更新受影响持仓标的 alerts 与 compLog
    for h_sym in holdings:
        if h_sym not in docs:
            continue
        # 若事件本身就是该持仓自己发的，避免把自己标成竞品告警
        if comp_tk and h_sym == comp_tk:
            continue
        try:
            t_doc = get_doc("tickers", h_sym, timeout=timeout) or docs[h_sym]
            changed_fields = []
            alerts = list(t_doc.get("alerts") or [])
            al_title = f"[雷达 {theme_name[:12]} · {comp_tk or asset_name[:12]}] {title_cn[:80]}"
            if not _is_dup_item(alerts, url, al_title):
                alerts.insert(0, {
                    "date": bj_today,
                    "kind": "竞品",
                    "level": "高",
                    "read": "no",
                    "title": al_title,
                    "detail": f"【{impact_std}】{verdict or summary_cn[:260]}",
                    "url": url,
                })
                t_doc["alerts"] = alerts[:80]
                changed_fields.append("alerts")

            comp_log = list(t_doc.get("compLog") or [])
            change_txt = f"【{impact_std}】{title_cn}：{verdict or summary_cn[:220]}"
            if comparison_md:
                change_txt += f"\n对照要点：{re.sub(r'\\s+', ' ', comparison_md)[:320]}"
            if not _is_dup_item(comp_log, url, change_txt, title_keys=("change",)):
                comp_log.insert(0, {
                    "date": ev_date,
                    "asset": asset_name[:80],
                    "etype": "竞品进展",
                    "change": change_txt[:650],
                    "impact": impact_std,
                    "url": url,
                })
                t_doc["compLog"] = comp_log[:60]
                changed_fields.append("compLog")

            if changed_fields:
                patch_doc("tickers", h_sym, t_doc, timeout=timeout, update_mask=changed_fields)
                with _CACHE_LOCK:
                    _TICKER_CACHE["docs"][h_sym] = t_doc
        except Exception as he:
            print(f"[WARN] Radar ticker sync failed for {h_sym}: {he}")

    # 2. 更新 macro/catalyst_radars 中的赛道雷达事件流
    try:
        radar_doc = get_doc("macro", "catalyst_radars", timeout=timeout) or {"themes": []}
        themes = list(radar_doc.get("themes") or [])
        updated_radar = False
        for th in themes:
            if th.get("id") != theme_id:
                continue
            evs = list(th.get("events") or [])
            ev_id = str((ev or {}).get("id") or hashlib.sha1(f"{comp_tk}_{title_cn}_{url}".encode("utf-8")).hexdigest()[:12])
            if _is_dup_item(evs, url, title_cn):
                break
            evs.insert(0, {
                "id": ev_id,
                "date": ev_date,
                "ticker": comp_tk,
                "company": comp_co,
                "asset": asset_name,
                "title": title_cn[:140],
                "impact": impact_std,
                "verdict": verdict[:320],
                "comparison": (comparison_md or summary_cn)[:900],
                "url": url,
                "affectedHoldings": holdings,
            })
            th["events"] = evs[:20]

            # 若识别到竞品未来会议/财报/读出事件，同步写入对应 watchCompetitors[].upcomingEvents 供时间轴下轨一视同仁展示
            up_ev = (comp_analysis or {}).get("upcoming_event")
            if isinstance(up_ev, dict) and re.match(r"^\d{4}-\d{2}-\d{2}$", str(up_ev.get("date") or "").strip()) and str(up_ev.get("title") or "").strip():
                for cp in (th.get("watchCompetitors") or []):
                    if (comp_tk and str(cp.get("ticker") or "").upper() == comp_tk) or (asset_name and str(cp.get("asset") or "") == asset_name):
                        uplist = list(cp.get("upcomingEvents") or [])
                        up_tit = str(up_ev["title"]).strip()[:120]
                        if not any(u.get("date") == up_ev["date"] and _norm(u.get("title")) == _norm(up_tit) for u in uplist):
                            uplist.insert(0, {
                                "date": str(up_ev["date"]).strip(),
                                "type": str(up_ev.get("type") or "临床数据")[:20],
                                "title": up_tit,
                                "label": str(up_ev.get("label") or up_ev["date"])[:60],
                                "url": url,
                            })
                            cp["upcomingEvents"] = uplist[:12]
                        break
            updated_radar = True
            break
        if updated_radar:
            radar_doc["updatedAt"] = bj_today
            radar_doc["themes"] = themes
            patch_doc("macro", "catalyst_radars", radar_doc, timeout=timeout, update_mask=["updatedAt", "themes"])
            with _CACHE_LOCK:
                _RADAR_CACHE["doc"] = radar_doc
                _RADAR_CACHE["ts"] = time.time()
    except Exception as re_err:
        print(f"[WARN] Radar doc update failed for theme {theme_id}: {re_err}")
    return True
