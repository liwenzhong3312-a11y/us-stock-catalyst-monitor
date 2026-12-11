#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
StockAnalysis.com 官方文字实录自动抓取、双语 PDF 精译与研究台预期/催化剂抽取引擎
----------------------------------------------------------------------------
核心能力：
1. 直连 StockAnalysis SvelteKit `__data.json` 接口，1 秒获取美股生物医药财报会、
   投行医疗大会炉边谈话（Jefferies/Citi/Evercore/Piper Sandler 等）及临床专题解读会
   完整官方英文逐字稿（零登录、零反爬、无需昂贵音频嗅探与 ffmpeg 切片）。
2. 自动去重（Firestore `macro/transcript_watcher` + Google Sheet `Vault` 表防重）与礼貌节流。
3. 复用 `webcast_pipeline.finalize_transcript_to_vault_and_desk` 全链路闭环：
   英文原稿 PDF -> PyMuPDF 左英右中双栏全文 `[译].pdf` -> Google Drive `01_公司内部官方口径` ->
   Google Sheet `Vault` 登记 -> Gemini 三步买方流水线提炼催化剂/官方口径（过滤低权益合作管线）->
   研究台 `proposals` + `sessions` 自动更新 -> 微信 PushPlus 推送。
"""

import datetime
import hashlib
import html as html_lib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import desk_bridge
import vault_sync

CHROME_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/html,application/xhtml+xml,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}


def decode_sveltekit_data(arr, idx=0, _memo=None):
    """解码 SvelteKit __data.json devalue 扁平索引数组格式。"""
    if _memo is None:
        _memo = {}
    if isinstance(idx, int):
        if idx < 0 or idx >= len(arr):
            return None
        if idx in _memo:
            return _memo[idx]
        val = arr[idx]
    else:
        return idx

    if isinstance(val, dict):
        out = {}
        _memo[idx] = out
        for k, v in val.items():
            out[k] = decode_sveltekit_data(arr, v, _memo) if isinstance(v, int) else v
        return out
    if isinstance(val, list):
        out = []
        _memo[idx] = out
        for v in val:
            out.append(decode_sveltekit_data(arr, v, _memo) if isinstance(v, int) else v)
        return out
    return val


def _fetch_sa_json(url, timeout=15):
    req = urllib.request.Request(url, headers=CHROME_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_transcript_list(ticker, timeout=15):
    """获取某美股代码在 StockAnalysis 的全部会议实录元数据列表；若未收录(404)返回 []。"""
    sym_low = str(ticker or "").strip().lower()
    if not sym_low or not re.match(r"^[a-z]{1,6}$", sym_low):
        return []
    url = f"https://stockanalysis.com/stocks/{sym_low}/transcripts/__data.json"
    try:
        payload = _fetch_sa_json(url, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return []
        raise
    nodes = payload.get("nodes") or []
    if len(nodes) < 3 or not isinstance(nodes[2], dict) or not nodes[2].get("data"):
        return []
    decoded = decode_sveltekit_data(nodes[2]["data"], 0)
    if not isinstance(decoded, dict):
        return []
    items = decoded.get("transcripts") or []
    return [x for x in items if isinstance(x, dict) and x.get("detailSlug")]


def fetch_transcript_detail(ticker, detail_slug, timeout=15):
    """获取单场会议的完整逐字稿结构化数据。"""
    sym_low = str(ticker or "").strip().lower()
    slug_clean = str(detail_slug or "").strip().strip("/")
    url = f"https://stockanalysis.com/stocks/{sym_low}/transcripts/{slug_clean}/__data.json"
    payload = _fetch_sa_json(url, timeout=timeout)
    nodes = payload.get("nodes") or []
    if len(nodes) < 3 or not isinstance(nodes[2], dict) or not nodes[2].get("data"):
        return None
    decoded = decode_sveltekit_data(nodes[2]["data"], 0)
    if not isinstance(decoded, dict):
        return None
    return decoded.get("transcriptQuarter") or None


def build_verbatim_transcript_text(tq):
    """将 transcriptQuarter 中的说话人段落与问答完整拼接为易读的英文逐字稿全文。"""
    if not isinstance(tq, dict):
        return ""
    lines = []
    title = str(tq.get("eventTitle") or "").strip()
    dt = str(tq.get("eventDate") or "").strip()
    if title or dt:
        lines.append(f"EVENT: {title} ({dt})")
    summary_short = str(tq.get("summaryShort") or "").strip()
    if summary_short:
        lines.append(f"EXECUTIVE SUMMARY: {summary_short}")
    lines.append("")

    turns = tq.get("transcriptTurns") or []
    if turns:
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            speaker = str(
                turn.get("speaker")
                or turn.get("name")
                or turn.get("speakerName")
                or ""
            ).strip()
            role = str(turn.get("role") or "").strip()
            company = str(turn.get("company") or "").strip()
            meta_parts = [p for p in (speaker, role, company) if p]
            if meta_parts:
                lines.append(f"[{ ' | '.join(meta_parts) }]")
            paras = turn.get("paragraphs") or []
            para_texts = []
            for p in paras:
                if isinstance(p, list):
                    seg = " ".join(
                        str(seg_obj.get("text") or "").strip()
                        for seg_obj in p
                        if isinstance(seg_obj, dict) and seg_obj.get("text")
                    ).strip()
                    if seg:
                        para_texts.append(seg)
                elif isinstance(p, dict) and p.get("text"):
                    para_texts.append(str(p["text"]).strip())
                elif isinstance(p, str) and p.strip():
                    para_texts.append(p.strip())
            if para_texts:
                lines.append("\n".join(para_texts))
                lines.append("")

    text = "\n".join(lines).strip()
    if len(text) < 400 and tq.get("summaryLongHtml"):
        raw_html = html_lib.unescape(re.sub(r"<[^>]+>", "\n", str(tq.get("summaryLongHtml"))))
        raw_html = re.sub(r"\n{3,}", "\n\n", raw_html).strip()
        text = (text + "\n\n" + raw_html).strip()
    return text


def _safe_slug_label(ticker, detail_slug, event_title, event_date):
    raw_tit = str(event_title or detail_slug or "Transcript").strip()
    clean_tit = re.sub(r"^\d+-", "", raw_tit)
    clean_tit = re.sub(r"[^A-Za-z0-9\-\s]+", "", clean_tit).strip()
    clean_tit = re.sub(r"\s+", "_", clean_tit)[:48] or "Transcript"
    dt = str(event_date or "").strip()[:10] or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    return f"{dt}-{ticker.upper()}_{clean_tit}"


def find_matching_transcript(ticker, event_date="", conf_title="", max_age_days=45):
    """
    供 webcast_pipeline 在抓音频前优先查询 StockAnalysis 是否已有官方文字实录。
    匹配则返回 listing item dict，否则返回 None。
    """
    try:
        items = fetch_transcript_list(ticker)
    except Exception:
        return None
    if not items:
        return None

    target_dt = None
    if event_date and re.match(r"^\d{4}-\d{2}-\d{2}$", str(event_date)):
        target_dt = datetime.datetime.strptime(event_date, "%Y-%m-%d")

    kw_tokens = [
        w.lower()
        for w in re.findall(r"[A-Za-z0-9]{2,}", str(conf_title or ""))
        if w.lower() not in ("global", "healthcare", "conference", "annual", "investor", "2025", "2026", "2027", "the", "and")
    ]
    if any(cn in str(conf_title or "") for cn in ("财报", "业绩", "季报", "年报")):
        kw_tokens.extend(["q1", "q2", "q3", "q4", "fy", "earnings"])

    for it in items[:10]:
        dt_str = str(it.get("eventDate") or "")[:10]
        tit = str(it.get("eventTitle") or "").lower()
        slug = str(it.get("detailSlug") or "").lower()
        if target_dt and re.match(r"^\d{4}-\d{2}-\d{2}$", dt_str):
            it_dt = datetime.datetime.strptime(dt_str, "%Y-%m-%d")
            diff_days = abs((it_dt - target_dt).days)
            if diff_days <= 3:
                if not kw_tokens or any(k in tit or k in slug for k in kw_tokens):
                    return it
                # 同日仅有 1 场且无其它强冲突词时直接命中
                if diff_days <= 1:
                    return it
        elif kw_tokens and any(k in tit or k in slug for k in kw_tokens):
            if re.match(r"^\d{4}-\d{2}-\d{2}$", dt_str):
                it_dt = datetime.datetime.strptime(dt_str, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                age_days = (now_utc - it_dt).days
                if 0 <= age_days <= max_age_days:
                    return it
    return None


def _parse_iso_utc(dt_str):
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


def process_single_transcript(
    access_token,
    config,
    stock,
    item,
    send_pushplus_fn=None,
    send_push=True,
    job_doc=None,
    deadline=None,
):
    """
    下载单篇 StockAnalysis 实录并执行全套闭环：
    英文原稿 PDF -> 左英右中双栏 [译].pdf -> Google Sheet Vault -> 买方 3-Pass 提案与 session -> 微信推送。
    返回结构化 result dict。
    """
    import webcast_pipeline

    sym = str(stock.get("ticker") or "").upper().strip()
    slug = str(item.get("detailSlug") or "").strip()
    event_date = str(item.get("eventDate") or "")[:10]
    event_title = str(item.get("eventTitle") or slug).strip()
    if not event_title or event_title.lower() in ("study update", "study result"):
        # 从 summaryShort 首句补充一点可读标识
        ss = str(item.get("summaryShort") or "").split(".")[0].strip()
        if ss:
            event_title = f"{event_title} ({ss[:48]})"

    tq = fetch_transcript_detail(sym, slug)
    if not tq:
        return {"ok": False, "error": f"Empty detail for {sym}/{slug}"}
    transcript_text = build_verbatim_transcript_text(tq)
    if len(transcript_text) < 600:
        return {"ok": False, "error": f"Transcript too short ({len(transcript_text)} chars) for {sym}/{slug}"}

    source_url = f"https://stockanalysis.com/stocks/{sym.lower()}/transcripts/{slug}/"
    base_name = _safe_slug_label(sym, slug, tq.get("eventTitle") or event_title, event_date)

    # 创建或复用 Firestore proposals 文档，确保 extract_desk_proposal_items 产出全部归档并更新 session
    local_job = job_doc
    if local_job is None and desk_bridge.is_enabled():
        slug_hash = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:8]
        safe_pid = re.sub(r"[^a-z0-9_]", "_", f"sa_{sym.lower()}_{slug[:28]}_{slug_hash}")
        existing_job = None
        try:
            existing_job = desk_bridge.get_doc("proposals", safe_pid, timeout=6)
        except Exception:
            existing_job = None
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        local_job = {
            "id": safe_pid,
            "sym": sym,
            "status": "queued_transcript",
            "webcastUrl": source_url,
            "confTitle": tq.get("eventTitle") or event_title,
            "eventDate": event_date,
            "source": f"StockAnalysis 官方文字实录 · {tq.get('eventTitle') or event_title}",
            "summary": "正在将 StockAnalysis 英文实录精译为双语 PDF 并提炼官方预期与催化剂…",
            "items": [],
            "createdAt": (existing_job or {}).get("createdAt") or now_iso,
        }
        try:
            desk_bridge.patch_doc(
                "proposals",
                safe_pid,
                {k: v for k, v in local_job.items() if k != "id"},
                timeout=8,
            )
        except Exception:
            pass

    push_fn = send_pushplus_fn if (send_push and send_pushplus_fn) else None

    # 补充权益口径守则进 finalize_transcript_to_vault_and_desk 内部（在 extract_desk_proposal_items 中生效）
    webcast_pipeline.finalize_transcript_to_vault_and_desk(
        access_token=access_token,
        config=config,
        stock=stock,
        base_name=base_name,
        conf_title=tq.get("eventTitle") or event_title,
        event_date=event_date,
        source_url=source_url,
        transcript_text=transcript_text,
        send_pushplus_fn=push_fn,
        job_doc=local_job,
        deadline=deadline,
    )

    # 在 Vault 表额外写入一条精确去重标记，或直接读取 local_job 最新状态
    return {
        "ok": True,
        "sym": sym,
        "slug": slug,
        "eventDate": event_date,
        "eventTitle": tq.get("eventTitle") or event_title,
        "baseName": base_name,
        "sourceUrl": source_url,
        "chars": len(transcript_text),
        "summaryShort": tq.get("summaryShort") or item.get("summaryShort") or "",
        "job": local_job or {},
    }


def sync_stockanalysis_transcripts(
    access_token,
    config,
    portfolio,
    send_pushplus_fn=None,
    deadline=None,
    max_items=2,
    scan_interval_sec=7200,
    max_age_days=30,
):
    """
    周期巡检全部持仓/关注标的在 StockAnalysis 上新发布的会议实录。
    每 scan_interval_sec (默认 2 小时) 扫描一次，单轮最多处理 max_items 篇。
    """
    if not portfolio:
        return 0

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    watcher = {}
    if desk_bridge.is_enabled():
        try:
            watcher = desk_bridge.get_doc("macro", "transcript_watcher", timeout=6) or {}
        except Exception:
            watcher = {}

    last_dt = _parse_iso_utc(watcher.get("updatedAt"))
    if last_dt and (now_utc - last_dt).total_seconds() < scan_interval_sec:
        return 0

    seen_slugs = set(watcher.get("seenSlugs") or [])
    # 同步检查 Google Sheet Vault 与研究台已有 proposals 避免重复
    try:
        v_ids, _ = vault_sync.load_vault_sheet_records(access_token)
    except Exception:
        v_ids = set()

    existing_props = {}
    if desk_bridge.is_enabled():
        try:
            existing_props = desk_bridge.list_collection("proposals", timeout=8)
        except Exception:
            existing_props = {}

    min_date = (now_utc - datetime.timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    uniq_stocks = []
    seen_sym = set()
    for s in portfolio:
        tk = str(s.get("ticker") or "").upper().strip()
        if tk and tk not in seen_sym and tk != "GENSCI":
            seen_sym.add(tk)
            uniq_stocks.append(s)

    processed = 0
    completed_full_scan = True
    for stock in uniq_stocks:
        if processed >= max_items:
            completed_full_scan = False
            break
        if deadline and deadline - time.time() < 120:
            completed_full_scan = False
            break
        sym = str(stock["ticker"]).upper().strip()
        try:
            items = fetch_transcript_list(sym, timeout=12)
            time.sleep(0.5)
        except Exception as e:
            print(f"[WARN] StockAnalysis list failed for {sym}: {e}")
            continue

        for it in items[:8]:
            if processed >= max_items:
                completed_full_scan = False
                break
            if deadline and deadline - time.time() < 120:
                completed_full_scan = False
                break
            slug = str(it.get("detailSlug") or "").strip()
            dt_str = str(it.get("eventDate") or "")[:10]
            if not slug or not dt_str or dt_str < min_date:
                continue
            key = f"{sym}:{slug}"
            if key in seen_slugs:
                continue

            # 若同名 sa_ 提案已存在，则标记 seen 跳过
            slug_hash = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:8]
            safe_pid = re.sub(r"[^a-z0-9_]", "_", f"sa_{sym.lower()}_{slug[:28]}_{slug_hash}")
            legacy_pid = re.sub(r"[^a-z0-9_]", "_", f"sa_{sym.lower()}_{slug[:32]}")
            if safe_pid in existing_props or legacy_pid in existing_props:
                seen_slugs.add(key)
                continue

            # 若已有同日同会议的 WC_ 成功转译记录也跳过避免重复
            tit_low = str(it.get("eventTitle") or "").lower()
            already_wc = any(
                p.get("sym") == sym
                and p.get("eventDate") == dt_str
                and p.get("status") in ("pending", "applied")
                and (
                    ("jefferies" in tit_low and "jefferies" in str(p.get("confTitle") or "").lower())
                    or ("evercore" in tit_low and "evercore" in str(p.get("confTitle") or "").lower())
                    or ("citi" in tit_low and "citi" in str(p.get("confTitle") or "").lower())
                    or ("piper" in tit_low and "piper" in str(p.get("confTitle") or "").lower())
                )
                for p in existing_props.values()
            )
            if already_wc or f"SA_{sym}_{slug}" in v_ids:
                seen_slugs.add(key)
                continue

            try:
                res = process_single_transcript(
                    access_token=access_token,
                    config=config,
                    stock=stock,
                    item=it,
                    send_pushplus_fn=send_pushplus_fn,
                    send_push=True,
                    deadline=deadline,
                )
                if res.get("ok"):
                    seen_slugs.add(key)
                    processed += 1
                    print(f"[INFO] StockAnalysis processed {sym} {slug} ({res.get('chars')} chars)")
                else:
                    print(f"[WARN] StockAnalysis skipped {sym} {slug}: {res.get('error')}")
            except Exception as pe:
                print(f"[WARN] StockAnalysis processing error for {sym} {slug}: {pe}")

    if desk_bridge.is_enabled():
        try:
            watcher_patch = {"seenSlugs": list(seen_slugs)[-500:]}
            if completed_full_scan:
                watcher_patch["updatedAt"] = now_utc.isoformat()
            desk_bridge.patch_doc(
                "macro",
                "transcript_watcher",
                watcher_patch,
                timeout=8,
                update_mask=list(watcher_patch.keys()),
            )
        except Exception as we:
            print(f"[WARN] Failed updating macro/transcript_watcher: {we}")

    return processed
