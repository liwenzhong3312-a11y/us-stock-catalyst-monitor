#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
研究台统一智能自动状态管家 (desk_state_agent.py)
-------------------------------------------------
单一职责：对研究台全部已建档标的平等执行全自动状态体检与一手证据对账，
彻底替代零散一次性补丁：
1. 0-Token 确定性体检：识别「下一个关键催化剂空白」「过期未收口」「有积压客观待审」「超过 12h 未成功对账 / 上次失败需续跑」；
2. 4 路官方一手证据聚合：StockAnalysis 近 90 天实录 + ClinicalTrials.gov v2 活跃试验 + Vault 官方摘要 + 研究台已归档官方公告；
3. 单次结构化对账（补空白 + 校准滞后时间 + 收口过期节点 + 新增官方预期视图），严格保护 by='本人' / '★'；
4. 失败诚实记录 `retry_needed`（绝不写 `lastSuccessAt` 假完成），下一轮自动续跑；
5. 证据指纹未变且状态健康的标的 0-Token 短路跳过。
"""

import argparse
import datetime
import hashlib
import json
import re
import sys
import time
import urllib.error

import ctgov_watcher
import desk_bridge
import gemini_client
import stockanalysis_transcripts
import vault_sync

AGENT_VERSION = "v3"

_ROUTINE_CONF_RE = re.compile(
    r"(?i)(j\.?\s*p\.?\s*morgan|\bjpm\b|jefferies|evercore|healthconx|citi\b|ubs\b|"
    r"stifel|piper\s*sandler|cowen|leerink|guggenheim|morgan\s*stanley|goldman\s*sachs|"
    r"bofa|barclays|cantor|truist|needham|oppenheimer|wells\s*fargo|fireside\s*chat|"
    r"healthcare\s*conference|investor\s*(?:conference|day)|biopharma\s*conference|炉边谈话|投行大会)"
)
_SUBSTANTIVE_EVENT_RE = re.compile(
    r"(?i)(readout|topline|interim|poc|proof\s*of\s*concept|phase\s*[123i]+|pdufa|fda|ema|"
    r"bla\b|nda\b|snda\b|approval|data\b|earnings|10-[qk]|财报|读出|数据|获批|审评|顶线|中期|入组)"
)


def is_routine_conference_catalyst(cat):
    """判定是否为常规投行大会/炉边谈话（无实质读出/监管/财报关键字），避免抢占顶部核心倒计时。"""
    if not isinstance(cat, dict):
        return False
    tit = str(cat.get("title") or "").strip()
    if not tit:
        return False
    if _SUBSTANTIVE_EVENT_RE.search(tit):
        return False
    return bool(_ROUTINE_CONF_RE.search(tit))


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


def _norm_title_token(text):
    return re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", str(text or "").lower())


def _is_locked_catalyst(cat):
    return bool(cat.get("by") == "本人" or "★" in str(cat.get("title") or ""))


def _is_key_tier(cat):
    """与前端 live_v.html 的 keyCats(t) 严格一致：(c.tier || '关键') === '关键'。"""
    return (str(cat.get("tier") or "").strip() or "关键") == "关键"


def _days_between_iso(d_from, d_to):
    """安全计算两个 YYYY-MM-DD 日期的天数差 (d_to - d_from)，无效返回 None。"""
    s1 = str(d_from or "")[:10]
    s2 = str(d_to or "")[:10]
    if not (re.match(r"^\d{4}-\d{2}-\d{2}$", s1) and re.match(r"^\d{4}-\d{2}-\d{2}$", s2)):
        return None
    try:
        dt1 = datetime.date.fromisoformat(s1)
        dt2 = datetime.date.fromisoformat(s2)
        return (dt2 - dt1).days
    except ValueError:
        return None


def diagnose_ticker_state(
    tk,
    t_doc,
    pending_props,
    today_str,
    state_rec=None,
    interval_hours=12,
    now_utc=None,
):
    """0-Token 确定性单标的体检（对全部标的平等生效，绝不硬编码特定股票代码）。"""
    tk_up = str(tk or "").upper().strip()
    t_doc = t_doc if isinstance(t_doc, dict) else {}
    state_rec = state_rec if isinstance(state_rec, dict) else {}
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)

    cats = t_doc.get("catalysts") or []
    self_pending = [
        c for c in cats
        if isinstance(c, dict)
        and c.get("owner") != "competitor"
        and c.get("status") not in ("已发生", "取消")
    ]
    future_self = [
        c for c in self_pending
        if str(c.get("date") or "")[:10] >= today_str
    ]
    future_key_self = [
        c for c in future_self
        if _is_key_tier(c) and not is_routine_conference_catalyst(c)
    ]
    overdue_self = [
        c for c in self_pending
        if str(c.get("date") or "")[:10] and str(c.get("date") or "")[:10] < today_str
    ]
    misclosed_future_count = 0
    for c in cats:
        if not isinstance(c, dict):
            continue
        if c.get("owner") == "competitor" or _is_locked_catalyst(c):
            continue
        if c.get("status") == "已发生":
            delta = _days_between_iso(today_str, c.get("date") or "")
            if delta is not None and delta > 60:
                misclosed_future_count += 1

    missing_next_catalyst = (len(future_key_self) == 0)

    pending_prop_ids = [
        pid for pid, p in (pending_props or {}).items()
        if isinstance(p, dict)
        and str(p.get("sym") or "").upper().strip() == tk_up
        and p.get("status") == "pending"
    ]

    last_ok_dt = _parse_iso_utc(state_rec.get("lastSuccessAt"))
    never_succeeded = (last_ok_dt is None)
    retry_needed = (state_rec.get("lastStatus") == "retry_needed")
    ver_mismatch = (str(state_rec.get("agentVersion") or "") != AGENT_VERSION)
    in_cooldown = (
        (last_ok_dt is not None)
        and (not retry_needed)
        and (not ver_mismatch)
        and ((now_utc - last_ok_dt).total_seconds() < float(interval_hours) * 3600.0)
    )

    # 冷却期内若顶部关键事件空白或存在明显误收口的远期节点，必须强制唤醒自愈
    if in_cooldown:
        needs_reconcile = bool(missing_next_catalyst or misclosed_future_count > 0)
    else:
        needs_reconcile = True

    if missing_next_catalyst or misclosed_future_count > 0:
        priority = 0
    elif overdue_self:
        priority = 1
    elif never_succeeded or retry_needed or ver_mismatch:
        priority = 2
    else:
        priority = 3

    return {
        "ticker": tk_up,
        "missing_next_catalyst": missing_next_catalyst,
        "overdue_count": len(overdue_self),
        "future_count": len(future_self),
        "future_key_count": len(future_key_self),
        "misclosed_future_count": misclosed_future_count,
        "pending_prop_ids": pending_prop_ids,
        "never_succeeded": never_succeeded,
        "retry_needed": retry_needed,
        "needs_reconcile": needs_reconcile,
        "priority": priority,
        "last_evidence_hash": str(state_rec.get("lastEvidenceHash") or ""),
    }


def _compute_evidence_hash(evidence_sigs, t_doc):
    cats = (t_doc or {}).get("catalysts") or []
    cat_sig = [
        (
            str(c.get("title") or "")[:48],
            str(c.get("date") or "")[:10],
            str(c.get("label") or "")[:24],
            str(c.get("status") or ""),
        )
        for c in cats[:20]
        if isinstance(c, dict)
    ]
    blob = json.dumps({"ev": sorted(evidence_sigs), "cats": cat_sig}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def gather_official_evidence_bundle(
    tk,
    t_doc,
    stock,
    vault_knowledge=None,
    today_str=None,
    max_chars=14000,
):
    """汇总 4 路官方一手客观证据（严格按最新日期倒序，单路失败绝不影响其余 3 路）。"""
    tk_up = str(tk or "").upper().strip()
    t_doc = t_doc if isinstance(t_doc, dict) else {}
    stock = stock if isinstance(stock, dict) else {}
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    if not today_str:
        today_str = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")

    sections = []
    evidence_sigs = []
    primary_url = ""
    source_count = 0

    # 1. StockAnalysis 近 90 天官方会议实录（严格按 eventDate 倒序取最新 2 篇，防旧季报倒推新口径）
    try:
        min_dt = (now_utc - datetime.timedelta(days=90)).strftime("%Y-%m-%d")
        sa_items = stockanalysis_transcripts.fetch_transcript_list(tk_up, timeout=10)
        recent_sa = [
            it for it in (sa_items or [])
            if str(it.get("eventDate") or "")[:10] >= min_dt and it.get("detailSlug")
        ]
        recent_sa.sort(key=lambda x: str(x.get("eventDate") or ""), reverse=True)
        picked_sa = recent_sa[:2]

        for idx_sa, it in enumerate(picked_sa):
            slug = str(it.get("detailSlug") or "").strip()
            dt_s = str(it.get("eventDate") or "")[:10]
            tit = str(it.get("eventTitle") or slug).strip()
            url = f"https://stockanalysis.com/stocks/{tk_up.lower()}/transcripts/{slug}/"
            try:
                tq = stockanalysis_transcripts.fetch_transcript_detail(tk_up, slug, timeout=12)
                full_txt = stockanalysis_transcripts.build_verbatim_transcript_text(tq)
                if len(full_txt) < 300:
                    continue
                sa_limit = 5500 if idx_sa == 0 else 3000
                excerpt = desk_bridge._select_timeline_relevant_excerpt(full_txt, max_chars=sa_limit)
                sections.append(f"【官方实录 | {dt_s} | {tit}】({url})\n{excerpt}")
                evidence_sigs.append(f"SA:{slug}:{dt_s}")
                if not primary_url:
                    primary_url = url
                source_count += 1
            except Exception as de:
                print(f"[WARN] DeskStateAgent SA detail skipped for {tk_up}/{slug}: {de}")
    except Exception as se:
        print(f"[WARN] DeskStateAgent SA list skipped for {tk_up}: {se}")

    # 2. ClinicalTrials.gov v2 活跃/近期临床试验注册表
    co_name = str(stock.get("company") or t_doc.get("name") or "").strip()
    if co_name:
        try:
            cutoff_dt = (now_utc - datetime.timedelta(days=180)).strftime("%Y-%m-%d")
            studies = ctgov_watcher.fetch_studies_for_sponsor(co_name, page_size=20, timeout=10)
            ct_lines = []
            for st in studies:
                if not ctgov_watcher._is_relevant_interventional_study(st, cutoff_dt):
                    continue
                snap = ctgov_watcher.extract_trial_snapshot(st, ticker=tk_up)
                nct = snap.get("nctId") or ""
                if not nct:
                    continue
                ph = "/".join(snap.get("phases") or []) or "N/A"
                status = snap.get("status") or ""
                pcd = snap.get("pcd") or "未填"
                cd = snap.get("cd") or ""
                enr = snap.get("enrollment") or 0
                tit = str(snap.get("title") or "")[:110]
                ct_lines.append(f"- {nct} | {ph} | {status} | PCD={pcd} CD={cd} | N={enr} | {tit}")
                evidence_sigs.append(f"CT:{nct}:{status}:{pcd}:{enr}")
                if len(ct_lines) >= 8:
                    break
            if ct_lines:
                sections.append("【ClinicalTrials.gov 官方活跃试验】\n" + "\n".join(ct_lines))
                if not primary_url:
                    primary_url = f"https://clinicaltrials.gov/search?spons={ctgov_watcher._clean_sponsor_query(co_name)}"
                source_count += 1
        except Exception as ce:
            print(f"[WARN] DeskStateAgent CT.gov skipped for {tk_up}: {ce}")

    # 3. Google Sheet Vault 官方资料摘要（零额外 API 调用）
    v_notes = (vault_knowledge or {}).get(tk_up) or []
    official_v = [
        str(n).strip() for n in v_notes
        if any(k in str(n) for k in ("内部", "Deck", "Transcript", "官方"))
    ][:6]
    if official_v:
        sections.append("【云盘官方文献 Vault 摘要】\n" + "\n".join(f"- {x[:450]}" for x in official_v))
        for x in official_v:
            evidence_sigs.append("V:" + hashlib.sha1(x[:120].encode("utf-8")).hexdigest()[:8])
        source_count += 1

    # 4. 研究台已归档的近期官方公告摘要（零额外 API 调用）
    evs = [e for e in (t_doc.get("events") or []) if isinstance(e, dict)]
    evs_sorted = sorted(evs, key=lambda x: str(x.get("date") or ""), reverse=True)[:8]
    ev_lines = []
    for ev in evs_sorted:
        dt_s = str(ev.get("date") or "")[:10]
        tit = str(ev.get("title") or "").strip()
        det = str(ev.get("detail") or ev.get("summary") or "")[:240]
        if tit:
            ev_lines.append(f"- {dt_s} | {tit}: {det}")
            evidence_sigs.append(f"EV:{dt_s}:{tit[:40]}")
            if not primary_url and ev.get("url"):
                primary_url = str(ev["url"])
    if ev_lines:
        sections.append("【研究台近期已归档公告】\n" + "\n".join(ev_lines))
        source_count += 1

    evidence_text = "\n\n".join(sections)[:max_chars]
    ev_hash = _compute_evidence_hash(evidence_sigs, t_doc)
    return {
        "evidence_text": evidence_text,
        "primary_url": primary_url,
        "evidence_hash": ev_hash,
        "source_count": source_count,
    }


def _digest_pending_proposals_for_ticker(tk_up, pending_props):
    changed_any = False
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for pid, pdoc in list((pending_props or {}).items()):
        if not isinstance(pdoc, dict):
            continue
        if str(pdoc.get("sym") or "").upper().strip() != tk_up:
            continue
        if pdoc.get("status") != "pending":
            continue
        items = pdoc.get("items") or []
        if not items:
            continue
        src = str(pdoc.get("source") or "")
        is_off = any(k in src for k in ("内部", "Webcast", "StockAnalysis", "官方", "SEC", "IR"))
        doc_url = str(pdoc.get("webcastUrl") or "")
        applied, remaining, notes = desk_bridge.apply_tier_a_objective_items(
            tk_up, items, is_official_source=is_off, source_label=src, doc_url=doc_url
        )
        if not applied:
            continue
        changed_any = True
        patch_p = {}
        if remaining:
            patch_p["items"] = remaining[:25]
            old_sum = str(pdoc.get("summary") or "")
            prefix = f"✅ 已自动落库 {len(applied)} 项客观事实；以下 {len(remaining)} 项待审核：\n"
            if prefix not in old_sum:
                patch_p["summary"] = (prefix + old_sum)[:1500]
        else:
            patch_p["status"] = "applied"
            patch_p["doneAt"] = now_iso
            patch_p["items"] = applied[:25]
        try:
            desk_bridge.patch_doc("proposals", pid, patch_p, timeout=8, update_mask=list(patch_p.keys()))
            pdoc.update(patch_p)
        except Exception as pe:
            print(f"[WARN] DeskStateAgent pending proposal digest failed for {pid}: {pe}")
    return changed_any


def _is_duplicate_catalyst(new_cat, existing_cats):
    new_tok = _norm_title_token(new_cat.get("title") or "")
    new_short_tok = _norm_title_token(new_cat.get("short") or "")
    new_dt = str(new_cat.get("date") or "")[:10]
    new_words = {
        w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}|[\u4e00-\u9fa5]{2,}", str(new_cat.get("title") or ""))
        if w.lower() not in ("data", "readout", "phase", "study", "trial", "results", "update", "完整", "临床", "数据", "读出", "发布")
    }
    for ex in existing_cats:
        if not isinstance(ex, dict) or ex.get("owner") == "competitor":
            continue
        ex_tok = _norm_title_token(ex.get("title") or "")
        ex_short_tok = _norm_title_token(ex.get("short") or "")
        if new_tok and ex_tok and (new_tok == ex_tok or (len(new_tok) >= 8 and (new_tok in ex_tok or ex_tok in new_tok))):
            return True
        if new_short_tok and ex_short_tok and new_short_tok == ex_short_tok:
            return True
        ex_dt = str(ex.get("date") or "")[:10]
        if new_words and new_dt and ex_dt and new_dt[:7] == ex_dt[:7]:
            ex_words = {
                w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}|[\u4e00-\u9fa5]{2,}", str(ex.get("title") or ""))
                if w.lower() not in ("data", "readout", "phase", "study", "trial", "results", "update", "完整", "临床", "数据", "读出", "发布")
            }
            if len(new_words & ex_words) >= 2:
                return True
    return False


def _heal_misclosed_future_catalysts(tk_up, today_str, timeout=8):
    """0-Token 确定性自愈：恢复未锁定、自持、date > today + 60 天却被误标为『已发生』的远期催化剂。"""
    for attempt in range(2):
        t_doc, upd_time = desk_bridge.get_doc_with_meta("tickers", tk_up, timeout=timeout)
        if not isinstance(t_doc, dict):
            return []
        cats = [dict(c) for c in (t_doc.get("catalysts") or [])]
        healed = []
        for c in cats:
            if c.get("owner") == "competitor" or _is_locked_catalyst(c):
                continue
            if c.get("status") == "已发生":
                delta = _days_between_iso(today_str, c.get("date") or "")
                if delta is not None and delta > 60:
                    c["status"] = "待发生"
                    c.pop("outcome", None)
                    c.pop("grade", None)
                    healed.append(str(c.get("short") or c.get("title") or "")[:36])
        if not healed:
            return []
        alerts = [dict(a) for a in (t_doc.get("alerts") or [])]
        alerts.insert(0, {
            "date": today_str,
            "kind": "自动更新",
            "level": "中",
            "read": "no",
            "title": f"[智能状态管家已自动修复] {tk_up} · 恢复误收口的未来催化剂",
            "detail": f"检测到远期节点被误标为「已发生」，已自动恢复为「待发生」并清理误填结论：{'；'.join(healed)}。",
            "url": "",
        })
        try:
            desk_bridge.patch_doc(
                "tickers",
                tk_up,
                {"catalysts": cats, "alerts": alerts[:80]},
                timeout=timeout,
                update_mask=["catalysts", "alerts"],
                expected_update_time=upd_time or None,
            )
            return healed
        except urllib.error.HTTPError as he:
            if he.code in (409, 412) and attempt == 0:
                continue
            return []
        except Exception as e:
            print(f"[WARN] DeskStateAgent heal misclosed failed for {tk_up}: {e}")
            return []
    return []


def _demote_routine_conference_catalysts(tk_up, today_str, timeout=8):
    """自动将未发生、未锁定且误标为『关键』的常规投行大会降为『观察』，避免抢占顶部核心临床倒计时。"""
    for attempt in range(2):
        t_doc, upd_time = desk_bridge.get_doc_with_meta("tickers", tk_up, timeout=timeout)
        if not isinstance(t_doc, dict):
            return []
        cats = [dict(c) for c in (t_doc.get("catalysts") or [])]
        demoted = []
        for c in cats:
            if c.get("owner") == "competitor" or c.get("status") in ("已发生", "取消"):
                continue
            if _is_locked_catalyst(c):
                continue
            if c.get("tier") == "关键" and is_routine_conference_catalyst(c):
                c["tier"] = "观察"
                demoted.append(str(c.get("short") or c.get("title") or "")[:36])
        if not demoted:
            return []
        alerts = [dict(a) for a in (t_doc.get("alerts") or [])]
        alerts.insert(0, {
            "date": today_str,
            "kind": "自动更新",
            "level": "低",
            "read": "no",
            "title": f"[智能状态管家已校准] {tk_up} · 常规投行大会降为观察级",
            "detail": f"已将 {'；'.join(demoted)} 从「关键」调整为「观察」，避免抢占核心临床/监管倒计时。",
            "url": "",
        })
        try:
            desk_bridge.patch_doc(
                "tickers",
                tk_up,
                {"catalysts": cats, "alerts": alerts[:80]},
                timeout=timeout,
                update_mask=["catalysts", "alerts"],
                expected_update_time=upd_time or None,
            )
            return demoted
        except urllib.error.HTTPError as he:
            if he.code in (409, 412) and attempt == 0:
                continue
            return []
        except Exception as e:
            print(f"[WARN] DeskStateAgent demote conference failed for {tk_up}: {e}")
            return []
    return []


def _apply_new_catalysts_safe(tk_up, add_items, today_str, primary_url, timeout=8):
    """安全补建未来关键自持催化剂（强去重、乐观锁、updateMask、alerts 留痕；常规投行大会强制降为观察级）。"""
    if not add_items:
        return []
    for attempt in range(2):
        t_doc, upd_time = desk_bridge.get_doc_with_meta("tickers", tk_up, timeout=timeout)
        if not isinstance(t_doc, dict):
            return []
        cats = [dict(c) for c in (t_doc.get("catalysts") or [])]
        added_notes = []
        for raw in add_items[:3]:
            if not isinstance(raw, dict) or raw.get("confidence") != "high":
                continue
            san = desk_bridge._sanitize_catalyst_fields(raw, default_date="")
            if not san or not san.get("title"):
                continue
            if san.get("owner") != "self":
                continue
            cat_dt = str(san.get("date") or "")[:10]
            if not cat_dt or cat_dt < today_str:
                continue
            if _is_duplicate_catalyst(san, cats):
                continue
            if is_routine_conference_catalyst(san):
                san["tier"] = "观察"
            san["status"] = "待发生"
            cats.append(san)
            added_notes.append(f"补全催化剂「{str(san.get('short') or san['title'])[:28]}」（{san.get('label') or cat_dt}）")
        if not added_notes:
            return []
        alerts = [dict(a) for a in (t_doc.get("alerts") or [])]
        al_title = f"[智能状态管家已补全] {tk_up} · 新增 {len(added_notes)} 个未来关键节点"
        alerts.insert(0, {
            "date": today_str,
            "kind": "自动更新",
            "level": "中",
            "read": "no",
            "title": al_title,
            "detail": "；".join(added_notes)[:280],
            "url": primary_url or "",
        })
        patch_payload = {"catalysts": cats, "alerts": alerts[:80]}
        try:
            desk_bridge.patch_doc(
                "tickers",
                tk_up,
                patch_payload,
                timeout=timeout,
                update_mask=["catalysts", "alerts"],
                expected_update_time=upd_time or None,
            )
            return added_notes
        except urllib.error.HTTPError as he:
            if he.code in (409, 412) and attempt == 0:
                continue
            print(f"[WARN] DeskStateAgent add_catalysts HTTP error for {tk_up}: {he}")
            return []
        except Exception as e:
            print(f"[WARN] DeskStateAgent add_catalysts failed for {tk_up}: {e}")
            return []
    return []


def reconcile_single_ticker(
    tk,
    t_doc,
    upd_time,
    stock,
    pending_props,
    state_rec,
    api_keys,
    call_gemini_fn,
    vault_knowledge=None,
    today_str=None,
    deadline=None,
    timeout=8,
):
    """单标的完整智能对账流程（消化旧提案 -> 聚合证据 -> 0-Token 短路 -> 单次 LLM 对账 -> 安全落库）。"""
    tk_up = str(tk or "").upper().strip()
    if not today_str:
        today_str = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")

    # 步骤 A0：0-Token 自愈误收口的远期催化剂 + 降级误标为「关键」的常规投行大会
    has_misclosed_future = any(
        isinstance(c, dict)
        and c.get("owner") != "competitor"
        and not _is_locked_catalyst(c)
        and c.get("status") == "已发生"
        and ((_days_between_iso(today_str, c.get("date") or "") or -1) > 60)
        for c in (t_doc.get("catalysts") or [])
    )
    healed_notes = _heal_misclosed_future_catalysts(tk_up, today_str, timeout=timeout) if has_misclosed_future else []

    has_key_conf = any(
        isinstance(c, dict)
        and c.get("owner") != "competitor"
        and c.get("status") not in ("已发生", "取消")
        and not _is_locked_catalyst(c)
        and c.get("tier") == "关键"
        and is_routine_conference_catalyst(c)
        for c in (t_doc.get("catalysts") or [])
    )
    demoted_notes = _demote_routine_conference_catalysts(tk_up, today_str, timeout=timeout) if has_key_conf else []
    # 步骤 A：先消化积压的 pending 提案客观项
    digested = _digest_pending_proposals_for_ticker(tk_up, pending_props)
    if digested or demoted_notes or healed_notes:
        fresh_doc, fresh_ut = desk_bridge.get_doc_with_meta("tickers", tk_up, timeout=timeout)
        if isinstance(fresh_doc, dict):
            t_doc, upd_time = fresh_doc, fresh_ut

    diag = diagnose_ticker_state(tk_up, t_doc, pending_props, today_str, state_rec=state_rec)
    a0_changes = [f"恢复误收口远期节点: {x}" for x in healed_notes] + [f"降级常规大会: {x}" for x in demoted_notes]

    # 步骤 B：聚齐 4 路一手官方证据
    bundle = gather_official_evidence_bundle(
        tk_up, t_doc, stock, vault_knowledge=vault_knowledge, today_str=today_str
    )
    ev_hash = bundle["evidence_hash"]

    # 0-Token 幂等短路：版本一致、健康且证据指纹未变直接跳过 LLM
    if (
        not diag["missing_next_catalyst"]
        and diag.get("misclosed_future_count", 0) == 0
        and str((state_rec or {}).get("agentVersion") or "") == AGENT_VERSION
        and (state_rec or {}).get("lastSuccessAt")
        and diag["last_evidence_hash"] == ev_hash
    ):
        return {"status": "unchanged", "evidence_hash": ev_hash, "changes": a0_changes}

    if not bundle["evidence_text"].strip():
        return {"status": "no_evidence", "evidence_hash": ev_hash, "changes": a0_changes}

    if not api_keys or not call_gemini_fn:
        return {"status": "retry_needed", "error": "missing_gemini_key", "evidence_hash": ev_hash, "changes": a0_changes}

    # 步骤 C：单次强结构化 LLM 全量对账（仅将未发生且未锁定的自持催化剂作为可改列表）
    all_cats = t_doc.get("catalysts") or []
    unclosed_read_benchmarks = [
        str(r.get("cat") or "").strip()
        for r in (((t_doc.get("expect") or {}).get("reads")) or [])
        if isinstance(r, dict) and str(r.get("cat") or "").strip() and not str(r.get("result") or "").strip()
    ]
    unclosed_read_set = set(unclosed_read_benchmarks)

    editable_cats = []
    closed_titles = []
    closed_cats_detail = []
    has_closed_matching_unclosed_read = False
    for idx, c in enumerate(all_cats):
        if not isinstance(c, dict):
            continue
        if c.get("status") in ("已发生", "取消"):
            c_title = str(c.get("title") or "").strip()
            closed_titles.append(str(c.get("short") or c_title)[:40])
            if c.get("status") == "已发生" and c.get("owner") != "competitor" and not _is_locked_catalyst(c):
                if c_title in unclosed_read_set:
                    has_closed_matching_unclosed_read = True
                closed_cats_detail.append({
                    "index": idx,
                    "title": c_title,
                    "short": c.get("short", ""),
                    "tier": c.get("tier", "关键"),
                    "date": c.get("date", ""),
                    "outcome": str(c.get("outcome") or "")[:120],
                })
            continue
        if c.get("owner") == "competitor" or _is_locked_catalyst(c):
            continue
        editable_cats.append({
            "index": idx,
            "title": c.get("title", ""),
            "short": c.get("short", ""),
            "tier": c.get("tier", "关键"),
            "date": c.get("date", ""),
            "label": c.get("label", ""),
            "timeNote": str(c.get("timeNote") or "")[:180],
        })

    diag_hints = []
    if diag["missing_next_catalyst"]:
        diag_hints.append("⚠️ 当前研究台【下一个关键催化剂为空白】（无 `tier=\"关键\"` 且日期 >= 今日的未发生核心自持节点），请务必排查是否已有核心未来节点被误收口（优先走 `reopen_catalysts` 恢复）或误标为 `tier=\"观察\"`（走 `update_catalysts` 附带 `tier:\"关键\"`），否则再从官方证据补全 1~3 个核心自持里程碑！")
    if has_closed_matching_unclosed_read:
        diag_hints.append("⚠️ 检测到某些已标为「已发生」的催化剂在 `expect.reads` 中仍挂着未收口量化标尺，请重点核查其是否被误收口（例如把中期读出误关成完整 PoC）！")
    if diag["overdue_count"] > 0:
        diag_hints.append(f"⚠️ 当前存在 {diag['overdue_count']} 条日期已过期但状态仍未收口的催化剂，请对照证据判断是否已发生并填入实测结论收口（若仅时间推迟请 update 新时间）。")
    if not diag_hints:
        diag_hints.append("请逐一核对下面每一条未发生核心催化剂的时间窗口是否有官方最新更新（不能只处理过期项就漏改未来节点的新时间！），以及是否有遗漏的重要官方预期视图。")

    show_closed_detail = bool(diag["missing_next_catalyst"] or has_closed_matching_unclosed_read)
    closed_block = (
        f"【已收口自持节点详情（仅在官方证据明确证实其『尚未发生/被误关』时通过 reopen_catalysts 恢复原条目，严禁改名新建）】：\n"
        f"{json.dumps(closed_cats_detail[:15], ensure_ascii=False)}"
        if show_closed_detail
        else f"【已收口历史节点（仅作防重参考，严禁再改）】：\n{json.dumps(closed_titles[:15], ensure_ascii=False)}"
    )
    bench_block = (
        f"\n【研究台仍挂着未收口量化标尺/卖方对比的核心读出 (expect.reads)】：\n"
        f"{json.dumps(unclosed_read_benchmarks[:10], ensure_ascii=False)}\n"
        if unclosed_read_benchmarks
        else ""
    )

    prompt = f"""你是《生科标的研究台》的统一智能自动状态管家。今天日期：{today_str}。标的：{tk_up}（{(stock or {}).get('company') or (t_doc or {}).get('name') or tk_up}）。

