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
from email.utils import parsedate_to_datetime
import glob
import hashlib
import html
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import desk_bridge
import gemini_client
import vault_sync

AUDIO_EXTS = (".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".mp4", ".webm", ".mkv")
CAPTCHA_PAT = re.compile(r"(recaptcha|hcaptcha|cf-turnstile|challenges\.cloudflare\.com|verify you are human)", re.I)
STREAM_EXT_PAT = re.compile(r"(\.m3u8|\.mp3|\.m4a|\.aac|\.mp4|\.mpd)(\?|$)", re.I)
PURE_PLAYER_HOST_PAT = re.compile(
    r"(summitcast\.com|wsw\.com|webcasts\.com|openexc\.com|openexchange|viavid\.com|choruscall|mediasite|on24\.com|lifescievents|gowebcasting|edge\.media-server\.com|quartr|veracast\.com|vcall\.com|webcast-eqs\.com|luminatenetwork\.com)",
    re.I,
)
WEBCAST_HOST_PAT = re.compile(
    r"(summitcast\.com|wsw\.com|webcasts\.com|openexc\.com|openexchange|q4inc\.com|viavid\.com|notified\.com|choruscall|mediasite|on24\.com|lifescievents|gowebcasting|edge\.media-server\.com|quartr|veracast\.com|vcall\.com|webcast-eqs\.com|luminatenetwork\.com)",
    re.I,
)
CONF_ANNOUNCE_PAT = re.compile(
    r"\b(to\s+present\s+at|participate\s+in|investor\s+conference|healthcare\s+conference|fireside\s+chat|conference\s+call|webcast|r&d\s+day|earnings\s+call)\b",
    re.I,
)


class CaptchaBlockedError(RuntimeError):
    pass


def _validate_external_http_url(url):
    """仅允许公网 http/https URL，阻断 file:// / concat: / 前导 '-' 参数注入与私网/元数据 SSRF。"""
    u = str(url or "").strip()
    if not u or u.startswith("-"):
        raise ValueError("非法空链接或参数前缀链接")
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"不支持的 URL 协议: {parsed.scheme or 'none'}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError(f"禁止访问本地或内网主机: {host}")
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
            raise ValueError(f"禁止访问非公网 IP: {host}")
    except ValueError as ve:
        if "禁止访问" in str(ve):
            raise
    return u


def _is_generic_ir_listing_url(url):
    """判断是否为公司官网通用的 Events/IR 列表首页（非具体单场会议播放或详情页）。"""
    u = str(url or "").strip()
    if not u:
        return True
    if STREAM_EXT_PAT.search(u):
        return False
    p = urllib.parse.urlparse(u)
    path = (p.path or "/").rstrip("/").lower()
    if not path:
        return True
    if re.search(
        r"/(events?|events-and-presentations|events-publications(?:/events)?|news-events(?:/events(?:-presentations)?)?|news-and-events(?:/events(?:-and-presentations)?)?|news-releases|presentations?|webcasts?|investors?|investor-relations|ir)(?:/(?:upcoming|past|overview|all|home|default\.aspx|index\.(?:html?|php)))?$",
        path,
    ):
        return True
    if PURE_PLAYER_HOST_PAT.search(u):
        return False
    # q4inc.com / notified.com 托管整个 IR 列表页时（路径无具体事件 slug/id），仍判为列表页
    if re.search(r"/(events/\d{4}|overview|upcoming|past)/?$", path):
        return True
    return False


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
    stream_url = _validate_external_http_url(stream_url)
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
            "max_filesize": 260 * 1024 * 1024,
            "match_filter": yt_dlp.utils.match_filter_func("!is_live"),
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
    stream_url = _validate_external_http_url(stream_url)
    ff = _ffmpeg_bin()
    hdr_lines = []
    for k in ("Referer", "Origin", "Cookie", "User-Agent"):
        v = headers.get(k) or headers.get(k.lower())
        if v:
            clean_v = re.sub(r"[\r\n]+", " ", str(v)).strip()
            if clean_v:
                hdr_lines.append(f"{k}: {clean_v}")
    cmd = [ff, "-y", "-rw_timeout", "15000000"]
    if hdr_lines:
        cmd += ["-headers", "\r\n".join(hdr_lines) + "\r\n"]
    cmd += [
        "-i", stream_url,
        "-t", "7200", "-fs", "260M",
        "-vn", "-map", "0:a:0?", "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "48k",
        out_path,
    ]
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
        url = _validate_external_http_url(url)
        import yt_dlp
    except Exception:
        return None, ""
    out_tmpl = os.path.join(out_dir, "ytdlp_audio.%(ext)s")
    opts = {
        "format": "bestaudio/best",
        "outtmpl": out_tmpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "max_filesize": 260 * 1024 * 1024,
        "match_filter": yt_dlp.utils.match_filter_func("!is_live"),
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
    """若 SummitCast 开启了邮箱验证码，从用户 Gmail 读取最近 5 分钟验证码。"""
    app_pw = ((config or {}).get("GMAIL_APP_PASSWORD") or os.environ.get("GMAIL_APP_PASSWORD") or "").strip()
    gmail_user = ((config or {}).get("GMAIL_ADDRESS") or os.environ.get("GMAIL_ADDRESS") or "neo664939@gmail.com").strip()
    if not app_pw:
        return ""
    import email as _email
    import imaplib as _imaplib
    deadline = time.time() + max_wait_sec
    while time.time() < deadline:
        mail = None
        try:
            mail = _imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=12)
            mail.login(gmail_user, app_pw)
            mail.select("INBOX", readonly=True)
            _, data = mail.search(None, '(OR SUBJECT "verification" SUBJECT "SummitCast")')
            nums = (data[0].split() if data and data[0] else [])[-5:]
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            for n in reversed(nums):
                _, mdata = mail.fetch(n, "(BODY.PEEK[])")
                if not mdata or not mdata[0] or not isinstance(mdata[0][1], bytes):
                    continue
                msg = _email.message_from_bytes(mdata[0][1])
                date_hdr = (msg.get("Date") or "").strip()
                if date_hdr:
                    try:
                        mdt = parsedate_to_datetime(date_hdr)
                        if mdt.tzinfo is None:
                            mdt = mdt.replace(tzinfo=datetime.timezone.utc)
                        if (now_utc - mdt).total_seconds() > 300:
                            continue
                    except Exception:
                        pass
                body_parts = []
                if msg.is_multipart():
                    for part in msg.walk():
                        ctype = part.get_content_type()
                        if ctype in ("text/plain", "text/html") and "attachment" not in str(part.get("Content-Disposition", "")):
                            payload = part.get_payload(decode=True)
                            if payload:
                                body_parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
                else:
                    payload = msg.get_payload(decode=True)
                    if payload:
                        body_parts.append(payload.decode(msg.get_content_charset() or "utf-8", errors="replace"))
                plain_body = re.sub(r"<[^>]+>", " ", "\n".join(body_parts))
                if "summitcast" in plain_body.lower() or "verification" in plain_body.lower():
                    m = re.search(
                        r"(?:verification\s+code|passcode|code|pin)\s*(?:is|:)?\s*([A-Z0-9]{4,8})\b",
                        plain_body,
                        re.I,
                    )
                    if m:
                        return m.group(1)
        except Exception as e:
            print(f"[WARN] Verification code fetch error: {e}")
        finally:
            if mail is not None:
                try:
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

    webcast_url = _validate_external_http_url(webcast_url)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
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
                        raise CaptchaBlockedError("目标 Webcast 提交登记后触发真人验证码，无法自动抓取。")

                # 尝试点击播放器 Play 按钮触发流加载（仅限 button / role=button，避免误点全局导航 <a>）
                page.evaluate("""() => {
                    const btns = [...document.querySelectorAll('button, [role=button]')];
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
        finally:
            try:
                browser.close()
            except Exception:
                pass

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

    for idx, (stream_url, hdr) in enumerate(ordered[:5]):
        try:
            raw_out = _download_stream_fast(stream_url, hdr, out_dir, stem=f"captured_audio_{idx}")
            if raw_out:
                return raw_out, page_title
        except Exception as de:
            print(f"[WARN] Candidate stream #{idx} failed: {de}")

    raise RuntimeError("未能从该 Webcast 页面拦截到可下载的音频流，建议用浏览器保存音频后拖入 Google Drive 文件夹。")


def download_and_slice_webcast(webcast_url, work_dir, config=None):
    """下载任意 Webcast 音频并按 10 分钟切片，返回 (chunk_paths, detected_title)。"""
    webcast_url = _validate_external_http_url(webcast_url)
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
            fstate = st.get("state")
            if fstate == "ACTIVE":
                break
            if fstate == "FAILED":
                raise RuntimeError(f"Gemini File API 音频预处理失败: {st.get('error', {})}")
            time.sleep(2)

        last_err = None
        for model in vault_sync.VAULT_MODELS[:4]:
            if not gemini_client.is_model_available(model):
                continue
            try:
                gen_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
                payload = {
                    "contents": [{"parts": [{"fileData": {"mimeType": "audio/mp4", "fileUri": file_uri}}, {"text": prompt}]}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 8192},
                }
                req = urllib.request.Request(
                    gen_url,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=180) as gresp:
                    res = json.loads(gresp.read().decode("utf-8", errors="replace"))
                parts = (((res.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                txt = "\n".join(p.get("text", "") for p in parts if p.get("text") and not p.get("thought")).strip()
                if txt:
                    return txt
            except urllib.error.HTTPError as he:
                last_err = he
                if he.code == 404:
                    gemini_client.mark_model_dead(model)
                elif he.code in (429, 503):
                    gemini_client.mark_model_cooldown(model, 180)
            except Exception as e:
                last_err = e
                if isinstance(e, TimeoutError) or "timed out" in str(e).lower():
                    gemini_client.mark_model_cooldown(model, 180)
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


def transcribe_audio_chunks(chunk_paths, stock, desk_doc, api_keys, deadline=None):
    """逐片原生听音转写为 100% 完整英文逐字稿。"""
    glossary = _build_domain_glossary(stock, desk_doc)
    keys = vault_sync.parse_api_keys(api_keys) if isinstance(api_keys, str) else list(api_keys)
    parts_txt = []
    failed_indices = []

    for idx, cpath in enumerate(chunk_paths):
        if deadline and deadline - time.time() < 35:
            raise TimeoutError(f"接近运行时间上限，第 {idx+1}/{len(chunk_paths)} 段音频未转写")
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
                keys, prompt, inline_bytes=raw_bytes, inline_mime="audio/mp4", expect_json=False, deep_thinking=False, deadline=deadline
            )
        if not text:
            for k in keys:
                if deadline and deadline - time.time() < 35:
                    break
                try:
                    text = _gemini_file_api_transcribe(k, cpath, prompt)
                    if text:
                        break
                except Exception as e:
                    print(f"[WARN] File API transcribe retry on key: {e}")
        if text:
            parts_txt.append(f"--- Part {idx+1} ---\n{text.strip()}")
        else:
            failed_indices.append(idx + 1)
            print(f"[WARN] Audio chunk Part {idx+1}/{len(chunk_paths)} produced empty transcript for {stock['ticker']}")

    if failed_indices and (len(chunk_paths) <= 2 or len(failed_indices) > 1):
        raise RuntimeError(f"音频转写缺失关键分段 Part {failed_indices}，中止归档以防丢失 Q&A")
    if failed_indices:
        parts_txt.append(f"[⚠️ 注意：原始音频第 {failed_indices} 段转写失败，该时段内容可能缺失，请结合原音频复核]")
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
    import pymupdf

    story = pymupdf.Story(html=story_html)
    mediabox = pymupdf.paper_rect("letter")
    where = mediabox + (42, 42, -42, -42)
    io_bytes = io.BytesIO()
    writer = pymupdf.DocumentWriter(io_bytes)
    try:
        more = 1
        while more:
            dev = writer.begin_page(mediabox)
            more, _ = story.place(where)
            story.draw(dev, None)
            writer.end_page()
    finally:
        writer.close()
    return io_bytes.getvalue()


def _upload_raw_pdf_to_drive(access_token, folder_id, filename, pdf_bytes, existing_file_id=None):
    boundary = "===webcast_raw_pdf_boundary==="
    meta_obj = {"name": filename}
    if not existing_file_id:
        meta_obj["parents"] = [folder_id]
    meta = json.dumps(meta_obj, ensure_ascii=False).encode("utf-8")
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8")
        + meta
        + f"\r\n--{boundary}\r\nContent-Type: application/pdf\r\n\r\n".encode("utf-8")
        + pdf_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    if existing_file_id:
        url = f"https://www.googleapis.com/upload/drive/v3/files/{existing_file_id}?uploadType=multipart&fields=id,webViewLink"
        method = "PATCH"
    else:
        url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,webViewLink"
        method = "POST"
    raw = vault_sync._drive_urlopen_read(
        lambda: urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
        ),
        timeout=60,
        max_attempts=4,
    )
    info = json.loads(raw.decode("utf-8"))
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

    vault_tree = vault_sync.ensure_vault_folders(access_token, [stock], api_keys=api_keys, auto_discover_new=False)
    folder_id = vault_tree["stocks"][ticker]["internal"]["id"]

    # 1. 先在内存中生成英文原稿 PDF 并完成左英右中双栏翻译，再按 [译].pdf -> 原稿 PDF 顺序幂等 upsert 上传（防双翻竞态与同名副本）
    raw_pdf_bytes = _build_english_transcript_pdf_bytes(
        f"[{ticker}] {conf_title or base_name} — Verbatim Transcript",
        f"Company: {stock['company']} | Date: {event_date} | Source: {source_url or 'Audio'}",
        transcript_text,
    )
    raw_pdf_name = f"{base_name}.pdf"
    dual_pdf_bytes, summary, bilingual_md = vault_sync.translate_pdf_preserve_layout_side_by_side(
        api_keys, stock, role_label, raw_pdf_name, raw_pdf_bytes, deadline=deadline
    )

    clean_base = re.sub(r"(\[译\]|【译】)+$", "", base_name.strip())
    existing_dual = vault_sync._drive_find_file_by_name(access_token, folder_id, f"{clean_base}[译].pdf")
    existing_dual_id = existing_dual["id"] if existing_dual else None
    if dual_pdf_bytes:
        dual_pdf_link, doc_link = vault_sync.upload_pdf_bytes_to_drive(
            access_token, folder_id, base_name, dual_pdf_bytes, existing_file_id=existing_dual_id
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

    existing_raw = vault_sync._drive_find_file_by_name(access_token, folder_id, raw_pdf_name)
    raw_pdf_link = _upload_raw_pdf_to_drive(
        access_token, folder_id, raw_pdf_name, raw_pdf_bytes,
        existing_file_id=(existing_raw["id"] if existing_raw else None),
    )

    bj_time = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
    v_id = f"WC_{ticker}_{hashlib.sha1(raw_pdf_name.encode('utf-8')).hexdigest()[:12]}"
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

    # 3. 同步研究台提案（若是由研究台队列触发，直接更新原 proposals/{job_id} 并保留 createdAt）
    if job_doc and desk_bridge.is_enabled():
        has_ticker = desk_bridge.has_desk_ticker(ticker)
        desk_doc = desk_bridge.get_doc("tickers", ticker, timeout=8) or {} if has_ticker else {}
        items = [{"action": "add", "target": "sources", "reason": "自动归档 Webcast 双语对照全文 PDF", "fields": {"title": f"{conf_title or base_name}（双语对照逐字稿）", "url": dual_pdf_link}}]
        prop_summary = ""
        try:
            extracted_items, prop_summary = desk_bridge.extract_desk_proposal_items(
                tk=ticker,
                t_doc=desk_doc,
                role_label=role_label,
                fname=f"{conf_title or base_name}（双语对照逐字稿）",
                summary=summary,
                source_text=transcript_text,
                pdf_link=dual_pdf_link,
                raw_link=raw_pdf_link,
                api_keys=api_keys,
                call_gemini_fn=vault_sync.call_gemini_with_rotation,
                bj_today=event_date or bj_time[:10],
                extra_note="这是公司会议/炉边谈话/电话会逐字稿，严格遵守 Rule 16：默认全部算公司口径，主持分析师提问写进 focus，不单独记投行行。此外请严格区分权益权重：若实录提到已对外授权、仅保留少数特许权使用费或低比例分成（如外部大药企合作管线或声明止步早期的项目），不要新增为主催化剂或高权重标尺，集中提炼本公司核心自研自持资产的催化排期与定量口径。",
            )
            if extracted_items:
                items = extracted_items[:25]
        except Exception as we:
            print(f"[WARN] Webcast proposal extraction fallback to source card: {we}")
        if has_ticker:
            timeline_notes = []
            try:
                timeline_notes = desk_bridge.sync_official_catalyst_timelines_from_text(
                    tk=ticker,
                    source_title=conf_title or base_name,
                    source_date=event_date or bj_time[:10],
                    source_text=transcript_text,
                    source_url=dual_pdf_link,
                    api_keys=api_keys,
                    call_gemini_fn=vault_sync.call_gemini_with_rotation,
                )
            except Exception as te:
                print(f"[WARN] Webcast timeline sync skipped for {ticker}: {te}")
            applied_items, remaining_items, applied_notes = desk_bridge.apply_tier_a_objective_items(
                ticker,
                items,
                is_official_source=True,
                source_label=f"官方文字实录 · {conf_title or base_name}",
                doc_url=dual_pdf_link,
            )
            all_auto_notes = list(timeline_notes) + list(applied_notes)
            desk_bridge.complete_ticker_session(
                ticker, conf_title or base_name, event_date, dual_pdf_link
            )
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            if remaining_items:
                prefix = f"✅ 已自动落库 {len(applied_items) + len(timeline_notes)} 项客观事实；以下 {len(remaining_items)} 项待审核：\n" if (applied_items or timeline_notes) else ""
                extra_payload = {
                    "items": remaining_items,
                    "source": f"Webcast 语音自动转译 · {conf_title or base_name}",
                    "ses": {
                        "conf": conf_title or base_name,
                        "date": event_date,
                        "src": "Webcast 双语对照全文",
                        "surl": dual_pdf_link,
                    },
                }
                if prop_summary or prefix:
                    extra_payload["summary"] = (prefix + str(prop_summary or ""))[:1500]
                _update_job_status(
                    job_doc,
                    "pending",
                    f"已完成双语精译（{len(transcript_text)} 字符），已自动同步 {len(applied_items) + len(timeline_notes)} 项客观事实，剩余 {len(remaining_items)} 项主观判断待核对。",
                    extra=extra_payload,
                )
            else:
                extra_payload = {
                    "items": applied_items,
                    "doneAt": now_iso,
                    "source": f"Webcast 语音自动转译 · {conf_title or base_name}",
                    "ses": {
                        "conf": conf_title or base_name,
                        "date": event_date,
                        "src": "Webcast 双语对照全文",
                        "surl": dual_pdf_link,
                    },
                    "summary": (f"✅ 已全自动落库：{ '；'.join(all_auto_notes) }\n" + str(prop_summary or ""))[:1500],
                }
                _update_job_status(
                    job_doc,
                    "applied",
                    f"已完成双语精译（{len(transcript_text)} 字符），全部客观事实已自动同步至研究台。",
                    extra=extra_payload,
                )
        else:
            desk_bridge.notify_competitor_webcast(
                ticker, stock.get("company", ticker), conf_title or base_name, summary, dual_pdf_link
            )
            _update_job_status(
                job_doc,
                "applied",
                f"已完成语音转写与左英右中全文精译（{len(transcript_text)} 字符），已归档 Google Drive 并通知关联竞品标的。",
                extra={
                    "items": items,
                    "doneAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "source": f"Webcast 语音自动转译 · {conf_title or base_name}",
                },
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
        raw_ext = os.path.splitext(fname)[1].lower()
        safe_ext = raw_ext if re.match(r"^\.[a-z0-9]{1,8}$", raw_ext) else ".bin"
        in_path = os.path.join(tmpdir, f"input_media{safe_ext}")
        with open(in_path, "wb") as f:
            f.write(audio_bytes)
        chunks = _slice_audio_to_m4a_chunks(in_path, tmpdir, segment_seconds=600)
        transcript_text = transcribe_audio_chunks(chunks, stock, desk_doc, api_keys, deadline=deadline)
        if not transcript_text or len(transcript_text) < 100:
            raise RuntimeError("音频转写结果为空或过短")
        return finalize_transcript_to_vault_and_desk(
            access_token, config, stock, base_name, base_name, event_date,
            fmeta.get("webViewLink", ""), transcript_text, send_pushplus_fn=send_pushplus_fn, deadline=deadline
        )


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


def _parse_english_date(text):
    m = re.search(
        r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20[23]\d)\b",
        str(text or ""),
        re.I,
    )
    if not m:
        m2 = re.search(r"\b(20[23]\d)-([01]\d)-([0-3]\d)\b", str(text or ""))
        return m2.group(0) if m2 else ""
    mon_map = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }
    mon = mon_map.get(m.group(1)[:3].lower())
    if not mon:
        return ""
    try:
        dt = datetime.date(int(m.group(3)), mon, int(m.group(2)))
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


def _build_auto_job_id(sym, event_date, conf_title):
    key = f"{str(sym).upper().strip()}|{str(event_date).strip()}|{re.sub(r'[^a-z0-9]+', '', str(conf_title).lower())[:36]}"
    return f"wc_auto_{str(sym).lower().strip()}_{hashlib.sha1(key.encode('utf-8')).hexdigest()[:10]}"


def _find_existing_webcast_job(all_props, sym, conf_title, event_date, webcast_url=""):
    sym_up = str(sym or "").upper().strip()
    norm_t = re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", str(conf_title or "").lower())
    norm_u = str(webcast_url or "").split("#")[0].strip().lower()
    for pid, doc in (all_props or {}).items():
        if str(doc.get("sym") or "").upper().strip() != sym_up:
            continue
        st = doc.get("status") or ""
        if st == "dismissed":
            continue
        doc_u = str(doc.get("webcastUrl") or "").split("#")[0].strip().lower()
        if norm_u and doc_u and norm_u == doc_u:
            return pid, doc
        doc_t = re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", str(doc.get("confTitle") or "").lower())
        if doc.get("eventDate") == event_date and norm_t and doc_t and (norm_t[:16] in doc_t or doc_t[:16] in norm_t):
            return pid, doc
    return None, None


def auto_register_conference_from_event(ev, facts, api_key=""):
    """
    通道 A：当实时监测捕获到官方参会/电话会预告（新闻稿/IR 邮件）时，
    自动抽取所有会议日期、开始时间及直播/重播链接，预约写入 Firestore `proposals`（status='scheduled_webcast'）。
    """
    if not desk_bridge.is_enabled() or not ev or not ev.get("is_official"):
        return 0
    stock = ev.get("stock") or {}
    sym = str(stock.get("ticker") or "").upper().strip()
    if not sym:
        return 0
    title_en = str(ev.get("title") or "")
    cat = str((facts or {}).get("category") or "")
    body_en = str(ev.get("body_en") or ev.get("raw_text") or "")
    body_cn = str((facts or {}).get("body_cn") or "")
    if not (CONF_ANNOUNCE_PAT.search(title_en) or cat == "事项预告" or CONF_ANNOUNCE_PAT.search(body_en[:1200])):
        return 0
    # 过滤纯财报预览快讯
    if re.search(r"(?i)\bearnings\s+preview\b", title_en):
        return 0

    found_urls = [u for u in re.findall(r'https?://[^\s"\'<>]+', body_en) if WEBCAST_HOST_PAT.search(u)]
    keys = vault_sync.parse_api_keys(api_key) if api_key else []
    sessions = []
    if keys:
        prompt = f"""请从下面 {sym} 官方参会/电话会预告中提取所有演讲、炉边谈话或电话会场次（可能 1-3 场）。
要求：
1. 返回 JSON 对象：{{"sessions": [{{"conf_title": "会议英文全称", "event_date": "YYYY-MM-DD", "start_utc": "YYYY-MM-DDTHH:MM:SSZ", "webcast_url": ""}}]}}。
2. 若原文给出了东部时间（如 8:00 AM EST / 2:30 PM ET），请换算为标准 UTC 时间 `start_utc`（EST=+5h，EDT=+4h）；若仅写了日期未写具体时间，统一将 `start_utc` 设为当日美东 16:30（即 `YYYY-MM-DDT21:30:00Z`）。
3. 若原文中直接附带了 webcast 链接，填入 `webcast_url`，否则留空 `""`。
4. 已知原文中出现的媒体链接：{json.dumps(found_urls[:5])}。

【标题】：{title_en}
【正文】：
{(body_en or body_cn)[:6000]}"""
        try:
            raw_json, _ = vault_sync.call_gemini_with_rotation(keys, prompt, expect_json=True, deep_thinking=False)
            if raw_json:
                sessions = (json.loads(raw_json) or {}).get("sessions") or []
        except Exception as e:
            print(f"[WARN] Conference session extraction failed for {sym}: {e}")

    if not sessions:
        fallback_dt = _parse_english_date(title_en + " " + body_en) or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        sessions = [{
            "conf_title": title_en[:120],
            "event_date": fallback_dt,
            "start_utc": f"{fallback_dt}T21:30:00Z",
            "webcast_url": found_urls[0] if found_urls else "",
        }]

    try:
        all_props = desk_bridge.list_collection("proposals", timeout=8)
    except Exception:
        all_props = {}

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    created = 0
    for ses in sessions[:4]:
        conf_title = str(ses.get("conf_title") or title_en).strip()[:150]
        event_date = str(ses.get("event_date") or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", event_date):
            continue
        start_dt = _parse_iso_utc(ses.get("start_utc")) or _parse_iso_utc(f"{event_date}T21:30:00Z")
        after_dt = start_dt + datetime.timedelta(minutes=75)
        wurl = str(ses.get("webcast_url") or "").strip()
        if wurl and _is_generic_ir_listing_url(wurl):
            wurl = ""
        if not wurl and len(found_urls) == 1:
            wurl = found_urls[0]

        ex_pid, _ = _find_existing_webcast_job(all_props, sym, conf_title, event_date, wurl)
        if ex_pid:
            continue

        pid = _build_auto_job_id(sym, event_date, conf_title)
        if pid in all_props:
            continue

        ready_now = bool(wurl and now_utc >= after_dt)
        doc = {
            "sym": sym,
            "status": "queued_webcast" if ready_now else "scheduled_webcast",
            "webcastUrl": wurl,
            "confTitle": conf_title,
            "eventDate": event_date,
            "scheduledAfterUtc": after_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "irUrl": str(stock.get("ir_url") or ""),
            "announcementUrl": str(ev.get("url") or ""),
            "autoDiscovered": True,
            "retryCount": 0,
            "source": f"官网/公告自动预约 · {conf_title}",
            "summary": (
                "会后重播窗口已到，即将自动抓流转写…"
                if ready_now
                else f"已自动监测到参会预告，将在 {after_dt.strftime('%Y-%m-%d %H:%M')} UTC（约会后 75 分钟）自动前往官网获取 Webcast 链接并转译。"
            ),
            "items": [],
            "createdAt": now_utc.isoformat(),
        }
        desk_bridge.patch_doc("proposals", pid, doc, timeout=8)
        all_props[pid] = doc
        desk_bridge.upsert_ticker_session(
            sym,
            conf_title,
            event_date,
            url=wurl or str(ev.get("url") or ""),
            ann_date=now_utc.strftime("%Y-%m-%d"),
            status="自动预约中",
            note="已由云端监测自动预约，会后自动抓流转译",
        )
        created += 1
        print(f"[INFO] Auto-scheduled Webcast [{doc['status']}] for {sym}: {conf_title} ({event_date})")
    return created


def _discover_ir_webcasts_with_playwright(ir_url, extra_urls=None, max_wait=25):
    """使用无头 Chromium 访问公司官网 IR Events & Presentations 页或指定公告页，提取外部 Webcast 链接及标题/日期。"""
    if not ir_url and not extra_urls:
        return []
    _ensure_playwright_chromium()
    from playwright.sync_api import sync_playwright

    base_ref = ir_url or (extra_urls[0] if extra_urls else "")
    parsed = urllib.parse.urlparse(base_ref)
    base = f"{parsed.scheme or 'https'}://{parsed.netloc}" if parsed.netloc else ""
    found = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        end_t = time.time() + max_wait
        try:
            ctx = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
            page = ctx.new_page()
            visited = set()
            candidates = []
            for eu in (extra_urls or []):
                u_clean = str(eu or "").strip()
                if u_clean.startswith("http") and u_clean not in candidates:
                    candidates.append(u_clean)
            if ir_url and any(k in ir_url.lower() for k in ("event", "present", "webcast")) and ir_url not in candidates:
                candidates.append(ir_url)
            if base:
                candidates.extend([
                    base,
                    f"{base}/news-events/events",
                    f"{base}/events",
                    f"{base}/events-and-presentations",
                    f"{base}/news-events/events-presentations",
                    f"{base}/news-and-events/events",
                    f"{base}/news-and-events/events-and-presentations",
                    f"{base}/events/default.aspx",
                    f"{base}/events-and-presentations/default.aspx",
                ])

            # 先访问首页/IR页，动态发现真实的 Events & Presentations 导航链接
            if base and time.time() < end_t:
                try:
                    page.goto(base, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1500)
                    if not CAPTCHA_PAT.search(page.content()):
                        nav_hrefs = page.evaluate("""() => {
                            return [...document.querySelectorAll('a[href]')]
                                .filter(a => /event|present|webcast/i.test((a.innerText||'') + ' ' + (a.getAttribute('href')||'')))
                                .map(a => a.href)
                                .filter(u => /^https?:/i.test(u) && !/email-alert|ical|mailto/i.test(u));
                        }""")
                        for nh in reversed(nav_hrefs[:6]):
                            if nh.startswith(base) and nh not in candidates:
                                candidates.insert(len(extra_urls or []), nh)
                except Exception:
                    pass

            detail_pages = []
            for target in candidates[:6]:
                if time.time() >= end_t:
                    break
                if target in visited:
                    continue
                visited.add(target)
                try:
                    page.goto(target, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1800)
                    if CAPTCHA_PAT.search(page.content()):
                        print(f"[INFO] CAPTCHA detected on IR page {target}, skipping safely.")
                        break
                    items = page.evaluate("""() => {
                        const out = [];
                        document.querySelectorAll('a[href]').forEach(a => {
                            const href = a.href || '';
                            const text = (a.innerText || '').trim();
                            const container = a.closest('article, li, tr, .event-item, .views-row, .module_item, div') || a.parentElement;
                            const ctxText = (container ? container.innerText : text).replace(/\\s+/g, ' ').trim().slice(0, 320);
                            out.push({href, text, ctxText});
                        });
                        return out;
                    }""")
                    page_hits = []
                    for it in items:
                        href = it.get("href") or ""
                        if WEBCAST_HOST_PAT.search(href) or STREAM_EXT_PAT.search(href):
                            page_hits.append({
                                "url": href,
                                "linkText": it.get("text") or "",
                                "context": it.get("ctxText") or "",
                                "date": _parse_english_date(it.get("ctxText") or ""),
                            })
                        elif base and href.startswith(base) and href not in visited and href not in detail_pages:
                            if re.search(r"(/event-details/|/events/[^/]+|-webcast-|/news-release-details/.*webcast)", href, re.I):
                                detail_pages.append(href)
                    if page_hits:
                        found.extend(page_hits)
                        break
                except Exception:
                    continue

            # 若列表页仅放了事件详情子页，跟进打开最多 4 个子页提取外部 Webcast 链接
            if not found and detail_pages:
                for dp in detail_pages[:4]:
                    if time.time() >= end_t:
                        break
                    if dp in visited:
                        continue
                    visited.add(dp)
                    try:
                        page.goto(dp, wait_until="domcontentloaded", timeout=18000)
                        page.wait_for_timeout(1400)
                        if CAPTCHA_PAT.search(page.content()):
                            break
                        items = page.evaluate("""() => {
                            const out = [];
                            document.querySelectorAll('a[href]').forEach(a => {
                                const href = a.href || '';
                                const text = (a.innerText || '').trim();
                                const container = a.closest('article, li, tr, .event-item, .views-row, .module_item, div') || a.parentElement;
                                const ctxText = (container ? container.innerText : text).replace(/\\s+/g, ' ').trim().slice(0, 320);
                                out.push({href, text, ctxText});
                            });
                            return out;
                        }""")
                        for it in items:
                            href = it.get("href") or ""
                            if WEBCAST_HOST_PAT.search(href) or STREAM_EXT_PAT.search(href):
                                found.append({
                                    "url": href,
                                    "linkText": it.get("text") or "",
                                    "context": it.get("ctxText") or "",
                                    "date": _parse_english_date(it.get("ctxText") or ""),
                                })
                    except Exception:
                        continue
        finally:
            try:
                browser.close()
            except Exception:
                pass

    dedup = []
    seen = set()
    for it in found:
        if it["url"] not in seen:
            seen.add(it["url"])
            dedup.append(it)
    return dedup


def promote_and_sweep_ir_webcasts(portfolio, all_props, deadline=None, access_token=None, config=None, send_pushplus_fn=None):
    """
    通道 B：
    1. 将已到会后时间窗的 `scheduled_webcast` 自动从官网 IR 抓取真实播放链接并晋升为 `queued_webcast`；
    2. 每 6 小时轮巡一次持仓官网 Events & Presentations 页，兜底发现未发公告但直接在官网挂出的近期会议。
    """
    if not desk_bridge.is_enabled():
        return 0
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    portfolio_map = {str(s["ticker"]).upper(): s for s in portfolio}
    promoted = 0
    drive_files_cache = None

    def _get_drive_files_map():
        nonlocal drive_files_cache
        if drive_files_cache is None:
            try:
                import stockanalysis_transcripts
                drive_files_cache = stockanalysis_transcripts.collect_drive_filenames_by_ticker(
                    access_token, list(portfolio_map.values())
                )
            except Exception:
                drive_files_cache = {}
        return drive_files_cache

    # 1. 到点预约单定向取链与晋升
    for pid, doc in list(all_props.items()):
        if deadline and deadline - time.time() < 260:
            break
        if doc.get("status") != "scheduled_webcast":
            continue
        after_dt = _parse_iso_utc(doc.get("scheduledAfterUtc")) or now_utc
        if now_utc < after_dt:
            continue

        sym = str(doc.get("sym") or "").upper().strip()
        wurl = str(doc.get("webcastUrl") or "").strip()
        if wurl and _is_generic_ir_listing_url(wurl):
            wurl = ""
        conf_title = str(doc.get("confTitle") or "").strip()
        event_date = str(doc.get("eventDate") or "").strip()
        retries = int(doc.get("retryCount") or 0)
        stock = portfolio_map.get(sym) or {}
        ir_url = str(doc.get("irUrl") or stock.get("ir_url") or "").strip()

        # 0. 若云盘中已存在该场会议实录/纪要，直接跳过不再抓流或重复爬取
        if access_token and stock:
            try:
                import stockanalysis_transcripts
                dfiles = _get_drive_files_map().get(sym, set())
                if stockanalysis_transcripts.is_transcript_covered_by_drive(event_date, conf_title, "", dfiles, ticker=sym):
                    note_msg = f"云盘已存在该场会议实录/纪要，跳过自动抓流与重复爬取（{now_utc.strftime('%Y-%m-%d')}）"
                    payload = {k: v for k, v in doc.items() if k != "id"}
                    payload["status"] = "dismissed"
                    payload["doneAt"] = now_utc.isoformat()
                    payload["summary"] = note_msg
                    desk_bridge.patch_doc("proposals", pid, payload, timeout=8)
                    desk_bridge.complete_ticker_session(sym, conf_title, event_date, "", summary_note=note_msg)
                    doc.update(payload)
                    print(f"[INFO] Skipped scheduled_webcast for {sym} ({event_date}): already covered in Google Drive.")
                    continue
            except Exception as dce:
                print(f"[WARN] Drive coverage pre-check failed for {sym}: {dce}")

        # 1. 无论是否已有 wurl，只要是自动预约的会议一律优先检索 StockAnalysis 免费文字实录（仅查最近 60 天）
        if access_token and config and stock:
            try:
                import stockanalysis_transcripts
                sa_hit = stockanalysis_transcripts.find_matching_transcript(sym, event_date, conf_title, max_age_days=60)
                if sa_hit:
                    job_obj = {"id": pid, **doc}
                    sa_res = stockanalysis_transcripts.process_single_transcript(
                        access_token=access_token,
                        config=config,
                        stock=stock,
                        item=sa_hit,
                        send_pushplus_fn=send_pushplus_fn,
                        send_push=bool(send_pushplus_fn),
                        job_doc=job_obj,
                        deadline=deadline,
                    )
                    if sa_res.get("ok"):
                        doc.update(job_obj)
                        promoted += 1
                        print(f"[INFO] Resolved scheduled_webcast via StockAnalysis for {sym}: {sa_hit.get('detailSlug')}")
                        continue
            except Exception as sae:
                print(f"[WARN] StockAnalysis pre-check failed for {sym}: {sae}")

        if not wurl and (ir_url or doc.get("announcementUrl")):
            extra_u = [doc.get("announcementUrl")] if doc.get("announcementUrl") else []
            try:
                ir_hits = _discover_ir_webcasts_with_playwright(ir_url, extra_urls=extra_u)
                # 优先按日期匹配，其次按中英文会议关键词匹配（严禁盲配无关场次）
                best_url = ""
                kw_tokens = [
                    w.lower() for w in re.findall(r"[A-Za-z0-9]{2,}", conf_title)
                    if w.lower() not in ("global", "healthcare", "conference", "annual", "investor", "2025", "2026", "2027")
                ]
                if any(cn in conf_title for cn in ("财报", "业绩", "季报", "年报")):
                    kw_tokens.extend(["earnings", "financial", "results", "quarter", "fiscal"])
                if any(cn in conf_title for cn in ("摩根士丹利",)):
                    kw_tokens.extend(["morgan", "stanley"])
                for h in ir_hits:
                    if event_date and h.get("date") == event_date:
                        best_url = h["url"]
                        break
                    ctx_low = ((h.get("context") or "") + " " + (h.get("linkText") or "")).lower()
                    if kw_tokens and any(k in ctx_low for k in kw_tokens):
                        best_url = h["url"]
                        break
                wurl = best_url
            except Exception as e:
                print(f"[WARN] IR webcast discovery failed for {sym}: {e}")

        payload = {k: v for k, v in doc.items() if k != "id"}
        ev_dt_obj = _parse_iso_utc(f"{event_date}T00:00:00Z") if re.match(r"^\d{4}-\d{2}-\d{2}$", event_date) else None
        is_future_event = bool(ev_dt_obj and now_utc < ev_dt_obj + datetime.timedelta(hours=18))
        is_stale_past = bool(ev_dt_obj and (now_utc - ev_dt_obj).total_seconds() > 3 * 86400)
        if wurl:
            payload["webcastUrl"] = wurl
            payload["status"] = "queued_webcast"
            payload["summary"] = "已自动从官网捕获 Webcast 链接，正在排队抓流转写…"
            desk_bridge.patch_doc("proposals", pid, payload, timeout=8)
            doc.update(payload)
            promoted += 1
            print(f"[INFO] Promoted scheduled_webcast -> queued_webcast for {sym}: {wurl}")
        elif doc.get("autoDiscovered") and not is_future_event and (is_stale_past or retries >= 5):
            today_str = now_utc.strftime("%Y-%m-%d")
            note_msg = f"云端巡检官网 IR 确认未提供公开音频回放链接（{today_str} 自动归档）"
            payload["status"] = "dismissed"
            payload["doneAt"] = now_utc.isoformat()
            payload["summary"] = note_msg
            desk_bridge.patch_doc("proposals", pid, payload, timeout=8)
            desk_bridge.complete_ticker_session(sym, conf_title, event_date, "", summary_note=note_msg)
            doc.update(payload)
        elif retries < 5:
            next_dt = now_utc + datetime.timedelta(hours=3)
            payload["retryCount"] = retries + 1
            payload["scheduledAfterUtc"] = next_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            payload["summary"] = f"官网暂未放出重播链接，将于 {next_dt.strftime('%m-%d %H:%M')} UTC 自动重试（第 {retries + 1}/5 次）…"
            desk_bridge.patch_doc("proposals", pid, payload, timeout=8)
            doc.update(payload)
        else:
            payload["status"] = "webcast_error"
            payload["summary"] = f"会后多次巡检均未在官网检测到可用 Webcast 链接，可手动粘贴链接重试或拖入 Google Drive「{sym}/01_公司内部官方口径」。"
            desk_bridge.patch_doc("proposals", pid, payload, timeout=8)
            doc.update(payload)

    # 2. 每 6 小时全持仓官网 Events & Presentations 兜底轮巡（仅在周期剩余时间 >= 420s 时执行）
    if deadline and deadline - time.time() < 420:
        return promoted

    try:
        watcher = desk_bridge.get_doc("macro", "webcast_watcher", timeout=6) or {}
    except Exception:
        watcher = {}

    last_sweep = _parse_iso_utc(watcher.get("updatedAt"))
    if last_sweep and (now_utc - last_sweep).total_seconds() < 6 * 3600:
        return promoted

    # 对持仓去重（保留首次出现的 ir_url）
    uniq_stocks = []
    seen_sym = set()
    for s in portfolio:
        tk = str(s.get("ticker") or "").upper().strip()
        if tk and tk not in seen_sym and s.get("ir_url") and tk != "GENSCI":
            seen_sym.add(tk)
            uniq_stocks.append(s)

    if not uniq_stocks:
        return promoted

    cursor = int(watcher.get("cursor") or 0) % len(uniq_stocks)
    seen_urls = set(watcher.get("seenUrls") or [])
    batch = [uniq_stocks[(cursor + i) % len(uniq_stocks)] for i in range(min(3, len(uniq_stocks)))]
    min_date = (now_utc - datetime.timedelta(days=10)).strftime("%Y-%m-%d")
    max_date = (now_utc + datetime.timedelta(days=30)).strftime("%Y-%m-%d")

    for s in batch:
        if deadline and deadline - time.time() < 350:
            break
        sym = str(s["ticker"]).upper()
        try:
            hits = _discover_ir_webcasts_with_playwright(s["ir_url"])
            for h in hits[:4]:
                u = h["url"]
                dt_str = h.get("date") or ""
                if u in seen_urls:
                    continue
                if dt_str and (dt_str < min_date or dt_str > max_date):
                    seen_urls.add(u)
                    continue
                if not dt_str:
                    continue
                seen_urls.add(u)
                conf_title = (h.get("context") or f"{sym} Webcast")[:110]
                ex_pid, _ = _find_existing_webcast_job(all_props, sym, conf_title, dt_str, u)
                if ex_pid:
                    continue
                pid = _build_auto_job_id(sym, dt_str, conf_title)
                if pid in all_props:
                    continue
                start_dt = _parse_iso_utc(f"{dt_str}T21:30:00Z")
                after_dt = start_dt + datetime.timedelta(minutes=75)
                ready_now = now_utc >= after_dt
                doc = {
                    "sym": sym,
                    "status": "queued_webcast" if ready_now else "scheduled_webcast",
                    "webcastUrl": u,
                    "confTitle": conf_title,
                    "eventDate": dt_str,
                    "scheduledAfterUtc": after_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "irUrl": s["ir_url"],
                    "autoDiscovered": True,
                    "retryCount": 0,
                    "source": f"官网 Events 巡检发现 · {conf_title[:60]}",
                    "summary": (
                        "官网发现近期会议重播链接，即将自动转写…"
                        if ready_now
                        else f"官网巡检发现预告，将在 {after_dt.strftime('%Y-%m-%d %H:%M')} UTC 自动转写。"
                    ),
                    "items": [],
                    "createdAt": now_utc.isoformat(),
                }
                desk_bridge.patch_doc("proposals", pid, doc, timeout=8)
                all_props[pid] = doc
                desk_bridge.upsert_ticker_session(
                    sym,
                    conf_title,
                    dt_str,
                    url=u,
                    ann_date=now_utc.strftime("%Y-%m-%d"),
                    status="自动预约中",
                    note="官网 Events 巡检发现，已排入云端自动抓流转译",
                )
                promoted += 1
        except Exception as e:
            print(f"[WARN] IR periodic sweep failed for {sym}: {e}")

    new_watcher = {
        "updatedAt": now_utc.isoformat(),
        "cursor": (cursor + len(batch)) % len(uniq_stocks),
        "seenUrls": list(seen_urls)[-400:],
    }
    try:
        desk_bridge.patch_doc("macro", "webcast_watcher", new_watcher, timeout=8)
    except Exception as e:
        print(f"[WARN] Failed saving macro/webcast_watcher: {e}")

    return promoted


def process_queued_desk_webcasts(access_token, config, portfolio, send_pushplus_fn=None, deadline=None):
    """入口 A：巡检官网预约单晋升 + 轮询研究台 Firestore proposals 中 status=='queued_webcast' 的队列任务。"""
    if not desk_bridge.is_enabled():
        return 0
    if deadline and deadline - time.time() < 270:
        return 0

    try:
        all_props = desk_bridge.query_proposals_by_status(
            ["queued_webcast", "scheduled_webcast", "transcribing", "pending", "applied"], timeout=10
        )
    except Exception as e:
        print(f"[WARN] Failed listing webcast queue: {e}")
        return 0

    # 回收因 Actions 16 分钟强杀或线程中断卡死在 transcribing 超过 25 分钟的僵尸任务
    now_utc_wc = datetime.datetime.now(datetime.timezone.utc)
    for pid, pdoc in list(all_props.items()):
        if pdoc.get("status") != "transcribing":
            continue
        started_dt = _parse_iso_utc(pdoc.get("transcribingStartedAt") or pdoc.get("createdAt"))
        if not started_dt or (now_utc_wc - started_dt).total_seconds() < 25 * 60:
            continue
        retries = int(pdoc.get("retryCount") or 0) + 1
        new_status = "queued_webcast" if retries < 3 else "webcast_error"
        pdoc["id"] = pid
        _update_job_status(
            pdoc,
            new_status,
            "上次转写因超时中断，已自动重新排队…" if new_status == "queued_webcast" else "多次转写超时失败，请保存音频拖入 Google Drive 文件夹兜底。",
            extra={"retryCount": retries},
        )
        print(f"[INFO] Recovered stale transcribing webcast {pid} -> {new_status} (retry {retries})")

    try:
        promote_and_sweep_ir_webcasts(
            portfolio,
            all_props,
            deadline=deadline,
            access_token=access_token,
            config=config,
            send_pushplus_fn=send_pushplus_fn,
        )
    except Exception as pe:
        print(f"[WARN] promote_and_sweep_ir_webcasts skipped: {pe}")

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

        # 0. 云盘已有覆盖检查（防止直入 queued_webcast 或点击重试时重复抓流）
        try:
            import stockanalysis_transcripts
            dfiles = stockanalysis_transcripts.collect_drive_filenames_by_ticker(access_token, [stock]).get(sym, set())
            if stockanalysis_transcripts.is_transcript_covered_by_drive(event_date, conf_title, "", dfiles, ticker=sym):
                note_msg = f"云盘已存在该场会议实录/纪要，跳过音频抓流（{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')}）"
                _update_job_status(
                    job,
                    "dismissed",
                    note_msg,
                    extra={"doneAt": datetime.datetime.now(datetime.timezone.utc).isoformat()},
                )
                desk_bridge.complete_ticker_session(sym, conf_title, event_date, "", summary_note=note_msg)
                print(f"[INFO] Skipped queued_webcast for {sym} ({event_date}): already covered in Google Drive.")
                continue
        except Exception as dce:
            print(f"[WARN] Drive coverage check before queued_webcast failed for {sym}: {dce}")

        # 1. StockAnalysis 优先检查（无论是否已有 webcastUrl 或用户手动重试，一律先查免费官方文字实录）
        try:
            import stockanalysis_transcripts
            sa_hit = stockanalysis_transcripts.find_matching_transcript(sym, event_date, conf_title, max_age_days=60)
            if sa_hit:
                sa_res = stockanalysis_transcripts.process_single_transcript(
                    access_token=access_token,
                    config=config,
                    stock=stock,
                    item=sa_hit,
                    send_pushplus_fn=send_pushplus_fn,
                    send_push=bool(send_pushplus_fn),
                    job_doc=job,
                    deadline=deadline,
                )
                if sa_res.get("ok"):
                    processed += 1
                    print(f"[INFO] Resolved queued_webcast via StockAnalysis for {sym}: {sa_hit.get('detailSlug')}")
                    continue
        except Exception as sae:
            print(f"[WARN] StockAnalysis pre-check before queued_webcast failed for {sym}: {sae}")

        print(f"[INFO] Starting webcast transcription job {job['id']} for {sym}: {url}")
        _update_job_status(
            job,
            "transcribing",
            "正在打开播放器并抓取音频流…",
            extra={"transcribingStartedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()},
        )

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
                transcript_text = transcribe_audio_chunks(chunks, stock, desk_doc, api_keys, deadline=deadline)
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
            retries = int(job.get("retryCount") or 0)
            if job.get("autoDiscovered") and retries < 5:
                next_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3)
                _update_job_status(
                    job,
                    "scheduled_webcast",
                    f"重播流暂未开放（{str(e)[:120]}），将于 {next_dt.strftime('%m-%d %H:%M')} UTC 自动重试（第 {retries + 1}/5 次）…",
                    extra={"retryCount": retries + 1, "scheduledAfterUtc": next_dt.strftime("%Y-%m-%dT%H:%M:%SZ")},
                )
            else:
                _update_job_status(
                    job,
                    "webcast_error",
                    f"自动抓流或转写失败：{str(e)[:280]}。可将音频保存后拖入 Google Drive「{sym}/01_公司内部官方口径」兜底转译。",
                )

    return processed
