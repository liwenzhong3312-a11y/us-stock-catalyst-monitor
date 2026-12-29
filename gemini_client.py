#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一线程安全 Gemini API 密钥池、模型调度与美东时区工具模块。

设计目标：
1. 纯 Python 标准库零外部依赖，可被 monitor / vault_sync / webcast_pipeline / desk_bridge / import_worker 安全共用。
2. 线程安全：使用 _STATE_LOCK 保护密钥轮询指针与冷却表。
3. 永久分离 404 下线模型（_PERMANENT_DEAD_MODELS）与临时限流冷却（_MODEL_COOLDOWN_UNTIL），
   全模型临时冷却重置时绝不复活 404 模型。
4. 直连单次 urllib.request.urlopen（绝不走多层重试），按 deadline 动态裁剪超时，彻底消除超时放大。
5. 仅对支持思考的模型附加 thinkingConfig，遇到 HTTP 400 立即切换模型，遇到 401/403 跳过该 (key, model)。
"""

import base64
import datetime
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

FAST_MODELS = [
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-4-hydrogen",
]

DEEP_MODELS = [
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash",
    "gemini-4-hydrogen",
]

ANALYST_MODELS = [
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash",
    "gemini-4-hydrogen",
]

THINKING_CAPABLE_PREFIXES = (
    "gemini-4-hydrogen",
    "gemini-3-flash",
    "gemini-3.5-flash",
)

_STATE_LOCK = threading.Lock()
_KEY_IDX = 0
_PERMANENT_DEAD_MODELS = set()
_MODEL_COOLDOWN_UNTIL = {}
_KEY_MODEL_COOLDOWN_UNTIL = {}


def reset_pool_state():
    """测试或重置用：清空运行时密钥池冷却状态。"""
    global _KEY_IDX
    with _STATE_LOCK:
        _KEY_IDX = 0
        _PERMANENT_DEAD_MODELS.clear()
        _MODEL_COOLDOWN_UNTIL.clear()
        _KEY_MODEL_COOLDOWN_UNTIL.clear()


def parse_api_keys(raw_key_str):
    """解析单个或多个以逗号、分号或换行分隔的 Gemini API Key。"""
    if not raw_key_str:
        return []
    keys = [
        k.strip()
        for k in re.split(r"[,，;\n\r\s]+", str(raw_key_str))
        if k.strip() and not k.strip().startswith("请")
    ]
    return list(dict.fromkeys(keys))


def parse_json_loose(raw):
    """大小写不敏感剥离 code fence 并容错解析 JSON 对象或数组。"""
    txt = (raw or "").strip()
    if not txt:
        raise ValueError("Empty JSON input")
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```\s*$", "", txt, flags=re.IGNORECASE).strip()
    try:
        return json.loads(txt)
    except Exception:
        m_obj = re.search(r"\{[\s\S]*\}", txt)
        m_arr = re.search(r"\[[\s\S]*\]", txt)
        cand = None
        if m_obj and m_arr:
            cand = m_obj.group(0) if m_obj.start() <= m_arr.start() else m_arr.group(0)
        elif m_obj:
            cand = m_obj.group(0)
        elif m_arr:
            cand = m_arr.group(0)
        if cand:
            return json.loads(cand)
        raise


def eastern_now(now_utc=None):
    """返回精确美东当前时间（aware datetime，自动切换夏/冬令时）。"""
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=datetime.timezone.utc)
    else:
        now_utc = now_utc.astimezone(datetime.timezone.utc)

    if ZoneInfo is not None:
        try:
            return now_utc.astimezone(ZoneInfo("America/New_York"))
        except Exception:
            pass

    y = now_utc.year
    mar1 = datetime.datetime(y, 3, 1, tzinfo=datetime.timezone.utc)
    dst_start = datetime.datetime(
        y, 3, 1 + (6 - mar1.weekday()) % 7 + 7, 7, 0, tzinfo=datetime.timezone.utc
    )
    nov1 = datetime.datetime(y, 11, 1, tzinfo=datetime.timezone.utc)
    dst_end = datetime.datetime(
        y, 11, 1 + (6 - nov1.weekday()) % 7, 6, 0, tzinfo=datetime.timezone.utc
    )
    offset = -4 if dst_start <= now_utc < dst_end else -5
    et_tz = datetime.timezone(datetime.timedelta(hours=offset))
    return now_utc.astimezone(et_tz)


def _key_hash(key):
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]


def is_thinking_capable(model):
    m = str(model or "").lower()
    if "lite" in m:
        return False
    return any(m.startswith(p) for p in THINKING_CAPABLE_PREFIXES)


def is_model_available(model, now_ts=None):
    if now_ts is None:
        now_ts = time.time()
    with _STATE_LOCK:
        if model in _PERMANENT_DEAD_MODELS:
            return False
        return now_ts >= _MODEL_COOLDOWN_UNTIL.get(model, 0.0)


def mark_model_dead(model):
    with _STATE_LOCK:
        _PERMANENT_DEAD_MODELS.add(model)


def mark_model_cooldown(model, seconds=180.0):
    with _STATE_LOCK:
        until = time.time() + float(seconds)
        if until > _MODEL_COOLDOWN_UNTIL.get(model, 0.0):
            _MODEL_COOLDOWN_UNTIL[model] = until


def _select_active_models(model_list):
    now_ts = time.time()
    with _STATE_LOCK:
        live_models = [m for m in model_list if m not in _PERMANENT_DEAD_MODELS]
        if not live_models:
            return []
        active = [m for m in live_models if now_ts >= _MODEL_COOLDOWN_UNTIL.get(m, 0.0)]
        if not active:
            for m in live_models:
                _MODEL_COOLDOWN_UNTIL.pop(m, None)
            active = list(live_models)
        return active


def _next_key_start(n_keys):
    with _STATE_LOCK:
        return _KEY_IDX % n_keys


def _advance_key_idx(cur_idx, n_keys):
    global _KEY_IDX
    with _STATE_LOCK:
        _KEY_IDX = (cur_idx + 1) % n_keys


def _is_key_model_cooled(key, model):
    kh = _key_hash(key)
    now_ts = time.time()
    with _STATE_LOCK:
        return now_ts < _KEY_MODEL_COOLDOWN_UNTIL.get((kh, model), 0.0)


def _cool_key_model(key, model, seconds):
    kh = _key_hash(key)
    until = time.time() + float(seconds)
    with _STATE_LOCK:
        _KEY_MODEL_COOLDOWN_UNTIL[(kh, model)] = until


def _default_timeout(model, deep_thinking):
    if model == "gemini-4-hydrogen":
        return 32 if deep_thinking else 22
    if model == "gemini-3.5-flash":
        return 45 if deep_thinking else 22
    if model == "gemini-3-flash-preview":
        return 45 if deep_thinking else 20
    return 65 if deep_thinking else 45


def call_gemini(
    api_keys,
    prompt,
    *,
    inline_bytes=None,
    inline_mime=None,
    expect_json=False,
    use_search=False,
    deep_thinking=False,
    prefer_strongest=False,
    models=None,
    max_output_tokens=None,
    thinking_budget=None,
    deadline=None,
    return_meta=False,
):
    """线程安全统一 Gemini 调用器：支持多 Key 轮询、多模态、404 永久拉黑与 deadline 保护。"""
    keys = parse_api_keys(api_keys) if isinstance(api_keys, str) else list(api_keys or [])
    if not keys:
        return (None, None, None) if return_meta else (None, None)

    if models is not None:
        base_models = list(models)
    elif prefer_strongest:
        base_models = list(ANALYST_MODELS)
    elif deep_thinking:
        base_models = list(DEEP_MODELS)
    else:
        base_models = list(FAST_MODELS if expect_json else DEEP_MODELS)

    active_models = _select_active_models(base_models)
    if not active_models:
        return (None, None, None) if return_meta else (None, None)

    parts = []
    if inline_bytes and inline_mime:
        b64_data = base64.b64encode(inline_bytes).decode("ascii")
        parts.append({"inlineData": {"mimeType": inline_mime, "data": b64_data}})
    parts.append({"text": prompt})

    for model in active_models:
        rate_limit_hits = 0
        overload_hits = 0
        start_idx = _next_key_start(len(keys))
        for attempt in range(len(keys)):
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining < 8:
                    print(f"[INFO] Gemini call aborted near deadline ({remaining:.1f}s left).")
                    return (None, None, None) if return_meta else (None, None)
            key_pos = (start_idx + attempt) % len(keys)
            cur_key = keys[key_pos]
            if _is_key_model_cooled(cur_key, model):
                rate_limit_hits += 1
                continue

            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                f"?key={urllib.parse.quote(cur_key)}"
            )
            gen_cfg = {
                "temperature": 0.1 if expect_json else 0.15,
                "maxOutputTokens": int(max_output_tokens or (24576 if (deep_thinking and expect_json) else 16384)),
            }
            if expect_json:
                gen_cfg["responseMimeType"] = "application/json"
            if deep_thinking and is_thinking_capable(model):
                gen_cfg["thinkingConfig"] = {"thinkingBudget": int(thinking_budget or 8192)}

            payload = {
                "contents": [{"parts": parts}],
                "generationConfig": gen_cfg,
            }
            if use_search:
                payload["tools"] = [{"google_search": {}}]

            req_timeout = _default_timeout(model, deep_thinking)
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining < 8:
                    return (None, None, None) if return_meta else (None, None)
                req_timeout = min(req_timeout, max(8.0, remaining - 3.0))

            try:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=req_timeout) as r_obj:
                    raw_bytes = r_obj.read()
                resp = json.loads(raw_bytes.decode("utf-8", errors="replace")) if raw_bytes else {}
                _advance_key_idx(key_pos, len(keys))
                candidates = resp.get("candidates", [])
                if candidates and "content" in candidates[0]:
                    finish_reason = candidates[0].get("finishReason", "")
                    if finish_reason == "MAX_TOKENS":
                        print(f"[WARN] Gemini model {model} hit MAX_TOKENS truncation.")
                    c_parts = candidates[0]["content"].get("parts", [])
                    text = "\n".join(
                        p.get("text", "") for p in c_parts if p.get("text") and not p.get("thought")
                    ).strip()
                    if text:
                        u = resp.get("usageMetadata", {})
                        t_cnt = u.get("thoughtsTokenCount", 0)
                        label = f"{model} (Thinking:{t_cnt}tok)" if t_cnt else model
                        return (text, label, finish_reason) if return_meta else (text, label)
            except urllib.error.HTTPError as e:
                err_snippet = ""
                try:
                    err_snippet = e.read().decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                print(f"[WARN] Gemini key#{attempt+1} model {model} HTTP {e.code}: {e} {err_snippet}")
                if e.code == 404:
                    mark_model_dead(model)
                    print(f"[WARN] Gemini model {model} returned 404 (已下线)，永久跳过。")
                    break
                if e.code == 400:
                    print(f"[WARN] Gemini model {model} returned 400 (参数不兼容)，立即切换下一模型。")
                    break
                if e.code in (401, 403):
                    _cool_key_model(cur_key, model, 600)
                    rate_limit_hits += 1
                    continue
                if e.code in (429, 503):
                    rate_limit_hits += 1
                    retry_after = 0.0
                    try:
                        ra = e.headers.get("Retry-After") if e.headers else None
                        if ra:
                            retry_after = min(3.0, max(0.0, float(ra)))
                    except Exception:
                        pass
                    if e.code == 429:
                        _cool_key_model(cur_key, model, 45)
                    if e.code == 503:
                        overload_hits += 1
                        fast_limit = 1 if model in ("gemini-4-hydrogen", "gemini-3.5-flash", "gemini-3-flash-preview") else 2
                        if overload_hits >= fast_limit:
                            mark_model_cooldown(model, 180)
                            print(f"[INFO] Fast-cooling overloaded model {model} for 180s.")
                            break
                    time.sleep(retry_after if retry_after > 0 else 0.4)
                    continue
            except Exception as e:
                print(f"[WARN] Gemini key#{attempt+1} model {model} error: {e}")
                if isinstance(e, TimeoutError) or "timed out" in str(e).lower():
                    overload_hits += 1
                    fast_limit = 1 if model in ("gemini-4-hydrogen", "gemini-3.5-flash", "gemini-3-flash-preview") else 2
                    if overload_hits >= fast_limit:
                        mark_model_cooldown(model, 180)
                        print(f"[INFO] Fast-cooling timed-out model {model} for 180s.")
                        break
        if rate_limit_hits >= len(keys):
            mark_model_cooldown(model, 180)
            print(f"[INFO] Cooling down rate-limited model {model} for 180s.")
    return (None, None, None) if return_meta else (None, None)