【体检诊断】：
{chr(10).join(diag_hints)}
{bench_block}
【待核对/可更新的未发生自持催化剂（含 index）】：
{json.dumps(editable_cats[:18], ensure_ascii=False)}

{closed_block}

【四路官方一手客观证据（已按最新日期倒序）】：
{bundle['evidence_text']}

⚠️ 严格铁律：
1. **必须逐一核对每一条未发生核心临床/监管催化剂**！绝不能只关闭一条过期项就漏改其他未来催化剂的新时间窗口（例如管理层在 12/15 电话会宣布 26 周 PoC 改为 `2027 Q2`，必须同步更新！）。
2. **严禁张冠李戴**：更新任何催化剂的时间或状态前，必须核对**药物名称 + 适应症 + 试验阶段/周数**完全一致（例：脱发 HEADLINE 26 周 PoC 的 `2027 Q2` 绝不能套用到子宫内膜异位症 PoC 上；26 周完整 PoC 绝不能因 13 周中期读出而关闭）。若发现现有条目存在明显逻辑倒挂（如同一适应症 PoC 早于 II 期启动），请一并按官方最新口径修正。
3. **严格收口证据标准**：`close_catalysts` 仅当官方证据以过去时明确宣布已正式完成/读出/获批落地，且能引用具体实测数据或公告日期时输出；**绝对禁止仅因原预计时间到达年底（如 `2026 年底`）或旧会议曾预期 2026 完成就猜测其已发生**！
4. **以最新日期的官方材料为准**：严禁拿较早日期的会议（如 11 月旧季报）旧口径去把已有远期时间（如 `2027 年初`）倒改回已过期的旧年份（如 `2026 年底`）！
5. **常规投行大会（J.P. Morgan / Jefferies / Evercore / Citi / UBS 等）不得设为 `tier="关键"`**，也不要将其新增为关键催化剂。
6. 当【下一个关键催化剂为空白】且某条未来核心临床/监管节点被误标为 `tier="观察"` 时，可在 `update_catalysts` 中附带 `"tier": "关键"` 恢复其关键级别（常规投行大会除外）。
7. 只输出 `confidence: "high"` 且一手官方证据明确写明的事实，绝不脑补、不猜测。
8. `reopen_catalysts`：仅当上方提供了已收口自持节点详情，且一手官方证据明确证明某条曾被标为 `已发生` 的催化剂其实尚未发生（如 13 周中期读出被误当成 26 周完整 PoC 关闭，而最新实录明确写明 26 周完整结果预计在 `2027 Q2`）时，才输出 `reopen_catalysts` 恢复原条目（严禁改名新建，以保持与 `expect.reads` 标尺绑定）。
9. `update_catalysts`：季度按季末换算（Q1=`03-31`, Q2=`06-30`, Q3=`09-30`, Q4=`12-31`；仅精确到日才 `confirmed:"yes"`，季度/半年为 `"no"`），`timeNote` 填 `[YYYY-MM-DD 来源] 最新口径及英文原话简引`；
10. `add_catalysts`：仅补缺失的未来关键自持里程碑（`date >= {today_str}`，最多 3 条，不得与现有条目重复）。

