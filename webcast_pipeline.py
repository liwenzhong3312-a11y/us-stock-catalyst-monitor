#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Webcast 语音全自动抓取、无损切片、Gemini 原生听音转写与双栏全文精译引擎
------------------------------------------------------------------------
支持双入口：
1. 研究台网页「🎙️ Webcast 转译」提交的 Firestore `proposals` 队列（status="queued_webcast"）
2. Google Drive 投研库中用户直接拖入的音频/视频文件（.mp3/.m4a/.wav/.aac/.mp4/.webm）

合规与稳定性设计：
- 若目标页面存在真人 CAPTCHA（reCAPTCHA / hCaptcha / Cloudflare Turnstile），绝不绕过，
  立刻将任务状态标为 `webcast_error` 并推送清晰提示，引导使用浏览器保存音频拖入 Google Drive 兜底。
- 音频经 ffmpeg 转码为单声道 16kHz 48kbps .m4a，并按 15 分钟（900s）切片，
  彻底杜绝 30–45 分钟大会后半程分析师 Q&A 被截断。
- 更新 Firestore `proposals/{job_id}` 时严格保留原 `createdAt` 字段不变，100% 遵守 firestore.rules。
"""

import base64
import datetime
import glob
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import fitz  # PyMuPDF

import desk_bridge
import vault_sync

AUDIO_EXTS = (".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".mp4", ".webm", ".mkv")
CAPTCHA_PAT = re.compile(r"(recaptcha|hcaptcha|cf-turnstile|challenges\.cloudflare\.com|verify you are human)", re.I)
STREAM_EXT_PAT = re.compile(r"(\.m3u8|\.mp3|\.m4a|\.aac|\.mp4|\.mpd)(\?|$)", re.I)


class CaptchaBlockedError(RuntimeError):
    pass


def _update_job_status(job_doc, status, summary, extra=None):
    """安全更新 proposals 状态，严格保留 createdAt 满足 firestore.rules。"""
    try:
        doc_id = job_doc.get("id")
        if not doc_id:
            return
        payload = {k: v for k, v in job_doc.items() if k != "id"}
        payload["status"] = status
        payload["summary"] = str(summary)[:5000]
        if extra:
            payload.update(extra)
        desk_bridge.patch_doc("proposals", doc_id, payload, timeout=10)
        job_doc.update(payload)
    except Exception as e:
        print(f"[WARN] Failed updating webcast job status: {e}")


def _ensure_playwright_chromium():
    """按需检测 Playwright Chromium 是否可用，缺失时首次自动安装。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError("Playwright 未安装，请检查 workflow 依赖") from e

    with sync_playwright() as p:
        exe = p.chromium.executable_path
        if exe and os.path.exists(exe):
            return
    print("[INFO] Installing Playwright Chromium browser on demand...")
    subprocess.run(
        [sys_executable(), "-m", "playwright", "install", "chromium"],
        check=True,
        timeout=240,
    )


def sys_executable():
    import sys
    return sys.executable


def _ffmpeg_bin():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:
        pass
    # 兜底查找 Playwright 自带 ffmpeg
    pw_cache = os.path.expanduser("~/.cache/ms-playwright")
    for pat in ("ffmpeg-*/ffmpeg-linux", "ffmpeg-*/ffmpeg-win64.exe", "ffmpeg-*/ffmpeg-mac"):
        matches = glob.glob(os.path.join(pw_cache, pat))
        if matches and os.path.exists(matches[0]):
            return matches[0]
    raise RuntimeError("系统未安装 ffmpeg，无法处理音频流")


