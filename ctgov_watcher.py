#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ClinicalTrials.gov「静默变更」抢跑雷达 (ctgov_watcher.py)
----------------------------------------------------------
每 12 小时自动抓取持仓标的 + 竞品雷达对应的 ClinicalTrials.gov v2 试验快照存至 Firestore
`macro/ctgov_snapshots`，对以下 5 个核心硬字段做精准低噪 Diff：
1. overallStatus（如 RECRUITING -> ACTIVE_NOT_RECRUITING 入组完成、TERMINATED/SUSPENDED 等）
2. primaryCompletionDate / completionDate（实质提前或推迟 >= 30 天）
3. enrollmentCount（样本量实质变动 >= max(10, 15%)）
4. primaryOutcomes（主要终点指标或评估时间窗实质变更）
5. arms（实验组/剂量组/队列增减）

设计铁律：
- 首次建档基线绝不告警；
- 仅在发生实质变更时推送 `🧬【临床静默变更】`、记录 `Logs` 并写入研究台 `tickers/{tk}.alerts`（带 updateMask）。
"""

import datetime
import hashlib
import html
import json
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import desk_bridge
import gemini_client

_UA = "AntigravityBiotechMonitor/3.0 (neo664939@gmail.com)"
_ACTIVE_STATUSES = frozenset({
    "RECRUITING",
    "ACTIVE_NOT_RECRUITING",
    "ENROLLING_BY_INVITATION",
    "NOT_YET_RECRUITING",
    "AVAILABLE",
})
_STATUS_LABELS = {
    "RECRUITING": "招募中",
    "ACTIVE_NOT_RECRUITING": "入组完成/随访中",
    "ENROLLING_BY_INVITATION": "定向入组中",
    "NOT_YET_RECRUITING": "尚未开始入组",
    "COMPLETED": "试验已完成",
    "TERMINATED": "已提前终止",
    "SUSPENDED": "已暂停",
    "WITHDRAWN": "已撤回",
}


def _clean_sponsor_query(company_name):
    s = str(company_name or "").split(",")[0].strip()
    s = re.sub(
        r"(?i)\b(Inc\.?|Corp\.?|Corporation|Ltd\.?|Limited|LLC|L\.P\.|PLC|N\.V\.|S\.A\.|AG|AB|Co\.?|Holdings?)\b",
        "",
        s,
    )
    return re.sub(r"\s+", " ", s).strip(" ,.-")


def _norm_text_token(s):
    return re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", str(s or "").lower())


def _parse_ct_date(d_str):
    s = str(d_str or "").strip()
    if not s:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        try:
            return datetime.datetime.strptime(s, "%Y-%m-%d").date()
        except Exception:
            return None
    if re.match(r"^\d{4}-\d{2}$", s):
        try:
            return datetime.datetime.strptime(s + "-15", "%Y-%m-%d").date()
        except Exception:
            return None
    return None


def _parse_iso_utc(ts_str):
    s = str(ts_str or "").strip()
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


def _is_relevant_interventional_study(study, cutoff_date_str):
    ps = study.get("protocolSection") or {}
    stm = ps.get("statusModule") or {}
    dsm = ps.get("designModule") or {}
    if dsm.get("studyType") and dsm.get("studyType") != "INTERVENTIONAL":
        return False
    status = str(stm.get("overallStatus") or "").upper()
    last_upd = str((stm.get("lastUpdatePostDateStruct") or {}).get("date") or "")[:10]
    if status not in _ACTIVE_STATUSES and (not last_upd or last_upd < cutoff_date_str):
        return False
    phases = [str(p).upper() for p in (dsm.get("phases") or [])]
    if phases and not any("PHASE" in p for p in phases) and status not in _ACTIVE_STATUSES:
        return False
    return True


def extract_trial_snapshot(study, ticker="", owner_role="holding", affected_holdings=None):
    """提取用于静默变更对比的紧凑试验快照。"""
    ps = study.get("protocolSection") or {}
    idm = ps.get("identificationModule") or {}
    stm = ps.get("statusModule") or {}
    dsm = ps.get("designModule") or {}
    ocm = ps.get("outcomesModule") or {}
    arm = ps.get("armsInterventionsModule") or {}
    spm = ps.get("sponsorCollaboratorsModule") or {}

    nct_id = str(idm.get("nctId") or "").strip().upper()
    if not nct_id:
        return None

    enroll_raw = (dsm.get("enrollmentInfo") or {}).get("count")
    try:
        enroll_cnt = int(enroll_raw) if enroll_raw is not None else 0
    except Exception:
        enroll_cnt = 0

    outcomes = []
    for po in (ocm.get("primaryOutcomes") or [])[:3]:
        meas = re.sub(r"\s+", " ", str(po.get("measure") or "")).strip()[:160]
        tf = re.sub(r"\s+", " ", str(po.get("timeFrame") or "")).strip()[:80]
        if meas:
            outcomes.append({"measure": meas, "timeFrame": tf})

    arms = sorted(
        {
            re.sub(r"\s+", " ", str(ag.get("label") or "")).strip()[:80]
            for ag in (arm.get("armGroups") or [])
            if str(ag.get("label") or "").strip()
        }
    )

    phases = [str(p) for p in (dsm.get("phases") or []) if p]
    sponsor_name = str(((spm.get("leadSponsor") or {}).get("name")) or "").strip()
    return {
        "nctId": nct_id,
        "ticker": str(ticker or "").upper().strip(),
        "ownerRole": owner_role,
        "affectedHoldings": [str(x).upper() for x in (affected_holdings or []) if x],
        "title": str(idm.get("briefTitle") or "")[:180],
        "phase": "/".join(phases) if phases else "N/A",
        "sponsor": sponsor_name[:100],
        "status": str(stm.get("overallStatus") or "").upper(),
        "pcd": str((stm.get("primaryCompletionDateStruct") or {}).get("date") or "")[:10],
        "cd": str((stm.get("completionDateStruct") or {}).get("date") or "")[:10],
        "enrollment": enroll_cnt,
        "primaryOutcomes": outcomes,
        "arms": arms[:12],
        "lastUpdate": str((stm.get("lastUpdatePostDateStruct") or {}).get("date") or "")[:10],
    }


def diff_trial_snapshots(old_snap, new_snap):
    """比对新旧快照，仅返回实质变更清单 [(field, label, old_val, new_val)]。"""
    if not old_snap or not new_snap:
        return []
    changes = []

    # 1. overallStatus
    old_st = str(old_snap.get("status") or "").upper()
    new_st = str(new_snap.get("status") or "").upper()
    if old_st and new_st and old_st != new_st:
        old_cn = f"{old_st}({_STATUS_LABELS.get(old_st, old_st)})"
        new_cn = f"{new_st}({_STATUS_LABELS.get(new_st, new_st)})"
        changes.append(("status", "试验状态变更", old_cn, new_cn))

    # 2. primaryCompletionDate & completionDate (>= 30 天实质变化)
    for fkey, flabel in (("pcd", "主要终点完成日(PCD)"), ("cd", "试验预计完成日(CD)")):
        o_str = str(old_snap.get(fkey) or "").strip()
        n_str = str(new_snap.get(fkey) or "").strip()
        if o_str and n_str and o_str != n_str:
            o_dt = _parse_ct_date(o_str)
            n_dt = _parse_ct_date(n_str)
            if o_dt and n_dt:
                delta = (n_dt - o_dt).days
                if abs(delta) >= 30:
                    dir_tag = f"推迟 {delta} 天" if delta > 0 else f"提前 {abs(delta)} 天"
                    changes.append((fkey, f"{flabel}{dir_tag}", o_str, n_str))

    # 3. enrollment (>= max(10, 15%))
    o_enr = int(old_snap.get("enrollment") or 0)
    n_enr = int(new_snap.get("enrollment") or 0)
    if o_enr > 0 and n_enr > 0 and o_enr != n_enr:
        min_delta = max(10, int(o_enr * 0.15))
        if abs(n_enr - o_enr) >= min_delta:
            pct = (n_enr - o_enr) / float(o_enr) * 100.0
            changes.append(("enrollment", f"入组目标人数调整 ({pct:+.0f}%)", str(o_enr), str(n_enr)))

    # 4. primaryOutcomes 实质变化
    o_po_set = {
        (_norm_text_token(x.get("measure")), _norm_text_token(x.get("timeFrame")))
        for x in (old_snap.get("primaryOutcomes") or [])
        if _norm_text_token(x.get("measure"))
    }
    n_po_set = {
        (_norm_text_token(x.get("measure")), _norm_text_token(x.get("timeFrame")))
        for x in (new_snap.get("primaryOutcomes") or [])
        if _norm_text_token(x.get("measure"))
    }
    if o_po_set and n_po_set and o_po_set != n_po_set:
        o_txt = "; ".join(x.get("measure", "")[:60] for x in (old_snap.get("primaryOutcomes") or [])[:2])
        n_txt = "; ".join(x.get("measure", "")[:60] for x in (new_snap.get("primaryOutcomes") or [])[:2])
        changes.append(("primaryOutcomes", "主要终点/评估窗口变更", o_txt, n_txt))

    # 5. arms 队列增减
    o_arms = {_norm_text_token(a): a for a in (old_snap.get("arms") or []) if _norm_text_token(a)}
    n_arms = {_norm_text_token(a): a for a in (new_snap.get("arms") or []) if _norm_text_token(a)}
    if o_arms and n_arms and set(o_arms.keys()) != set(n_arms.keys()):
        added = [n_arms[k] for k in sorted(set(n_arms.keys()) - set(o_arms.keys()))]
        removed = [o_arms[k] for k in sorted(set(o_arms.keys()) - set(n_arms.keys()))]
        changes.append((
            "arms",
            "实验分组/剂量队列调整",
            f"移除: {', '.join(removed) or '无'}",
            f"新增: {', '.join(added) or '无'}",
        ))

    return changes


def fetch_studies_for_sponsor(company_name, page_size=25, timeout=10):
    clean_co = _clean_sponsor_query(company_name)
    if not clean_co or len(clean_co) < 3:
        return []
    url = (
        f"https://clinicaltrials.gov/api/v2/studies?"
        f"query.spons={urllib.parse.quote(clean_co)}&pageSize={int(page_size)}&sort=LastUpdatePostDate:desc"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    studies = data.get("studies") or []
    co_first = clean_co.split()[0].lower()
    matched = []
    for st in studies:
        lead = str((((st.get("protocolSection") or {}).get("sponsorCollaboratorsModule") or {}).get("leadSponsor") or {}).get("name") or "").lower()
        if co_first and len(co_first) >= 4 and co_first not in lead:
            continue
        matched.append(st)
    return matched


def fetch_studies_for_term(query_term, page_size=8, timeout=10):
    term = str(query_term or "").strip()
    if not term or len(term) < 3:
        return []
    url = (
        f"https://clinicaltrials.gov/api/v2/studies?"
        f"query.term={urllib.parse.quote(term)}&pageSize={int(page_size)}&sort=LastUpdatePostDate:desc"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return data.get("studies") or []


def sync_ctgov_silent_changes(
    access_token,
    config,
    portfolio,
    processed_ids,
    send_pushplus_fn=None,
    append_log_fn=None,
    deadline=None,
    scan_interval_sec=43200,
    force=False,
):
    """
    每 12 小时巡检 ClinicalTrials.gov 静默变更并与 Firestore `macro/ctgov_snapshots` 对比。
    返回触发的实质变更告警数量。
    """
    if not portfolio or not desk_bridge.is_enabled():
        return 0
    if deadline and deadline - time.time() < 60:
        return 0

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    try:
        doc = desk_bridge.get_doc("macro", "ctgov_snapshots", timeout=8) or {}
    except Exception as e:
        print(f"[WARN] ctgov_watcher failed loading macro/ctgov_snapshots: {e}")
        return 0

    last_dt = _parse_iso_utc(doc.get("updatedAt"))
    if not force and last_dt and (now_utc - last_dt).total_seconds() < scan_interval_sec:
        return 0

    old_trials = dict(doc.get("trials") or {})
    cutoff_str = (now_utc - datetime.timedelta(days=540)).strftime("%Y-%m-%d")

    # 1. 收集持仓 + 赛道雷达竞品
    targets = []
    seen_tk = set()
    for s in portfolio:
        tk = str(s.get("ticker") or "").upper().strip()
        co = str(s.get("company") or "").strip()
        if tk and co and tk != "GENSCI" and tk not in seen_tk:
            seen_tk.add(tk)
            targets.append(("holding", tk, co, [tk], ""))

    try:
        radar_doc = desk_bridge.get_catalyst_radars(timeout=6) or {}
        for th in (radar_doc.get("themes") or []):
            holdings = [str(h).upper().strip() for h in (th.get("holdings") or []) if h]
            for cp in (th.get("watchCompetitors") or [])[:6]:
                cp_tk = str(cp.get("ticker") or "").upper().strip()
                cp_co = str(cp.get("company") or "").strip()
                cp_asset = str(cp.get("asset") or "").strip()
                if cp_tk and cp_tk in seen_tk:
                    continue
                if cp_co or cp_asset:
                    targets.append(("competitor", cp_tk or cp_asset[:12].upper(), cp_co, holdings, cp_asset))
    except Exception:
        pass

    new_trials = dict(old_trials)
    pending_alerts = []

    def _fetch_target(tgt):
        role, tk, co, aff, asset = tgt
        if role == "holding":
            raw_list = fetch_studies_for_sponsor(co, page_size=25, timeout=10)
        elif co:
            raw_list = fetch_studies_for_sponsor(co, page_size=10, timeout=10)
            if not raw_list and asset:
                raw_list = fetch_studies_for_term(asset, page_size=8, timeout=10)
        else:
            raw_list = fetch_studies_for_term(asset, page_size=8, timeout=10)
        snaps = []
        for st in raw_list:
            if not _is_relevant_interventional_study(st, cutoff_str):
                continue
            sn = extract_trial_snapshot(st, ticker=tk, owner_role=role, affected_holdings=aff)
            if sn:
                snaps.append(sn)
        return snaps

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_fetch_target, t) for t in targets]
        for fut in as_completed(futs):
            try:
                for sn in (fut.result() or []):
                    nct_id = sn["nctId"]
                    prev_sn = old_trials.get(nct_id)
                    if prev_sn:
                        chgs = diff_trial_snapshots(prev_sn, sn)
                        if chgs:
                            pending_alerts.append((sn, chgs))
                    new_trials[nct_id] = sn
            except Exception as fe:
                print(f"[WARN] ctgov_watcher study fetch error: {fe}")

    # 限制保留最近 400 个活跃试验快照防文档膨胀
    if len(new_trials) > 400:
        sorted_items = sorted(
            new_trials.items(),
            key=lambda kv: str((kv[1] or {}).get("lastUpdate") or ""),
            reverse=True,
        )[:400]
        new_trials = dict(sorted_items)

    try:
        desk_bridge.patch_doc(
            "macro",
            "ctgov_snapshots",
            {"updatedAt": now_utc.isoformat(), "trials": new_trials},
            timeout=10,
            update_mask=["updatedAt", "trials"],
        )
    except Exception as se:
        print(f"[WARN] ctgov_watcher failed saving macro/ctgov_snapshots: {se}")

    api_key = (config.get("GEMINI_API_KEY") or "").strip()
    push_token = (config.get("PUSHPLUS_TOKEN") or "").strip()
    alerted = 0

    for sn, chgs in pending_alerts[:8]:
        if deadline and deadline - time.time() < 25:
            break
        nct_id = sn["nctId"]
        diff_sig = "|".join(f"{f}:{o}->{n}" for f, _, o, n in chgs)
        ev_id = f"CTGOV_{nct_id}_{hashlib.sha1(diff_sig.encode('utf-8')).hexdigest()[:10]}"
        if ev_id in processed_ids:
            continue

        tk = sn["ticker"]
        role_badge = "竞品" if sn["ownerRole"] == "competitor" else "持仓"
        aff_str = "/".join(sn.get("affectedHoldings") or [tk])
        chg_lines_txt = "\n".join(f"• {lbl}：{ov} → {nv}" for _, lbl, ov, nv in chgs)
        chg_lines_html = "".join(
            f"<li><b>{html.escape(lbl)}：</b>{html.escape(ov)} → <b>{html.escape(nv)}</b></li>"
            for _, lbl, ov, nv in chgs
        )

        ai_note = ""
        if api_key:
            prompt = (
                f"你是生物医药买方临床尽调分析师。ClinicalTrials.gov 刚刚检测到 {tk}（{role_badge}，关联 {aff_str}）"
                f"试验 {nct_id}（{sn['phase']} · {sn['title']}）发生静默注册表修改：\n{chg_lines_txt}\n\n"
                f"请用中文在 150 字以内直击要点研判：这属于哪类信号（如入组完成/读出提前、延期、改终点或扩样本、终止风险），"
                f"以及投资者接下来应核查什么（禁止废话）。"
            )
            ai_note, _ = gemini_client.call_gemini(api_key, prompt, expect_json=False, deep_thinking=False, deadline=deadline)

        first_lbl = chgs[0][1]
        p_title = f"🧬【临床静默变更】{tk} | {nct_id} {first_lbl[:18]}"
        bj_now = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
        ct_url = f"https://clinicaltrials.gov/study/{nct_id}"
        ai_html = (
            f"<div style='background:#fef3c7;border-left:3px solid #d97706;padding:8px 10px;margin:8px 0;'>"
            f"💡 <b>买方速判：</b>{html.escape(ai_note.strip())}</div>"
            if ai_note else ""
        )
        p_html = (
            f"<div style='font-family:sans-serif;line-height:1.65;font-size:14px;'>"
            f"<p style='margin:0 0 6px;'><b>{html.escape(p_title)}</b></p>"
            f"<p style='font-size:12.5px;color:#475569;margin:0 0 8px;'>🕒 {bj_now} 北京时间 ｜ 📡 ClinicalTrials.gov v2 官方快照对比（{html.escape(sn['phase'])}）</p>"
            f"<p style='margin:4px 0;'><b>试验：</b>{html.escape(sn['title'])}<br><b>申办方：</b>{html.escape(sn['sponsor'])}（关联：{html.escape(aff_str)}）</p>"
            f"<ul style='padding-left:18px;margin:6px 0;'>{chg_lines_html}</ul>"
            f"{ai_html}"
            f"<p style='font-size:12.5px;margin-top:8px;'><a href='{ct_url}'>🔗 查看 ClinicalTrials.gov 原记录</a></p>"
            f"</div>"
        )
        if send_pushplus_fn and push_token:
            send_pushplus_fn(push_token, p_title, p_html)
        processed_ids.add(ev_id)
        if append_log_fn and access_token:
            bj_ts = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
            try:
                append_log_fn(access_token, [
                    bj_ts, tk, f"ClinicalTrials.gov {nct_id}", "临床静默变更", 8,
                    f"{sn['title']}\n{chg_lines_txt}", (ai_note or "").strip(), ct_url, ev_id
                ])
            except Exception as ale:
                print(f"[WARN] append_log failed for {ev_id}: {ale}")

        # 增量写入研究台对应标的高亮 alerts（严格使用 update_mask）
        bj_day = bj_now[:10]
        for target_sym in (sn.get("affectedHoldings") or [tk]):
            try:
                t_doc, upd_ts = desk_bridge.get_doc_with_meta("tickers", target_sym, timeout=6)
                if not t_doc:
                    continue
                alerts = list(t_doc.get("alerts") or [])
                al_title = f"[临床静默变更 {nct_id}] {first_lbl}"
                if not desk_bridge._is_dup_item(alerts, ct_url, al_title):
                    alerts.insert(0, {
                        "date": bj_day,
                        "kind": "竞品" if sn["ownerRole"] == "competitor" else "临床",
                        "level": "高",
                        "read": "no",
                        "title": al_title[:120],
                        "detail": f"{chg_lines_txt} {('｜ ' + ai_note.strip()[:160]) if ai_note else ''}",
                        "url": ct_url,
                    })
                    desk_bridge.patch_doc(
                        "tickers",
                        target_sym,
                        {"alerts": alerts[:80]},
                        timeout=6,
                        update_mask=["alerts"],
                        expected_update_time=upd_ts or None,
                    )
            except Exception as dbe:
                print(f"[WARN] ctgov_watcher desk alert update failed for {target_sym}: {dbe}")
        alerted += 1

    return alerted
