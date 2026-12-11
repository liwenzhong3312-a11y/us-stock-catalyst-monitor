#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
云端「导入资料」解析队列处理器。

网页端「导入资料」不再要求用户提供 API Key，而是把「提示词 + 资料文本」写入 Firestore
proposals/{id}（status="queued_import"）；本模块由哨兵后台线程轮询，使用云端 Key 池调用 Gemini，
把结果写回同一文档（status="pending" + items），页面顶部随即出现「待审核」。
"""
import datetime
import time
import urllib.error

import desk_bridge
import gemini_client

_ACTIONS = ("add", "update")
_STALE_PARSING_SECONDS = 25 * 60


def _normalize_items(raw_items, allowed_targets):
    out = []
    for it in (raw_items or []):
        if not isinstance(it, dict):
            continue
        target = str(it.get("target") or "").strip()
        fields = it.get("fields")
        if not target or not isinstance(fields, dict) or not fields:
            continue
        if allowed_targets and target not in allowed_targets:
            continue
        action = "update" if str(it.get("action") or "") == "update" else "add"
        idx = it.get("index")
        idx = idx if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0 else None
        if action == "update" and idx is None:
            action = "add"
        out.append({
            "target": target,
            "action": action,
            "index": idx,
            "fields": fields,
            "reason": str(it.get("reason") or "")[:300],
        })
    return out


def _parse_json_loose(raw):
    return gemini_client.parse_json_loose(raw)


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


def _recover_stale_parsing_jobs(all_props):
    """回收因 Actions 超时或进程异常退出卡在 status='parsing' 超过 25 分钟的僵尸导入任务。"""
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    for pid, doc in list(all_props.items()):
        if doc.get("status") != "parsing":
            continue
        started_dt = _parse_iso_utc(doc.get("parseStartedAt") or doc.get("createdAt"))
        if not started_dt or (now_utc - started_dt).total_seconds() < _STALE_PARSING_SECONDS:
            continue
        retries = int(doc.get("importRetries") or 0) + 1
        new_status = "queued_import" if retries < 3 else "import_error"
        upd = {
            "status": new_status,
            "importRetries": retries,
            "errorMsg": "上次解析超时中断，已自动重新排队" if new_status == "queued_import" else "多次解析超时失败，请在网页端点击重试",
        }
        try:
            desk_bridge.patch_doc(
                "proposals",
                pid,
                upd,
                timeout=8,
                update_mask=["status", "importRetries", "errorMsg"],
            )
            doc["status"] = new_status
            doc["importRetries"] = retries
            print(f"[INFO] Recovered stale parsing import job {pid} -> {new_status} (retry {retries})")
        except Exception as e:
            print(f"[WARN] Failed recovering stale parsing job {pid}: {e}")


def process_queued_imports(config, deadline=None, max_jobs=2):
    """处理 status=='queued_import' 的导入任务，返回已处理数量。"""
    if not desk_bridge.is_enabled():
        return 0
    api_key = (config.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return 0
    try:
        all_props = desk_bridge.query_proposals_by_status(["queued_import", "parsing"], timeout=10)
    except Exception as e:
        print(f"[WARN] import_worker list proposals failed: {e}")
        return 0

    _recover_stale_parsing_jobs(all_props)

    jobs = [
        (pid, doc) for pid, doc in all_props.items()
        if doc.get("status") == "queued_import" and doc.get("prompt")
    ]
    jobs.sort(key=lambda x: str(x[1].get("createdAt") or ""))
    done = 0
    for pid, doc in jobs[:max_jobs]:
        if deadline and deadline - time.time() < 120:
            break

        # 乐观锁抢占任务，防止并发 Worker 重复领取同一任务
        latest_doc, upd_time = desk_bridge.get_doc_with_meta("proposals", pid, timeout=8)
        if not latest_doc or latest_doc.get("status") != "queued_import" or not latest_doc.get("prompt"):
            continue
        doc = dict(latest_doc)
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        try:
            desk_bridge.patch_doc(
                "proposals",
                pid,
                {"status": "parsing", "parseStartedAt": now_iso},
                timeout=8,
                update_mask=["status", "parseStartedAt"],
                expected_update_time=upd_time or None,
            )
        except urllib.error.HTTPError as ce:
            if ce.code in (409, 412):
                print(f"[INFO] Cloud import job {pid} already claimed by another worker (HTTP {ce.code}).")
                continue
            raise

        allowed = set(doc.get("allowedTargets") or [])
        try:
            raw, used = gemini_client.call_gemini(
                api_key,
                str(doc["prompt"]),
                expect_json=True,
                deep_thinking=False,
                prefer_strongest=True,
                deadline=deadline,
            )
            if not raw:
                raise RuntimeError("全部 Key / 模型均未返回结果（可能过载，稍后会重试）")
            parsed = _parse_json_loose(raw)
            items = _normalize_items(parsed.get("proposals") or parsed.get("items"), allowed)
            summary = str(parsed.get("summary") or "")[:1500]
            result = {k: v for k, v in doc.items() if k != "prompt"}
            result.update({
                "summary": summary,
                "parsedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "parsedBy": f"cloud · {used}",
            })
            if items:
                result.update({"status": "pending", "items": items})
            else:
                result.update({"status": "dismissed", "items": [], "note": "没有解析出可以写入的条目。" + (f"摘要：{summary}" if summary else "")})
            desk_bridge.patch_doc("proposals", pid, result, timeout=15)
            print(f"[INFO] Cloud import parsed {pid}: {len(items)} items via {used}")
            done += 1
        except Exception as e:
            retries = int(doc.get("importRetries") or 0) + 1
            err_upd = {
                "importRetries": retries,
                "errorMsg": str(e)[:300],
                "status": "queued_import" if retries < 3 else "import_error",
            }
            desk_bridge.patch_doc(
                "proposals",
                pid,
                err_upd,
                timeout=10,
                update_mask=["importRetries", "errorMsg", "status"],
            )
            print(f"[WARN] Cloud import failed {pid} (retry {retries}): {e}")
    return done