def _slice_audio_to_m4a_chunks(src_media_path, out_dir, segment_seconds=600):
    """用 ffmpeg 将任意音频/流转为 16kHz 单声道 48kbps .m4a 并按 10 分钟切片。"""
    ff = _ffmpeg_bin()
    pattern = os.path.join(out_dir, "chunk_%03d.m4a")
    cmd = [
        ff, "-y", "-i", src_media_path,
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "48k",
        "-f", "segment", "-segment_time", str(segment_seconds),
        "-reset_timestamps", "1",
        pattern,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg 转码切片失败: {res.stderr[-300:]}")
    chunks = sorted(glob.glob(os.path.join(out_dir, "chunk_*.m4a")))
    if not chunks:
        raise RuntimeError("ffmpeg 未输出有效音频切片")
    return chunks


def _download_stream_fast(stream_url, headers, out_dir, stem="stream_audio"):
    """优先使用 yt-dlp 并发只拉纯音频流，失败时再用 ffmpeg -map 0:a:0 兜底。"""
    ff = _ffmpeg_bin()
    try:
        import yt_dlp
        out_tmpl = os.path.join(out_dir, f"{stem}.%(ext)s")
        opts = {
            "format": "bestaudio/best",
            "outtmpl": out_tmpl,
            "ffmpeg_location": os.path.dirname(ff),
            "concurrent_fragment_downloads": 8,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 20,
            "http_headers": headers or {},
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(stream_url, download=True)
        files = [
            f for f in glob.glob(os.path.join(out_dir, f"{stem}.*"))
            if not f.endswith((".part", ".ytdl")) and os.path.getsize(f) > 10000
        ]
        if files:
            return files[0]
    except Exception as e:
        print(f"[INFO] yt-dlp direct stream download fallback to ffmpeg: {e}")

    raw_out = os.path.join(out_dir, f"{stem}.m4a")
    if _download_stream_with_ffmpeg(stream_url, headers or {}, raw_out):
        return raw_out
    return None


def _download_stream_with_ffmpeg(stream_url, headers, out_path):
    ff = _ffmpeg_bin()
    hdr_lines = []
    for k in ("Referer", "Origin", "Cookie", "User-Agent"):
        v = headers.get(k) or headers.get(k.lower())
        if v:
            hdr_lines.append(f"{k}: {v}")
    cmd = [ff, "-y", "-rw_timeout", "15000000"]
    if hdr_lines:
        cmd += ["-headers", "\r\n".join(hdr_lines) + "\r\n"]
    cmd += ["-i", stream_url, "-vn", "-map", "0:a:0?", "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "48k", out_path]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    return res.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 10000


def _try_summitcast_direct(webcast_url, out_dir, config=None):
    """
    SummitCast (wsw.com / Jefferies 等投行大会) 原生 API 快通：
    自动完成 CSRF + 访客登记 + 优先抽取 `clipped_hls_manifest_url`（避免误抓数小时全天会场流），
    并用 yt-dlp/ffmpeg 高速仅拉取纯音轨。失败时平滑返回 (None, "") 回退 Playwright。
    """
    parsed = urllib.parse.urlparse(webcast_url)
    if "summitcast.com" not in (parsed.netloc or "").lower():
        return None, ""
    m = re.match(r"^/view/([^/]+)(?:/([^/?#]+))?", parsed.path or "")
    if not m:
        return None, ""
    event_id = m.group(1)
    seg2 = m.group(2) or ""
    qs = urllib.parse.parse_qs(parsed.query or "")
    session_id = (qs.get("session_id") or [""])[0] or (seg2 if seg2 and seg2 != "guest_book" else "")
    if not event_id or not session_id:
        return None, ""

    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    base_url = f"{parsed.scheme or 'https'}://{parsed.netloc}"

    def _sc_req(path, method="GET", payload=None, token=None, csrf=None):
        hdrs = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json",
            "Authorization": f"Bearer {token or 'null'}",
            "Referer": webcast_url,
            "Origin": base_url,
        }
        if csrf:
            hdrs["X-CSRF-Token"] = csrf
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{base_url}{path}", data=data, headers=hdrs, method=method)
        with opener.open(req, timeout=15) as r:
            raw = r.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw else {}

    try:
        csrf_res = _sc_req("/api/csrf/token")
        csrf_token = (csrf_res.get("data") or {}).get("csrf_token") or ""
        for ck in cj:
            if ck.name == "csrf-token" and not csrf_token:
                csrf_token = ck.value

        ev_res = _sc_req(f"/api/event/get_by_id/{event_id}")
        ev_data = ev_res.get("data") or {}
        sess_res = _sc_req(f"/api/session/get_by_id/{session_id}")
        sess_data = sess_res.get("data") or {}

        event_name = str(ev_data.get("name") or (sess_data.get("event") or {}).get("name") or "").strip()
        sess_title = str(sess_data.get("title") or "").strip()
        detected_title = event_name
        if sess_title and sess_title.lower() not in event_name.lower():
            detected_title = f"{event_name} — {sess_title}".strip(" —") if event_name else sess_title

        if sess_data.get("webcast_enabled") is False:
            raise RuntimeError("该 SummitCast 场次尚未开放 Webcast 播放")
        if sess_data.get("meetmax_access_only") is True:
            raise RuntimeError("该 SummitCast 场次仅限 MeetMax 参会者访问")

        auth_sess = {}
        stream_url = (
            sess_data.get("clipped_hls_manifest_url")
            or sess_data.get("hls_manifest_url")
            or (sess_data.get("play_video") or {}).get("clipped_hls_manifest_url")
            or (sess_data.get("play_video") or {}).get("hls_manifest_url")
        )
        if not stream_url:
            vcode = ""
            token = ""
            if ev_data.get("viewer_verification_required"):
                v_res = _sc_req(
                    "/api/viewer/verify_email",
                    method="POST",
                    payload={"event_id": event_id, "session_id": session_id, "email": "neo664939@gmail.com"},
                    csrf=csrf_token,
                )
                token = v_res.get("access_token") or (v_res.get("data") or {}).get("access_token") or ""
                if not token:
                    vcode = _fetch_summitcast_verification_code(config)

            if not token:
                reg_payload = {
                    "event_id": event_id,
                    "first": "Research",
                    "last": "Desk",
                    "company": "Biotech Research",
                    "email": "neo664939@gmail.com",
                }
                if vcode:
                    reg_payload["verification_code"] = vcode
                reg_res = _sc_req(
                    f"/api/viewer?session_id={urllib.parse.quote(session_id)}",
                    method="POST",
                    payload=reg_payload,
                    csrf=csrf_token,
                )
                token = reg_res.get("access_token") or (reg_res.get("data") or {}).get("access_token") or ""

            if token:
                auth_sess = (_sc_req(f"/api/session/get_by_id/{session_id}", token=token)).get("data") or {}
                stream_url = (
                    auth_sess.get("clipped_hls_manifest_url")
                    or auth_sess.get("hls_manifest_url")
                    or (auth_sess.get("play_video") or {}).get("clipped_hls_manifest_url")
                    or (auth_sess.get("play_video") or {}).get("hls_manifest_url")
                )
                if not stream_url:
                    vid_res = (_sc_req(f"/api/video/session/{session_id}?session_id={urllib.parse.quote(session_id)}", token=token)).get("data") or {}
                    items = vid_res.get("items") if isinstance(vid_res, dict) else []
                    for it in (items or []):
                        u = it.get("clipped_hls_manifest_url") or it.get("hls_manifest_url")
                        if u:
                            stream_url = u
                            break

        if stream_url:
            print(f"[INFO] SummitCast direct API resolved stream ({'clipped' if 'clipped' in str(stream_url) or auth_sess.get('clipped_hls_manifest_url') == stream_url else 'hls'}): {stream_url}")
            raw_file = _download_stream_fast(stream_url, {"Referer": f"{base_url}/"}, out_dir, stem="summitcast_audio")
            if raw_file:
                return raw_file, detected_title
    except RuntimeError:
        raise
    except Exception as e:
        print(f"[INFO] SummitCast direct API fallback to Playwright: {e}")
    return None, ""


def _try_ytdlp(url, out_dir):
    try:
        import yt_dlp
    except ImportError:
        return None, ""
    out_tmpl = os.path.join(out_dir, "ytdlp_audio.%(ext)s")
    opts = {
        "format": "bestaudio/best",
        "outtmpl": out_tmpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = (info or {}).get("title") or ""
        files = glob.glob(os.path.join(out_dir, "ytdlp_audio.*"))
        if files and os.path.getsize(files[0]) > 10000:
            return files[0], title
    except Exception:
        pass
    return None, ""


def _fetch_summitcast_verification_code(config, max_wait_sec=18):
    """若 SummitCast 开启了邮箱验证码，从用户 Gmail 读取最近 3 分钟验证码。"""
    app_pw = (config or {}).get("GMAIL_APP_PASSWORD", "").strip()
    if not app_pw:
        return ""
    import email as _email
    import imaplib as _imaplib
    deadline = time.time() + max_wait_sec
    while time.time() < deadline:
        try:
            mail = _imaplib.IMAP4_SSL("imap.gmail.com", 993)
            mail.login("neo664939@gmail.com", app_pw)
            mail.select("INBOX", readonly=True)
            _, data = mail.search(None, '(OR SUBJECT "verification" SUBJECT "SummitCast")')
            nums = (data[0].split() if data and data[0] else [])[-5:]
            for n in reversed(nums):
                _, mdata = mail.fetch(n, "(RFC822)")
                msg = _email.message_from_bytes(mdata[0][1])
                raw = mdata[0][1].decode("utf-8", errors="ignore")
                if "summitcast" in raw.lower() or "verification code" in raw.lower():
                    m = re.search(r"\b([A-Z0-9]{4,8})\b", re.sub(r"<[^>]+>", " ", raw))
                    if m:
                        mail.logout()
                        return m.group(1)
            mail.logout()
        except Exception:
            pass
        time.sleep(3)
    return ""


def _fill_spa_form_native(page):
    """使用 Playwright 原生 fill()/check() 兼容 React 19 / MUI 受控表单。"""
    any_filled = False
    try:
        inputs = page.locator("input:visible:not([type=hidden]):not([disabled])")
        cnt = inputs.count()
        for i in range(cnt):
            el = inputs.nth(i)
            typ = (el.get_attribute("type") or "text").lower()
            if typ == "checkbox":
                if not el.is_checked():
                    el.check()
                    any_filled = True
                continue
            if typ in ("submit", "button", "radio"):
                continue
            cur_val = el.input_value() or ""
            if cur_val.strip():
                continue
            hint = " ".join([
                el.get_attribute("name") or "",
                el.get_attribute("id") or "",
                el.get_attribute("placeholder") or "",
                el.get_attribute("aria-label") or "",
            ]).lower()
            if "verification" in hint or "code" in hint:
                continue
            if "email" in hint or "mail" in hint or typ == "email":
                el.fill("neo664939@gmail.com")
            elif "first" in hint:
                el.fill("Research")
            elif "last" in hint:
                el.fill("Desk")
            elif "company" in hint or "firm" in hint or "org" in hint:
                el.fill("Biotech Research")
            elif "title" in hint or "role" in hint or "job" in hint:
                el.fill("Analyst")
            elif "phone" in hint or "tel" in hint:
                el.fill("2125550100")
            elif "name" in hint:
                el.fill("Research Desk")
            elif el.get_attribute("required") is not None:
                el.fill("Research")
            else:
                continue
            any_filled = True
    except Exception:
        pass
    return any_filled


def _capture_with_playwright(webcast_url, out_dir, config=None):
    """
    使用无头 Chromium 打开 Webcast 页面，自动完成常见访客登记表单（含 React SPA 如 SummitCast）、
    触发播放并拦截底层 .m3u8 / .mp3 / .m4a / .mp4 媒体流请求。
    """
    _ensure_playwright_chromium()
    from playwright.sync_api import sync_playwright

    captured = []
    page_title = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        page = ctx.new_page()

        def on_req(req):
            u = req.url
            if STREAM_EXT_PAT.search(u):
                captured.append((2, u, dict(req.headers)))

        def on_resp(resp):
            ct = (resp.headers.get("content-type") or "").lower()
            if any(k in ct for k in ("mpegurl", "audio/", "video/mp4", "octet-stream")) and STREAM_EXT_PAT.search(resp.url):
                captured.append((2, resp.url, dict(resp.request.headers)))
            elif "application/json" in ct and any(k in resp.url.lower() for k in ("video", "stream", "session", "media")):
                try:
                    txt = resp.text()
                    data_obj = json.loads(txt)
                    d = data_obj.get("data") if isinstance(data_obj, dict) else None
                    if isinstance(d, dict):
                        if d.get("clipped_hls_manifest_url"):
                            captured.append((0, d["clipped_hls_manifest_url"], {"Referer": page.url}))
                        if d.get("hls_manifest_url"):
                            captured.append((1, d["hls_manifest_url"], {"Referer": page.url}))
                    for m in re.finditer(r'https?://[^\s"\'<>]+(?:\.m3u8|\.mp3|\.m4a|\.mp4)[^\s"\'<>]*', txt, re.I):
                        captured.append((2, m.group(0), {"Referer": page.url}))
                except Exception:
                    pass

        page.on("request", on_req)
        page.on("response", on_resp)

        try:
            page.goto(webcast_url, wait_until="networkidle", timeout=40000)
        except Exception:
            page.goto(webcast_url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_selector("input, video, audio, button", timeout=10000)
        except Exception:
            pass
        page.wait_for_timeout(1500)

        html_content = page.content()
        if CAPTCHA_PAT.search(html_content):
            browser.close()
            raise CaptchaBlockedError("目标 Webcast 页面带有真人验证码（CAPTCHA / Cloudflare Turnstile），无法自动抓取。")

        page_title = (page.title() or "").strip()

        # 若为登记表单页（如 SummitCast / wsw.com / Notified / Q4），自动填写访客信息并提交
        for _step in range(3):
            if captured:
                break
            vc_loc = page.locator("input[name='verification_code']:visible")
            if vc_loc.count() > 0 and not (vc_loc.first.input_value() or "").strip():
                code = _fetch_summitcast_verification_code(config)
                if code:
                    vc_loc.first.fill(code)

            filled = _fill_spa_form_native(page)
            if filled:
                try:
                    sub = page.locator("button[type=submit]:visible, input[type=submit]:visible, button:has-text('Submit'):visible, button:has-text('Register'):visible, button:has-text('Join'):visible")
                    if sub.count() > 0:
                        sub.first.click(timeout=5000)
                except Exception:
                    pass
                page.wait_for_timeout(4500)
                if CAPTCHA_PAT.search(page.content()):
                    browser.close()
                    raise CaptchaBlockedError("目标 Webcast 提交登记后触发真人验证码，无法自动抓取。")

            # 尝试点击播放器 Play 按钮触发流加载
            page.evaluate("""() => {
                const btns = [...document.querySelectorAll('button, a, [role=button]')];
                for (const b of btns) {
                    const t = (b.innerText || b.getAttribute('aria-label') || b.title || '').toLowerCase();
                    if (/play|listen|launch|watch|start/.test(t)) { try { b.click(); } catch(e){} }
                }
                const media = document.querySelector('audio, video');
                if (media) { try { media.play(); } catch(e){} }
            }""")
            page.wait_for_timeout(4500)

        # 检查页面内 <audio>/<video> src 或内联脚本中的 .m3u8/.mp3 URL
        if not captured:
            dom_urls = page.evaluate("""() => {
                const out = [];
                document.querySelectorAll('audio, video, source').forEach(el => {
                    if (el.src) out.push(el.src);
                });
                return out;
            }""")
            for u in dom_urls:
                if STREAM_EXT_PAT.search(u):
                    captured.append((2, u, {"Referer": page.url}))
            for m in re.finditer(r'https?://[^\s"\'<>]+(?:\.m3u8|\.mp3|\.m4a|\.mp4)[^\s"\'<>]*', page.content(), re.I):
                captured.append((2, m.group(0), {"Referer": page.url}))

        cookies = ctx.cookies()
        cookie_hdr = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        if not page_title:
            page_title = (page.title() or "").strip()
        browser.close()

    # 优先选择 clipped_hls_manifest_url -> .m3u8 -> .mp3/.m4a
    def _rank(item):
        prio, u, _ = item
        ul = u.lower()
        sub = 0 if ".m3u8" in ul or "stream.mux.com/" in ul else (1 if ".mp3" in ul or ".m4a" in ul else 2)
        return (prio, sub)

    seen = set()
    ordered = []
    for _prio, u, hdr in sorted(captured, key=_rank):
        if u not in seen:
            seen.add(u)
            if cookie_hdr and "Cookie" not in hdr and "cookie" not in hdr:
                hdr["Cookie"] = cookie_hdr
            ordered.append((u, hdr))

    for stream_url, hdr in ordered[:5]:
        raw_out = _download_stream_fast(stream_url, hdr, out_dir, stem="captured_audio")
        if raw_out:
            return raw_out, page_title

    raise RuntimeError("未能从该 Webcast 页面拦截到可下载的音频流，建议用浏览器保存音频后拖入 Google Drive 文件夹。")


def download_and_slice_webcast(webcast_url, work_dir, config=None):
    """下载任意 Webcast 音频并按 10 分钟切片，返回 (chunk_paths, detected_title)。"""
    raw_file = None
    title = ""

    if STREAM_EXT_PAT.search(webcast_url):
        raw_file = _download_stream_fast(webcast_url, {}, work_dir, stem="direct_audio")

    if not raw_file:
        raw_file, title = _try_summitcast_direct(webcast_url, work_dir, config=config)

    if not raw_file:
        raw_file, title = _try_ytdlp(webcast_url, work_dir)

    if not raw_file:
        raw_file, title = _capture_with_playwright(webcast_url, work_dir, config=config)

    chunks = _slice_audio_to_m4a_chunks(raw_file, work_dir, segment_seconds=600)
    return chunks, title


def _build_domain_glossary(stock, desk_doc):
    terms = list(stock.get("keywords") or [])
    if desk_doc:
        for p in (desk_doc.get("pipeline") or []):
            for k in ("asset", "target", "indication"):
                if p.get(k):
                    terms.append(str(p[k]))
        for person in ((desk_doc.get("management") or {}).get("people") or []):
            if person.get("name"):
                terms.append(str(person["name"]))
    uniq = []
    seen = set()
    for t in terms:
        t = t.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            uniq.append(t)
    return ", ".join(uniq[:35])


def _gemini_file_api_transcribe(api_key, chunk_path, prompt):
    """当切片超过 inlineData 体积限制时回退使用 Gemini File API 上传音频。"""
    fsize = os.path.getsize(chunk_path)
    init_url = f"https://generativelanguage.googleapis.com/upload/v1beta/files?key={urllib.parse.quote(api_key)}"
    init_req = urllib.request.Request(
        init_url,
        data=json.dumps({"file": {"display_name": os.path.basename(chunk_path)}}).encode("utf-8"),
        method="POST",
        headers={
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(fsize),
            "X-Goog-Upload-Header-Content-Type": "audio/mp4",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(init_req, timeout=30) as r:
        upload_url = r.headers.get("X-Goog-Upload-URL")
    if not upload_url:
        raise RuntimeError("Gemini File API 未返回 upload_url")

    with open(chunk_path, "rb") as f:
        audio_bytes = f.read()
    up_req = urllib.request.Request(
        upload_url,
        data=audio_bytes,
        method="POST",
        headers={
            "Content-Length": str(fsize),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
    )
    with urllib.request.urlopen(up_req, timeout=120) as r:
        meta = json.loads(r.read().decode("utf-8"))
    file_info = meta.get("file") or meta
    file_uri = file_info["uri"]
    file_name = file_info["name"]

    try:
        for _ in range(20):
            chk_req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/{file_name}?key={urllib.parse.quote(api_key)}"
            )
            with urllib.request.urlopen(chk_req, timeout=15) as r:
                st = json.loads(r.read().decode("utf-8"))
            if st.get("state") == "ACTIVE":
                break
            time.sleep(2)

        last_err = None
        for model in vault_sync.VAULT_MODELS[:3]:
            try:
                gen_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
                payload = {
                    "contents": [{"parts": [{"fileData": {"mimeType": "audio/mp4", "fileUri": file_uri}}, {"text": prompt}]}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 8192},
                }
                res = vault_sync.http_json(gen_url, method="POST", payload=payload, timeout=180)
                parts = (((res.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                txt = "\n".join(p.get("text", "") for p in parts).strip()
                if txt:
                    return txt
            except Exception as e:
                last_err = e
        if last_err:
            raise last_err
        return ""
    finally:
        try:
            del_req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/{file_name}?key={urllib.parse.quote(api_key)}",
                method="DELETE",
            )
            urllib.request.urlopen(del_req, timeout=10).close()
        except Exception:
            pass


def transcribe_audio_chunks(chunk_paths, stock, desk_doc, api_keys):
    """逐片原生听音转写为 100% 完整英文逐字稿。"""
    glossary = _build_domain_glossary(stock, desk_doc)
    keys = vault_sync.parse_api_keys(api_keys) if isinstance(api_keys, str) else list(api_keys)
    parts_txt = []

    for idx, cpath in enumerate(chunk_paths):
        prompt = (
            f"You are a professional biotech equity research transcriptionist.\n"
            f"Transcribe this audio segment (Part {idx+1} of {len(chunk_paths)}) for {stock['ticker']} ({stock['company']}) "
            f"100% VERBATIM in English.\n"
            f"Domain glossary (spell these drug/gene/executive names accurately): {glossary}\n"
            f"Strict Rules:\n"
            f"1. Output ONLY the full verbatim English transcript. Do NOT summarize, skip Q&A, or omit numbers/doses/p-values/timelines.\n"
            f"2. Identify speaker turns clearly on new lines using **[Moderator / Analyst]:** and **[Management]:**.\n"
            f"3. Preserve exact numerical figures, percentages, trial names, and dates spoken."
        )
        fsize = os.path.getsize(cpath)
        text = ""
        if fsize <= 12 * 1024 * 1024:
            with open(cpath, "rb") as f:
                raw_bytes = f.read()
            text, _ = vault_sync.call_gemini_with_rotation(
                keys, prompt, inline_bytes=raw_bytes, inline_mime="audio/mp4", expect_json=False, deep_thinking=False
            )
        if not text:
            for k in keys:
                try:
                    text = _gemini_file_api_transcribe(k, cpath, prompt)
                    if text:
                        break
                except Exception as e:
                    print(f"[WARN] File API transcribe retry on key: {e}")
        if text:
            parts_txt.append(f"--- Part {idx+1} ---\n{text.strip()}")
    return "\n\n".join(parts_txt).strip()


def _build_english_transcript_pdf_bytes(title, subtitle, transcript_text):
    """用 PyMuPDF 将完整英文逐字稿生成结构清晰的英文原稿 PDF 二进制流。"""
    html_paragraphs = []
    for para in transcript_text.splitlines():
        p = para.strip()
        if not p:
            continue
        if p.startswith("--- Part"):
            html_paragraphs.append(f"<h3>{html.escape(p)}</h3>")
            continue
        ep = html.escape(p)
        ep = re.sub(r"\*\*\[([^\]]+)\]\*\*[:：]?", r"<b style='color:#1d4ed8'>[\1]:</b>", ep)
        html_paragraphs.append(f"<p>{ep}</p>")

    story_html = f"""
    <style>
      body {{ font-family: Helvetica, Arial, sans-serif; font-size: 9.5pt; line-height: 1.48; color: #111827; }}
      h1 {{ font-size: 14pt; color: #0f172a; margin: 0 0 4pt 0; }}
      .sub {{ font-size: 8.5pt; color: #475569; margin: 0 0 12pt 0; padding-bottom: 6pt; border-bottom: 1pt solid #cbd5e1; }}
      h3 {{ font-size: 10pt; color: #334155; margin: 10pt 0 4pt 0; }}
      p {{ margin: 0 0 6pt 0; }}
    </style>
    <h1>{html.escape(title)}</h1>
    <div class="sub">{html.escape(subtitle)}</div>
    {"".join(html_paragraphs)}
    """
    story = fitz.Story(html=story_html)
    mediabox = fitz.paper_rect("letter")
    where = mediabox + (42, 42, -42, -42)
    writer = fitz.DocumentWriter(io_bytes := __import__("io").BytesIO())
    more = 1
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev, None)
        writer.end_page()
    writer.close()
    return io_bytes.getvalue()


def _upload_raw_pdf_to_drive(access_token, folder_id, filename, pdf_bytes):
    boundary = "===webcast_raw_pdf_boundary==="
    meta = json.dumps({"name": filename, "parents": [folder_id]}).encode("utf-8")
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8")
        + meta
        + f"\r\n--{boundary}\r\nContent-Type: application/pdf\r\n\r\n".encode("utf-8")
        + pdf_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    req = urllib.request.Request(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,webViewLink",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    return info.get("webViewLink") or f"https://drive.google.com/file/d/{info['id']}/view"


def finalize_transcript_to_vault_and_desk(
    access_token,
    config,
    stock,
    base_name,
    conf_title,
    event_date,
    source_url,
    transcript_text,
    send_pushplus_fn=None,
    job_doc=None,
    deadline=None,
):
    """
    将完整英文逐字稿 -> 生成英文原稿 PDF -> 生成左英右中双栏全文 [译].pdf ->
    写入 Google Sheet Vault -> 微信推送 -> 更新研究台待审核提案。
    """
    api_keys = vault_sync.parse_api_keys(config.get("GEMINI_API_KEY", ""))
    push_token = (config.get("PUSHPLUS_TOKEN") or "").strip()
    ticker = stock["ticker"]
    role_label = "公司内部官方口径 (Deck/Transcript)"

    vault_tree = vault_sync.ensure_vault_folders(access_token, [stock], api_keys=api_keys)
    folder_id = vault_tree["stocks"][ticker]["internal"]["id"]

    # 1. 生成并上传英文逐字稿 PDF
    raw_pdf_bytes = _build_english_transcript_pdf_bytes(
        f"[{ticker}] {conf_title or base_name} — Verbatim Transcript",
        f"Company: {stock['company']} | Date: {event_date} | Source: {source_url or 'Audio'}",
        transcript_text,
    )
    raw_pdf_name = f"{base_name}.pdf"
    raw_pdf_link = _upload_raw_pdf_to_drive(access_token, folder_id, raw_pdf_name, raw_pdf_bytes)

    # 2. 调用 vault_sync 生成左英右中双栏全文 [译].pdf
    dual_pdf_bytes, summary, bilingual_md = vault_sync.translate_pdf_preserve_layout_side_by_side(
        api_keys, stock, role_label, raw_pdf_name, raw_pdf_bytes, deadline=deadline
    )
    if dual_pdf_bytes:
        dual_pdf_link, doc_link = vault_sync.upload_pdf_bytes_to_drive(
            access_token, folder_id, base_name, dual_pdf_bytes
        )
    else:
        styled_html = vault_sync.markdown_to_styled_html(
            f"[{ticker}] {base_name} (中英对照全文精译)",
            f"标的：{ticker} ({stock['company']}) ｜ 口径：{role_label}",
            summary,
            bilingual_md or transcript_text[:20000],
        )
        dual_pdf_link, doc_link = vault_sync.create_bilingual_doc_and_pdf_in_drive(
            access_token, folder_id, base_name, styled_html
        )

    bj_time = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
    v_id = f"WC_{ticker}_{hash(raw_pdf_name) & 0xffffffff:x}"
    vault_sync.append_vault_sheet_row(
        access_token,
        [bj_time, ticker, role_label, raw_pdf_name, summary, dual_pdf_link, doc_link, raw_pdf_link, v_id],
    )

    if send_pushplus_fn and push_token:
        send_pushplus_fn(
            push_token,
            f"🎙️【Webcast 全文已转译】{ticker} | {(conf_title or base_name)[:22]}",
            f"<div style='font-family:sans-serif;line-height:1.68;font-size:14px;'>"
            f"<p><b>标的：</b>{ticker} ({html.escape(stock['company'])})<br/>"
            f"<b>会议：</b>{html.escape(conf_title or base_name)}（{html.escape(event_date)}）</p>"
            f"<div style='background:rgba(128,128,128,0.12);border-left:4px solid #f59e0b;padding:10px 12px;margin:10px 0;border-radius:4px;white-space:pre-wrap;'>{html.escape(summary)}</div>"
            f"<p><a href='{dual_pdf_link}'>📄 打开左英右中双栏全文 [译].pdf</a> ｜ <a href='{raw_pdf_link}'>🗒️ 英文原稿 PDF</a></p>"
            f"</div>",
        )

    # 3. 同步研究台提案（若是由研究台队列触发，直接更新原 proposals/{job_id} 为 pending 并保留 createdAt）
    if job_doc and desk_bridge.is_enabled():
        desk_doc = desk_bridge.get_doc("tickers", ticker, timeout=8) or {}
        cat_titles = [c.get("title") for c in (desk_doc.get("catalysts") or []) if c.get("title")]
        prompt = f"""请严格按照《生科标的研究台 genSpec》与【第 0 条严谨无损铁律】，从以下 {ticker} 会议逐字稿中抽取待审核提案 items。
⚠️ 铁律：
1. 每条 item 必须严格使用扁平结构：{{"action":"add","target":"expect.views|expect.insights|sources","reason":"一句话依据","fields":{{...}}}}。
2. `expect.views` 的 `fields` 精确键名：`cat`（严格匹配：{json.dumps(cat_titles[:6], ensure_ascii=False)}）、`side`（`"公司"`）、`src`（`"公司口径（{conf_title or base_name}）"`）、`date`（`"{event_date}"`）、`venue`、`eff`（数字/门槛预期）、`frame`（定调）、`args`（完整会议口径，保留所有样本量/剂量/时间点/数值）、`safety`、`focus`、`full`（`"是"`）、`url`（`"{dual_pdf_link}"`）。
3. `expect.insights` 的 `fields` 精确键名：`topic`（仅限 `"医生与患者"|"疗效门槛"|"竞争格局"|"安全与给药"|"商业化"|"管理层可信度"`）、`claim`、`evidence`、`sowhat`（以 `AI 判断：` 开头）、`src`、`date`。
4. 另附 1 条 `sources`（`fields` 仅含 `"title": "{conf_title or base_name}（双语对照逐字稿）"`, `"url": "{dual_pdf_link}"`）。
5. 只返回 JSON 对象：{{"items":[...]}}。

【会议逐字稿原文】：
{transcript_text[:22000]}"""
        items = [{"action": "add", "target": "sources", "reason": "自动归档 Webcast 双语对照全文 PDF", "fields": {"title": f"{conf_title or base_name}（双语对照逐字稿）", "url": dual_pdf_link}}]
        try:
            raw_json, _ = vault_sync.call_gemini_with_rotation(api_keys, prompt, expect_json=True, deep_thinking=True)
            if raw_json:
                parsed = json.loads(raw_json)
                cleaned = desk_bridge.normalize_proposal_items(
                    parsed.get("items") or [],
                    default_date=event_date,
                    default_src=f"公司口径（{conf_title or base_name}）",
                    default_url=dual_pdf_link,
                )
                if cleaned:
                    items = cleaned[:16]
        except Exception:
            pass
        _update_job_status(
            job_doc,
            "pending",
            f"已完成语音转写与左英右中全文精译（{len(transcript_text)} 字符），请核对以下结构化更新并写入。",
            extra={"items": items, "source": f"Webcast 语音自动转译 · {conf_title or base_name}"},
        )
    else:
        try:
            desk_bridge.sync_vault_doc_to_desk(
                ticker, role_label, raw_pdf_name, summary, bilingual_md or transcript_text[:12000],
                dual_pdf_link, raw_pdf_link, api_keys, vault_sync.call_gemini_with_rotation, deadline=deadline
            )
        except Exception as e:
            print(f"[WARN] Desk sync after audio failed: {e}")

    return dual_pdf_link, raw_pdf_link


def process_audio_drive_file(
    access_token, config, stock, fmeta, audio_bytes, send_pushplus_fn=None, deadline=None
):
    """入口 B：处理直接拖入 Google Drive 的音频/视频文件。"""
    fname = fmeta["name"]
    base_name = os.path.splitext(fname)[0]
    m_dt = re.match(r"^(\d{4}-\d{2}-\d{2})", base_name)
    event_date = m_dt.group(1) if m_dt else datetime.datetime.now().strftime("%Y-%m-%d")
    api_keys = vault_sync.parse_api_keys(config.get("GEMINI_API_KEY", ""))
    desk_doc = desk_bridge.get_doc("tickers", stock["ticker"], timeout=6) if desk_bridge.is_enabled() else {}

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, fname)
        with open(in_path, "wb") as f:
            f.write(audio_bytes)
        chunks = _slice_audio_to_m4a_chunks(in_path, tmpdir, segment_seconds=600)
        transcript_text = transcribe_audio_chunks(chunks, stock, desk_doc, api_keys)
        if not transcript_text or len(transcript_text) < 100:
            raise RuntimeError("音频转写结果为空或过短")
        return finalize_transcript_to_vault_and_desk(
            access_token, config, stock, base_name, base_name, event_date,
            fmeta.get("webViewLink", ""), transcript_text, send_pushplus_fn=send_pushplus_fn, deadline=deadline
        )


def process_queued_desk_webcasts(access_token, config, portfolio, send_pushplus_fn=None, deadline=None):
    """入口 A：轮询研究台 Firestore proposals 中 status=='queued_webcast' 的队列任务。"""
    if not desk_bridge.is_enabled():
        return 0
    if deadline and deadline - time.time() < 270:
        return 0

    try:
        all_props = desk_bridge.list_collection("proposals", timeout=8)
    except Exception as e:
        print(f"[WARN] Failed listing webcast queue: {e}")
        return 0

    queued = []
    for pid, pdoc in all_props.items():
        if pdoc.get("status") == "queued_webcast" and pdoc.get("webcastUrl"):
            pdoc["id"] = pid
            queued.append(pdoc)
    if not queued:
        return 0

    queued.sort(key=lambda x: str(x.get("createdAt") or ""))
    portfolio_map = {str(s["ticker"]).upper(): s for s in portfolio}
    api_keys = vault_sync.parse_api_keys(config.get("GEMINI_API_KEY", ""))
    processed = 0

    for job in queued[:1]:  # 每轮最多消费 1 条长音频，保证自接力稳定
        if deadline and deadline - time.time() < 150:
            break
        sym = str(job.get("sym") or "").upper().strip()
        url = str(job.get("webcastUrl") or "").strip()
        conf_title = str(job.get("confTitle") or "").strip()
        event_date = str(job.get("eventDate") or datetime.datetime.now().strftime("%Y-%m-%d")).strip()
        stock = portfolio_map.get(sym) or {"ticker": sym, "company": sym, "keywords": [sym]}
        desk_doc = desk_bridge.get_doc("tickers", sym, timeout=6) or {}

        print(f"[INFO] Starting webcast transcription job {job['id']} for {sym}: {url}")
        _update_job_status(job, "transcribing", "正在打开播放器并抓取音频流…")

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                chunks, detected_title = download_and_slice_webcast(url, tmpdir, config=config)
                final_title = conf_title or detected_title or f"{sym} Webcast"
                safe_title = re.sub(r"[^A-Za-z0-9\u4e00-\u9fa5_-]+", "_", final_title)[:50].strip("_")
                base_name = f"{event_date}-{sym}_{safe_title}_Transcript"

                _update_job_status(
                    job,
                    "transcribing",
                    f"已抓取音频并切分为 {len(chunks)} 段（每段 10 分钟），正在调用 Gemini 原生听音转写完整英文逐字稿…",
                    extra={"confTitle": final_title},
                )
                transcript_text = transcribe_audio_chunks(chunks, stock, desk_doc, api_keys)
                if not transcript_text or len(transcript_text) < 120:
                    raise RuntimeError("音频转写结果为空或过短，可能尚未开始播放")

                _update_job_status(
                    job,
                    "transcribing",
                    f"已完成英文逐字稿（{len(transcript_text)} 字符），正在生成左英右中双栏全文 [译].pdf 并同步入库…",
                )
                finalize_transcript_to_vault_and_desk(
                    access_token, config, stock, base_name, final_title, event_date,
                    url, transcript_text, send_pushplus_fn=send_pushplus_fn, job_doc=job, deadline=deadline
                )
                processed += 1
        except CaptchaBlockedError as ce:
            _update_job_status(
                job,
                "webcast_error",
                f"受限于真人验证码：{ce} 请在浏览器保存音频文件（.mp3/.m4a/.mp4）直接拖入 Google Drive「{sym}/01_公司内部官方口径」文件夹，云端会自动完成转写与翻译。",
            )
        except Exception as e:
            _update_job_status(
                job,
                "webcast_error",
                f"自动抓流或转写失败：{str(e)[:280]}。可将音频保存后拖入 Google Drive「{sym}/01_公司内部官方口径」兜底转译。",
            )

    return processed