只返回一个合法 JSON 对象：
{{
  "reopen_catalysts": [{{"index": 3, "confidence": "high", "date": "2027-06-30", "label": "2027 Q2", "confirmed": "no", "tier": "关键", "timeNote": "..."}}],
  "close_catalysts": [{{"index": 0, "confidence": "high", "grade": "好|中|坏", "outcome": "..."}}],
  "update_catalysts": [{{"index": 1, "confidence": "high", "date": "2027-06-30", "label": "2027 Q2", "confirmed": "no", "tier": "关键", "timeNote": "...", "quote": "..."}}],
  "add_catalysts": [{{"confidence": "high", "title": "...", "short": "...", "type": "临床数据|监管|财报|临床启动|合作", "tier": "关键", "date": "2027-06-30", "label": "2027 Q2", "confirmed": "no", "timeNote": "..."}}],
  "add_views": [{{"cat": "...", "side": "公司", "src": "...", "date": "{today_str}", "eff": "...", "frame": "...", "tone": "乐观|中性|谨慎", "chg": "上调|不变|下调|首次", "diffStatus": "补充细化|口径变化|首次披露", "diffNote": "..."}}]
}}"""

    try:
        raw, model_used = call_gemini_fn(
            api_keys,
            prompt,
            expect_json=True,
            deep_thinking=False,
            models=gemini_client.ANALYST_MODELS,
            deadline=deadline,
        )
    except Exception as ge:
        print(f"[WARN] DeskStateAgent LLM error for {tk_up}: {ge}")
        return {"status": "retry_needed", "error": f"llm_exception: {str(ge)[:120]}", "evidence_hash": ev_hash, "changes": a0_changes}

    if not raw:
        return {"status": "retry_needed", "error": "llm_unavailable_or_timeout", "evidence_hash": ev_hash, "changes": a0_changes}

    try:
        parsed = desk_bridge._parse_json_safe(raw)
        if not isinstance(parsed, dict):
            raise ValueError("parsed result is not dict")
    except Exception:
        print(f"[WARN] DeskStateAgent invalid JSON for {tk_up} ({model_used}): {str(raw)[:160]}")
        return {"status": "retry_needed", "error": "invalid_json", "evidence_hash": ev_hash, "changes": a0_changes}

    # 步骤 D：安全合并落库（含硬性护栏）
    tier_a_items = []
    for ro in (parsed.get("reopen_catalysts") or []):
        if not (isinstance(ro, dict) and ro.get("confidence") == "high" and isinstance(ro.get("index"), int) and not isinstance(ro.get("index"), bool)):
            continue
        idx = ro["index"]
        if not (0 <= idx < len(all_cats) and isinstance(all_cats[idx], dict)):
            continue
        cat_obj = all_cats[idx]
        if cat_obj.get("owner") == "competitor" or _is_locked_catalyst(cat_obj) or cat_obj.get("status") != "已发生":
            continue
        new_dt_norm, lbl_hint = desk_bridge._normalize_catalyst_date_str(ro.get("date") or "")
        if not new_dt_norm or new_dt_norm < today_str:
            continue
        ro_fields = {
            "status": "待发生",
            "date": new_dt_norm,
            "label": ro.get("label") or lbl_hint or new_dt_norm,
            "confirmed": ro.get("confirmed") or "no",
            "timeNote": ro.get("timeNote") or "",
        }
        if ro.get("tier") == "关键" and not is_routine_conference_catalyst(cat_obj):
            ro_fields["tier"] = "关键"
        tier_a_items.append({
            "action": "update",
            "target": "catalysts",
            "index": idx,
            "fields": ro_fields,
        })

    for cl in (parsed.get("close_catalysts") or []):
        if not (isinstance(cl, dict) and cl.get("confidence") == "high" and isinstance(cl.get("index"), int) and not isinstance(cl.get("index"), bool)):
            continue
        idx = cl["index"]
        if not (0 <= idx < len(all_cats) and isinstance(all_cats[idx], dict)):
            continue
        cat_obj = all_cats[idx]
        if cat_obj.get("owner") == "competitor" or _is_locked_catalyst(cat_obj):
            continue
        outcome_txt = str(cl.get("outcome") or "").strip()
        if len(outcome_txt) < 8:
            print(f"[INFO] DeskStateAgent blocked close without evidence for {tk_up}[{idx}]")
            continue
        delta = _days_between_iso(today_str, cat_obj.get("date") or "")
        max_early = 14 if cat_obj.get("confirmed") == "yes" else 60
        if delta is not None and delta > max_early:
            print(f"[INFO] DeskStateAgent blocked premature close of future catalyst {tk_up}[{idx}] (date={cat_obj.get('date')}, delta={delta}d)")
            continue
        tier_a_items.append({
            "action": "update",
            "target": "catalysts",
            "index": idx,
            "fields": {
                "status": "已发生",
                "grade": cl.get("grade") or "",
                "outcome": outcome_txt[:900],
                "atUtc": "",
            },
        })

    for up in (parsed.get("update_catalysts") or []):
        if isinstance(up, dict) and up.get("confidence") == "high" and isinstance(up.get("index"), int) and not isinstance(up.get("index"), bool):
            idx = up["index"]
            up_fields = {
                "date": up.get("date") or "",
                "label": up.get("label") or "",
                "confirmed": up.get("confirmed") or "no",
                "timeNote": up.get("timeNote") or "",
            }
            if 0 <= idx < len(all_cats) and isinstance(all_cats[idx], dict):
                cat_obj = all_cats[idx]
                old_dt = str(cat_obj.get("date") or "")[:10]
                new_dt_norm, _ = desk_bridge._normalize_catalyst_date_str(up.get("date") or "")
                # 防倒退护栏：禁止把未来节点倒改回已过期的旧日期
                if old_dt and new_dt_norm and old_dt >= today_str and new_dt_norm < today_str:
                    print(f"[INFO] DeskStateAgent blocked stale date regression for {tk_up}[{idx}]: {old_dt} -> {new_dt_norm}")
                    continue
                if up.get("tier") == "关键" and not is_routine_conference_catalyst(cat_obj):
                    up_fields["tier"] = "关键"
            tier_a_items.append({
                "action": "update",
                "target": "catalysts",
                "index": idx,
                "fields": up_fields,
            })
    for vw in (parsed.get("add_views") or [])[:4]:
        if isinstance(vw, dict) and vw.get("cat") and any(vw.get(k) for k in ("eff", "args", "frame")):
            tier_a_items.append({
                "action": "add",
                "target": "expect.views",
                "fields": vw,
            })

    all_changes = list(a0_changes)
    if tier_a_items:
        _, _, notes = desk_bridge.apply_tier_a_objective_items(
            tk_up,
            tier_a_items,
            is_official_source=True,
            source_label=f"智能状态管家 ({model_used or 'Gemini'})",
            doc_url=bundle["primary_url"],
            timeout=timeout,
        )
        all_changes.extend(notes)

    add_notes = _apply_new_catalysts_safe(
        tk_up,
        parsed.get("add_catalysts") or [],
        today_str=today_str,
        primary_url=bundle["primary_url"],
        timeout=timeout,
    )
    all_changes.extend(add_notes)

    return {
        "status": "ok",
        "evidence_hash": ev_hash,
        "changes": all_changes,
    }


def run_desk_state_reconciliation(
    access_token,
    config,
    portfolio,
    vault_knowledge=None,
    deadline=None,
    max_tickers_per_pass=3,
    interval_hours=12,
):
    """研究台全标的智能状态对账主入口（按紧迫度平等调度，失败诚实保留重试）。"""
    if not desk_bridge.is_enabled():
        return {"skipped": "desk_disabled"}
    if deadline and deadline - time.time() < 75:
        return {"skipped": "near_deadline"}

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now_utc.isoformat()
    today_str = (now_utc + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")
    api_keys = vault_sync.parse_api_keys((config or {}).get("GEMINI_API_KEY", ""))

    try:
        all_tickers = desk_bridge.list_collection("tickers", timeout=10)
    except Exception as te:
        print(f"[WARN] DeskStateAgent failed listing tickers: {te}")
        return {"skipped": "tickers_read_failed"}

    if not all_tickers:
        return {"skipped": "no_tickers"}

    try:
        pending_props = desk_bridge.query_proposals_by_status(["pending"], timeout=10)
    except Exception:
        pending_props = {}

    try:
        agent_state = desk_bridge.get_doc("macro", "desk_state_agent", timeout=8) or {}
    except Exception:
        agent_state = {}
    ticker_states = dict(agent_state.get("tickers") or {}) if isinstance(agent_state.get("tickers"), dict) else {}

    pf_map = {str(s.get("ticker") or "").upper().strip(): s for s in (portfolio or []) if s.get("ticker")}
    diags = []
    for tk, t_doc in all_tickers.items():
        tk_up = str(tk).upper().strip()
        d = diagnose_ticker_state(
            tk_up,
            t_doc,
            pending_props,
            today_str,
            state_rec=ticker_states.get(tk_up),
            interval_hours=interval_hours,
            now_utc=now_utc,
        )
        if d["needs_reconcile"]:
            diags.append(d)

    if not diags:
        return {"evaluated": 0, "ok": 0, "retry": 0, "changes": []}

    diags.sort(key=lambda x: (x["priority"], x["ticker"]))

    evaluated = 0
    ok_cnt = 0
    retry_cnt = 0
    all_changes = []
    retry_details = []

    for d in diags:
        if evaluated >= max_tickers_per_pass:
            break
        if deadline and deadline - time.time() < 75:
            break
        tk_up = d["ticker"]
        t_doc, upd_time = desk_bridge.get_doc_with_meta("tickers", tk_up, timeout=8)
        if not isinstance(t_doc, dict):
            continue
        stock = pf_map.get(tk_up) or {"ticker": tk_up, "company": t_doc.get("name") or tk_up}
        rec = dict(ticker_states.get(tk_up) or {})

        res = reconcile_single_ticker(
            tk_up,
            t_doc,
            upd_time,
            stock,
            pending_props,
            rec,
            api_keys,
            gemini_client.call_gemini,
            vault_knowledge=vault_knowledge,
            today_str=today_str,
            deadline=deadline,
        )
        evaluated += 1
        st = res.get("status")
        if st in ("ok", "unchanged", "no_evidence"):
            rec["lastSuccessAt"] = now_iso
            rec["lastEvidenceHash"] = res.get("evidence_hash") or ""
            rec["lastStatus"] = st
            rec["agentVersion"] = AGENT_VERSION
            rec["consecutiveFailures"] = 0
            rec["lastError"] = ""
            if res.get("changes"):
                rec["lastChanges"] = list(res["changes"])[:5]
                all_changes.extend(f"{tk_up}: {c}" for c in res["changes"][:5])
            ok_cnt += 1
        else:
            # 失败绝不覆盖 lastSuccessAt，保留旧值以便下一轮自动续跑
            rec["lastAttemptAt"] = now_iso
            rec["lastStatus"] = "retry_needed"
            rec["lastError"] = str(res.get("error") or "unknown")[:120]
            rec["consecutiveFailures"] = int(rec.get("consecutiveFailures") or 0) + 1
            if res.get("changes"):
                all_changes.extend(f"{tk_up}: {c}" for c in res["changes"][:5])
            retry_details.append(f"{tk_up}({rec['lastError']})")
            retry_cnt += 1
        ticker_states[tk_up] = rec

    if evaluated > 0:
        try:
            desk_bridge.patch_doc(
                "macro",
                "desk_state_agent",
                {"tickers": ticker_states, "updatedAt": now_iso},
                timeout=8,
                update_mask=["tickers", "updatedAt"],
            )
        except Exception as se:
            print(f"[WARN] DeskStateAgent state save failed: {se}")

    print(
        f"[INFO] DeskStateAgent pass: evaluated={evaluated} ok={ok_cnt} retry={retry_cnt} "
        f"retries={retry_details} changes={all_changes[:12]}"
    )
    return {
        "evaluated": evaluated,
        "ok": ok_cnt,
        "retry": retry_cnt,
        "changes": all_changes,
    }


def _cli_main():
    parser = argparse.ArgumentParser(description="研究台智能自动状态管家证据聚合预览")
    parser.add_argument("--dry-run", action="store_true", help="仅预览单只标的一手证据聚合")
    parser.add_argument("--ticker", required=True, help="股票代码，如 ABSI")
    args = parser.parse_args()
    if not args.dry_run:
        print("请使用 --dry-run 运行本地证据预览。")
        return 1
    sym = args.ticker.upper().strip()
    import monitor
    tok = monitor.get_google_access_token()
    _, portfolio, _, _ = monitor.load_sheet_state(tok)
    stock = next((s for s in portfolio if s.get("ticker") == sym), {"ticker": sym, "company": sym})
    _, vk = vault_sync.load_vault_sheet_records(tok)
    bundle = gather_official_evidence_bundle(sym, {}, stock, vault_knowledge=vk)
    print(f"=== {sym} 官方一手证据聚合 | sources={bundle['source_count']} | hash={bundle['evidence_hash']} ===")
    print(f"primary_url={bundle['primary_url']}")
    print(bundle["evidence_text"][:2000])
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
