"""Video content extractor with Enhanced Multimodal (Vision + Audio) Mode.

Primary path (Enhanced Mode):
  yt-dlp lightweight MP4 download -> Gemini Files API native video understanding
  (sees every frame, on-screen UI/text, AND listens to speech simultaneously).

Fallback path (when GEMINI_API_KEY is not configured or video is too large):
  1. Official/auto subtitles via yt-dlp (or local faster-whisper ASR if installed)
  2. Scene-change keyframes via ffmpeg (optional OpenAI-compatible VLM description
     if VLM_API_KEY is configured, otherwise returns local image paths).
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from universal_reader.config import Settings, get_settings
from universal_reader.utils import extract_url


def _get_ffmpeg_exe() -> str | None:
    """Locate system ffmpeg, or fall back to bundled imageio-ffmpeg binary."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _yt_dlp_base_cmd(settings: Settings) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-warnings"]
    ffmpeg_exe = _get_ffmpeg_exe()
    if ffmpeg_exe:
        cmd.extend(["--ffmpeg-location", ffmpeg_exe])
    if settings.cookies_file and Path(settings.cookies_file).exists():
        cmd.extend(["--cookies", settings.cookies_file])
    return cmd


def _run_cmd(cmd: list[str], timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _fetch_metadata(url: str, settings: Settings) -> dict[str, Any]:
    cmd = _yt_dlp_base_cmd(settings) + ["--dump-json", "--skip-download", url]
    proc = _run_cmd(cmd, timeout=60)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"yt-dlp 解析视频元数据失败：{err[:500]}\n"
            "提示：若是抖音/小红书等需要登录态的链接，请在 .env 中配置 COOKIES_FILE 指向浏览器导出的 cookies.txt。"
        )
    # yt-dlp may output multiple JSON lines; take the first valid object
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise RuntimeError("yt-dlp 未返回有效的 JSON 元数据。")


def _format_duration(seconds: int | float | None) -> str:
    if not seconds:
        return "未知"
    total = int(seconds)
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _download_video_mp4(url: str, out_dir: Path, settings: Settings) -> Path:
    """Download a reasonably sized MP4 suitable for multimodal video understanding."""
    out_tpl = str(out_dir / "video.%(ext)s")
    fmt = (
        "best[ext=mp4][height<=720]/"
        "bestvideo[ext=mp4][height<=720]+bestaudio[ext=m4a]/"
        "best[height<=720]/best"
    )
    cmd = _yt_dlp_base_cmd(settings) + [
        "-f",
        fmt,
        "--merge-output-format",
        "mp4",
        "-o",
        out_tpl,
        url,
    ]
    proc = _run_cmd(cmd, timeout=240)
    if proc.returncode != 0:
        raise RuntimeError(f"下载视频失败：{(proc.stderr or proc.stdout)[:500]}")

    candidates = sorted(out_dir.glob("video.*"))
    if not candidates:
        raise RuntimeError("视频下载完成但未找到输出文件。")

    video_path = candidates[0]
    size_mb = video_path.stat().st_size / (1024 * 1024)
    if size_mb > settings.max_video_size_mb:
        raise RuntimeError(
            f"视频体积 ({size_mb:.1f} MB) 超过上限 MAX_VIDEO_SIZE_MB={settings.max_video_size_mb} MB。"
        )
    return video_path


def _extract_audio_mp3(video_path: Path, out_dir: Path) -> Path | None:
    """Extract compact mono MP3 audio track from video for fast long-video analysis."""
    ffmpeg_exe = _get_ffmpeg_exe()
    if not ffmpeg_exe:
        return None
    audio_path = out_dir / "audio.mp3"
    cmd = [
        ffmpeg_exe,
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "48k",
        "-ac",
        "1",
        str(audio_path),
    ]
    proc = _run_cmd(cmd, timeout=90)
    if proc.returncode == 0 and audio_path.exists() and audio_path.stat().st_size > 1024:
        return audio_path
    return None


def _analyze_long_video_with_gemini(
    video_path: Path,
    meta: dict[str, Any],
    focus: str,
    settings: Settings,
    out_dir: Path,
) -> str:
    """Fast path for >5min videos: full MP3 audio + scene keyframes -> single Gemini call (<45s total)."""
    from google import genai
    from google.genai import types

    audio_path = _extract_audio_mp3(video_path, out_dir)
    frames = _extract_keyframes(video_path, str(meta.get("id") or "long"), settings, max_frames=8)
    if not audio_path:
        # Fallback to full video upload if audio extraction failed
        return _analyze_with_gemini(video_path, meta, focus, settings)

    client = genai.Client(api_key=settings.gemini_api_key)
    audio_bytes = audio_path.read_bytes()
    uploaded_audio = None
    try:
        if len(audio_bytes) <= 15 * 1024 * 1024:
            audio_part: Any = types.Part.from_bytes(data=audio_bytes, mime_type="audio/mp3")
        else:
            uploaded_audio = client.files.upload(file=str(audio_path))
            deadline = time.time() + 60
            while getattr(uploaded_audio, "state", None) and str(uploaded_audio.state.name) == "PROCESSING":
                if time.time() > deadline:
                    raise TimeoutError("Gemini 音频处理超时。")
                time.sleep(1)
                uploaded_audio = client.files.get(name=uploaded_audio.name)
            audio_part = uploaded_audio

        title = meta.get("title") or ""
        uploader = meta.get("uploader") or meta.get("channel") or ""
        focus_block = f"\n用户特别关注的问题：{focus}\n" if focus.strip() else ""
        prompt = f"""请结合这段长视频的**完整音频**以及附带的 **{len(frames)} 张场景关键帧截图**，提炼高密度、结构化的中文核心摘要（控制在 1200 字以内）。

视频基础信息：
- 标题：{title}
- 作者：{uploader}
{focus_block}
请按以下结构输出：
1. **一句话核心总结**
2. **核心要点 / 分章节详解**（按时间顺序 `[MM:SS]` 列出每个核心主题/功能/步骤，并结合画面截图中的文字或界面细节说明）
3. **关键结论与注意事项**
"""
        parts: list[Any] = [audio_part]
        for fp in frames:
            parts.append(types.Part.from_bytes(data=fp.read_bytes(), mime_type="image/jpeg"))
        parts.append(prompt)

        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=parts,
        )
        return (response.text or "").strip()
    finally:
        if uploaded_audio is not None:
            try:
                client.files.delete(name=uploaded_audio.name)
            except Exception:
                pass


def _analyze_with_gemini(
    video_path: Path,
    meta: dict[str, Any],
    focus: str,
    settings: Settings,
) -> str:
    """Upload MP4 to Gemini Files API and perform native vision+audio understanding."""
    from google import genai

    client = genai.Client(api_key=settings.gemini_api_key)
    uploaded = client.files.upload(file=str(video_path))
    try:
        # Wait for Gemini backend video processing to complete
        deadline = time.time() + 180
        while getattr(uploaded, "state", None) and str(uploaded.state.name) == "PROCESSING":
            if time.time() > deadline:
                raise TimeoutError("Gemini 视频处理超时（超过 180 秒）。")
            time.sleep(1)
            uploaded = client.files.get(name=uploaded.name)

        if getattr(uploaded, "state", None) and str(uploaded.state.name) == "FAILED":
            raise RuntimeError("Gemini 视频文件处理失败。")

        title = meta.get("title") or ""
        uploader = meta.get("uploader") or meta.get("channel") or ""
        desc = (meta.get("description") or "")[:800]

        focus_block = f"\n用户特别关注的问题：{focus}\n" if focus.strip() else ""
        prompt = f"""请仔细观看这段视频的完整画面、屏幕文字/界面操作，并完整收听其中的语音口播，输出一份详尽、准确的中文结构化解析。

视频基础信息：
- 标题：{title}
- 作者：{uploader}
- 简介：{desc}
{focus_block}
请按以下结构输出（不要遗漏画面里的按钮名称、菜单路径、参数设置等关键细节）：
1. **一句话核心总结**
2. **关键内容 / 分步操作指南**（如为教程/演示视频，请结合画面操作与口播，按步骤精确写出点击位置、菜单文字、设置项；并标注对应时间戳 `[MM:SS]`）
3. **口播与屏幕文字整理**（按时间顺序整理主要讲述内容及屏幕上出现的重要文字/要点）
4. **注意事项与补充细节**（如有避坑提示、前提条件或界面差异）
"""
        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=[uploaded, prompt],
        )
        return (response.text or "").strip()
    finally:
        try:
            client.files.delete(name=uploaded.name)
        except Exception:
            pass


def _clean_vtt_or_srt(raw: str) -> str:
    """Strip VTT/SRT timestamps, tags, and duplicate consecutive lines."""
    lines: list[str] = []
    seen_last = ""
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            continue
        if re.match(r"^\d+$", s):
            continue
        if "-->" in s:
            continue
        s = re.sub(r"<[^>]+>", "", s).strip()
        if s and s != seen_last:
            lines.append(s)
            seen_last = s
    return "\n".join(lines)


def _extract_subtitles(url: str, out_dir: Path, settings: Settings) -> str:
    cmd = _yt_dlp_base_cmd(settings) + [
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        "zh-Hans,zh-CN,zh,en.*",
        "--sub-format",
        "vtt/srt/best",
        "-o",
        str(out_dir / "sub.%(ext)s"),
        url,
    ]
    _run_cmd(cmd, timeout=60)
    for ext in ("*.vtt", "*.srt"):
        files = sorted(out_dir.glob(ext))
        if files:
            raw = files[0].read_text(encoding="utf-8", errors="replace")
            cleaned = _clean_vtt_or_srt(raw)
            if cleaned:
                return cleaned
    return ""


def _extract_keyframes(video_path: Path, video_id: str, settings: Settings, max_frames: int = 8) -> list[Path]:
    """Use ffmpeg scene detection (with periodic fallback) to save keyframes."""
    ffmpeg_exe = _get_ffmpeg_exe()
    if not ffmpeg_exe:
        return []

    target_dir = settings.keyframes_dir / re.sub(r"[^a-zA-Z0-9_-]", "_", video_id or "video")
    target_dir.mkdir(parents=True, exist_ok=True)
    for old in target_dir.glob("frame_*.jpg"):
        old.unlink(missing_ok=True)

    # First try scene-change detection
    cmd = [
        ffmpeg_exe,
        "-y",
        "-i",
        str(video_path),
        "-vf",
        "select='gt(scene,0.3)',scale='min(1280,iw)':-1",
        "-vsync",
        "vfr",
        "-frames:v",
        str(max_frames),
        str(target_dir / "frame_%02d.jpg"),
    ]
    _run_cmd(cmd, timeout=120)
    frames = sorted(target_dir.glob("frame_*.jpg"))

    # If scene detection yielded too few frames, sample evenly at 1 frame / 5s
    if len(frames) < 2:
        cmd_fb = [
            ffmpeg_exe,
            "-y",
            "-i",
            str(video_path),
            "-vf",
            "fps=1/5,scale='min(1280,iw)':-1",
            "-frames:v",
            str(max_frames),
            str(target_dir / "frame_%02d.jpg"),
        ]
        _run_cmd(cmd_fb, timeout=120)
        frames = sorted(target_dir.glob("frame_*.jpg"))

    return frames


def _describe_frames_with_vlm(frames: list[Path], focus: str, settings: Settings) -> str:
    """Optional OpenAI-compatible VLM analysis of extracted keyframes."""
    if not (settings.vlm_api_key and settings.vlm_model and frames):
        return ""

    from openai import OpenAI

    client = OpenAI(
        api_key=settings.vlm_api_key,
        base_url=settings.vlm_base_url or None,
    )
    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "以下是一段视频按时间顺序抽取的关键帧截图。"
                "请识别每一张画面中的屏幕文字、操作界面、按钮路径和核心变化，整理成清晰的中文说明。"
                + (f"重点关注：{focus}" if focus.strip() else "")
            ),
        }
    ]
    for fp in frames[:8]:
        b64 = base64.b64encode(fp.read_bytes()).decode("ascii")
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            }
        )

    resp = client.chat.completions.create(
        model=settings.vlm_model,
        messages=[{"role": "user", "content": content}],
    )
    return (resp.choices[0].message.content or "").strip()


def _transcribe_local_whisper(video_path: Path) -> str:
    """Optional local ASR fallback if faster-whisper is installed."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return ""

    model = WhisperModel("small", device="auto", compute_type="int8")
    segments, _ = model.transcribe(str(video_path), language="zh")
    lines = [f"[{int(seg.start // 60):02d}:{int(seg.start % 60):02d}] {seg.text.strip()}" for seg in segments]
    return "\n".join(lines)


def _compress_video_for_gemini(
    video_path: Path,
    out_dir: Path,
    duration: float | None,
) -> Path:
    """Compress large/long videos (e.g. >18MB or >3min) to 480p@2fps for fast upload & Gemini processing."""
    size_mb = video_path.stat().st_size / (1024 * 1024)
    if size_mb <= 18 and (not duration or duration <= 180):
        return video_path

    ffmpeg_exe = _get_ffmpeg_exe()
    if not ffmpeg_exe:
        return video_path

    vf = "fps=1,scale='min(640,iw)':-2" if (duration and duration > 300) else "fps=2,scale='min(854,iw)':-2"
    compressed = out_dir / "video_compact.mp4"
    cmd = [
        ffmpeg_exe,
        "-y",
        "-i",
        str(video_path),
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "30",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-ac",
        "1",
        "-movflags",
        "+faststart",
        str(compressed),
    ]
    proc = _run_cmd(cmd, timeout=180)
    if proc.returncode == 0 and compressed.exists() and compressed.stat().st_size > 10240:
        if compressed.stat().st_size < video_path.stat().st_size:
            return compressed
    return video_path


def _is_bilibili_url(url: str) -> bool:
    lower = url.lower()
    return "bilibili.com" in lower or "b23.tv" in lower


def _download_bilibili_via_api(
    url: str,
    out_dir: Path,
    settings: Settings,
) -> tuple[dict[str, Any], Path]:
    """Lightweight Bilibili API fallback (no browser needed; bypasses overseas IP 412)."""
    import httpx

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.bilibili.com/",
    }

    target_url = url
    if "b23.tv" in url.lower():
        r0 = httpx.get(url, headers=headers, follow_redirects=False, timeout=15.0)
        target_url = r0.headers.get("location") or str(r0.url)

    m = re.search(r"(BV[0-9A-Za-z]+)", target_url)
    if not m:
        raise RuntimeError(f"未能从 B站链接中提取 BV 号：{target_url}")
    bvid = m.group(1)

    cookies: dict[str, str] = {}
    try:
        spi = httpx.get("https://api.bilibili.com/x/frontend/finger/spi", headers=headers, timeout=10.0).json()
        d = spi.get("data") or {}
        if d.get("b_3"):
            cookies["buvid3"] = d["b_3"]
        if d.get("b_4"):
            cookies["buvid4"] = d["b_4"]
    except Exception:
        pass

    view_resp = httpx.get(
        f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
        headers=headers,
        cookies=cookies,
        timeout=15.0,
    ).json()
    if view_resp.get("code") != 0 or not view_resp.get("data"):
        raise RuntimeError(f"B站视频信息接口返回异常：{view_resp.get('message')}")

    view = view_resp["data"]
    cid = view["cid"]
    play_resp = httpx.get(
        f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&qn=32&fnval=1&platform=html5",
        headers=headers,
        cookies=cookies,
        timeout=15.0,
    ).json()
    durl_list = (play_resp.get("data") or {}).get("durl") or []
    if not durl_list:
        raise RuntimeError(f"B站播放地址接口未返回视频流：{play_resp.get('message')}")

    vurl = durl_list[0]["url"]
    video_path = out_dir / "video.mp4"
    with httpx.Client(headers=headers, cookies=cookies, follow_redirects=True, timeout=120.0) as client:
        with client.stream("GET", vurl) as resp:
            resp.raise_for_status()
            total_bytes = 0
            limit_bytes = settings.max_video_size_mb * 1024 * 1024
            with open(video_path, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    total_bytes += len(chunk)
                    if total_bytes > limit_bytes:
                        raise RuntimeError(
                            f"视频体积超过上限 MAX_VIDEO_SIZE_MB={settings.max_video_size_mb} MB。"
                        )
                    f.write(chunk)

    meta: dict[str, Any] = {
        "id": bvid,
        "title": view.get("title") or bvid,
        "uploader": (view.get("owner") or {}).get("name") or "未知UP主",
        "duration": view.get("duration"),
        "description": view.get("desc") or "",
    }
    return meta, video_path


def _load_netscape_cookies_for_playwright(cookies_file: str) -> list[dict[str, Any]]:
    """Parse Netscape cookies.txt into Playwright cookie dicts."""
    path = Path(cookies_file)
    if not cookies_file or not path.exists():
        return []
    cookies: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _, cpath, secure, expires, name, value = parts[:7]
        cookie: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": cpath or "/",
            "secure": secure.upper() == "TRUE",
        }
        try:
            exp_ts = int(float(expires))
            if exp_ts > 0:
                cookie["expires"] = exp_ts
        except ValueError:
            pass
        cookies.append(cookie)
    return cookies


def _download_via_playwright(
    url: str,
    out_dir: Path,
    settings: Settings,
) -> tuple[dict[str, Any], Path]:
    """Fallback extractor using Playwright (system Edge/Chrome/Chromium) for Douyin & JS-gated pages."""
    from playwright.sync_api import sync_playwright
    import httpx

    pw_cookies = _load_netscape_cookies_for_playwright(settings.cookies_file)
    launch_kwargs: dict[str, Any] = {"headless": True}
    # Prefer system Edge/Chrome on Windows so users don't need `playwright install`
    for ch in ("msedge", "chrome", None):
        try:
            with sync_playwright() as p:
                kw = dict(launch_kwargs)
                if ch:
                    kw["channel"] = ch
                browser = p.chromium.launch(**kw)
                ctx = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    )
                )
                if pw_cookies:
                    ctx.add_cookies(pw_cookies)
                page = ctx.new_page()
                detail_json: dict[str, Any] = {}
                media_candidates: list[str] = []

                def on_resp(resp: Any) -> None:
                    u = resp.url
                    ct = (resp.headers or {}).get("content-type", "")
                    if (
                        ("video/" in ct or "douyinvod" in u)
                        and "uuu_265.mp4" not in u
                        and "media-audio" not in u
                    ):
                        media_candidates.append(u)
                    if "aweme/v1/web/aweme/detail" in u or "video/detail" in u:
                        try:
                            detail_json.update(resp.json())
                        except Exception:
                            pass

                page.on("response", on_resp)
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                # Poll briefly until video stream & detail API are captured (saves wait time)
                for _ in range(12):
                    page.wait_for_timeout(500)
                    has_video = bool(media_candidates) or bool(
                        page.eval_on_selector_all(
                            "video, video source",
                            "els => els.map(e => e.src || e.currentSrc).filter(u => u && !u.includes('uuu_265.mp4'))",
                        )
                    )
                    if has_video and detail_json:
                        break

                page_title = (page.title() or "").strip()
                final_url = page.url
                video_srcs = page.eval_on_selector_all(
                    "video, video source",
                    "els => els.map(e => e.src || e.currentSrc).filter(Boolean)",
                )
                cookies = {c["name"]: c["value"] for c in ctx.cookies()}
                browser.close()
                break
        except Exception:
            if ch is None:
                raise
            continue

    # Merge DOM video tags + intercepted media URLs (filter out blob:, placeholders & audio-only DASH streams)
    all_urls: list[str] = []
    for u in list(video_srcs) + media_candidates:
        if (
            u
            and u.startswith(("http://", "https://"))
            and "uuu_265.mp4" not in u
            and "media-audio" not in u
            and u not in all_urls
        ):
            all_urls.append(u)

    if not all_urls:
        raise RuntimeError(
            "浏览器渲染后仍未获取到视频播放流（可能触发了登录墙或滑块验证）。"
            "请在 .env 中配置 COOKIES_FILE 后重试。"
        )

    aweme = detail_json.get("aweme_detail") or {}
    title = aweme.get("desc") or page_title or "未知标题"
    author = (aweme.get("author") or {}).get("nickname") or "未知作者"
    dur_ms = (aweme.get("video") or {}).get("duration") or 0
    vid = str(aweme.get("aweme_id") or final_url.rstrip("/").split("/")[-1].split("?")[0] or "video")

    meta: dict[str, Any] = {
        "id": vid,
        "title": title,
        "uploader": author,
        "duration": (dur_ms / 1000.0) if dur_ms else None,
        "description": aweme.get("desc") or "",
    }

    video_path = out_dir / "video.mp4"
    dl_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": final_url,
    }

    last_err: Exception | None = None
    with httpx.Client(headers=dl_headers, cookies=cookies, follow_redirects=True, timeout=120.0) as client:
        for vurl in all_urls:
            try:
                with client.stream("GET", vurl) as resp:
                    resp.raise_for_status()
                    with open(video_path, "wb") as f:
                        total_bytes = 0
                        limit_bytes = settings.max_video_size_mb * 1024 * 1024
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            total_bytes += len(chunk)
                            if total_bytes > limit_bytes:
                                raise RuntimeError(
                                    f"视频体积超过上限 MAX_VIDEO_SIZE_MB={settings.max_video_size_mb} MB。"
                                )
                            f.write(chunk)
                if video_path.exists() and video_path.stat().st_size > 10240:
                    return meta, video_path
            except Exception as exc:
                last_err = exc
                continue

    raise RuntimeError(f"视频直链下载失败：{last_err}")


# 这些平台的网页端有较强的风控，yt-dlp 基本拿不到；配置了浏览器桥接时直接走桥接，省去十几秒无效等待
_BRIDGE_PREFERRED_HOSTS = (
    "douyin.com",
    "iesdouyin.com",
    "xiaohongshu.com",
    "xhslink.com",
    "kuaishou.com",
    "ixigua.com",
)


def _bridge_preferred(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _BRIDGE_PREFERRED_HOSTS)


def _download_via_bridge(
    url: str,
    out_dir: Path,
    settings: Settings,
) -> tuple[dict[str, Any], Path]:
    """通过本机浏览器桥接服务 + Chrome 扩展，在用户自己的浏览器中获取视频。"""
    import httpx

    if not settings.bridge_token:
        raise RuntimeError("未配置 BRIDGE_TOKEN，浏览器桥接未启用")

    base = settings.bridge_url
    headers = {"Authorization": f"Bearer {settings.bridge_token}"}
    # trust_env=False：避免系统代理把本机请求转发出去
    with httpx.Client(timeout=settings.bridge_timeout + 30, trust_env=False) as client:
        try:
            resp = client.post(
                f"{base}/api/fetch",
                json={"url": url, "timeout": settings.bridge_timeout},
                headers=headers,
            )
        except httpx.ConnectError as exc:
            raise RuntimeError(
                f"无法连接浏览器桥接服务 {base}（请先运行 `python -m universal_reader.bridge.server`）"
            ) from exc

        if resp.status_code != 200:
            try:
                detail = resp.json().get("error", resp.text)
            except Exception:
                detail = resp.text
            raise RuntimeError(f"浏览器桥接失败（HTTP {resp.status_code}）：{detail}")

        data = resp.json()
        video_path = out_dir / "video.mp4"
        with client.stream("GET", f"{base}{data['download_url']}", headers=headers) as file_resp:
            file_resp.raise_for_status()
            with open(video_path, "wb") as f:
                for chunk in file_resp.iter_bytes(chunk_size=65536):
                    f.write(chunk)

    raw_meta = data.get("meta") or {}
    title = (raw_meta.get("title") or "").strip()
    description = (raw_meta.get("description") or "").strip()
    uploader = (raw_meta.get("uploader") or "").strip()

    # 作者兜底：抖音页面描述形如「…… - 作者名于20261115发布在抖音，……」
    if not uploader and description:
        m = re.search(r" - (.+?)于\d{8}发布在抖音", description)
        if m:
            uploader = m.group(1).strip()
    # 标题去掉末尾的话题标签，保持简洁
    clean_title = re.sub(r"\s*#\S+", "", title).strip()

    meta: dict[str, Any] = {
        "id": raw_meta.get("id") or "video",
        "title": clean_title or title or "未知标题",
        "uploader": uploader or "未知作者",
        "duration": raw_meta.get("duration") or _probe_duration(video_path),
        "description": description,
    }
    return meta, video_path


def _probe_duration(video_path: Path) -> float | None:
    """用 ffmpeg 读取视频文件时长（浏览器后台标签页未加载 metadata 时的兜底）。"""
    ffmpeg = _get_ffmpeg_exe()
    if not ffmpeg:
        return None
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(video_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except Exception:
        return None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
    if not m:
        return None
    h, mi, s = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(s)


def _fallback_download(
    url: str,
    tmp_dir: Path,
    settings: Settings,
    ytdlp_err: Exception,
    bridge_err: Exception | None,
) -> tuple[dict[str, Any], Path]:
    """yt-dlp 失败后的兜底链：B站 API → 浏览器桥接 → Playwright 无头浏览器。"""
    # 1) Bilibili API fallback (lightweight, bypasses overseas IP 412 without a browser)
    if _is_bilibili_url(url):
        try:
            return _download_bilibili_via_api(url, tmp_dir, settings)
        except Exception as bili_err:
            raise RuntimeError(
                f"B站视频解析失败：\n- yt-dlp: {ytdlp_err}\n- B站API兜底: {bili_err}"
            ) from bili_err

    errors = [f"- yt-dlp: {ytdlp_err}"]
    # 2) 浏览器桥接（若前面没试过）
    if settings.bridge_token and bridge_err is None:
        try:
            return _download_via_bridge(url, tmp_dir, settings)
        except Exception as exc:
            bridge_err = exc
    if bridge_err is not None:
        errors.append(f"- 浏览器桥接: {bridge_err}")

    # 3) Automatic Playwright fallback for Douyin or cookie-gated pages
    try:
        return _download_via_playwright(url, tmp_dir, settings)
    except Exception as pw_err:
        errors.append(f"- 无头浏览器兜底: {pw_err}")
        raise RuntimeError("视频解析失败：\n" + "\n".join(errors)) from pw_err


def read_video_content(url_or_text: str, focus: str = "") -> str:
    """Read and understand a video URL (Douyin, Bilibili, YouTube, etc.)."""
    url = extract_url(url_or_text)
    settings = get_settings()

    with tempfile.TemporaryDirectory(prefix="universal_reader_") as tmp:
        tmp_dir = Path(tmp)
        pw_video_path: Path | None = None
        bridge_err: Exception | None = None

        # 0) 强风控平台 + 已配置桥接：优先用用户自己的浏览器获取
        if settings.bridge_token and _bridge_preferred(url):
            try:
                meta, pw_video_path = _download_via_bridge(url, tmp_dir, settings)
            except Exception as exc:
                bridge_err = exc

        if pw_video_path is None:
            try:
                meta = _fetch_metadata(url, settings)
            except Exception as ytdlp_err:
                meta, pw_video_path = _fallback_download(url, tmp_dir, settings, ytdlp_err, bridge_err)

        title = meta.get("title") or "未知标题"
        uploader = meta.get("uploader") or meta.get("channel") or "未知作者"
        duration = _format_duration(meta.get("duration"))
        video_id = str(meta.get("id") or "video")
        description = (meta.get("description") or "").strip()

        header = [
            f"# {title}",
            "",
            f"- **来源链接**: {url}",
            f"- **作者/UP主**: {uploader}",
            f"- **时长**: {duration}",
        ]

        # 1. Primary path: Enhanced Multimodal Video Mode (Gemini native video / fast long-video mode)
        if settings.gemini_api_key:
            try:
                video_path = pw_video_path or _download_video_mp4(url, tmp_dir, settings)
                dur = meta.get("duration") or 0
                size_mb = video_path.stat().st_size / (1024 * 1024)
                if (dur and dur > 300) or size_mb > 20:
                    analysis = _analyze_long_video_with_gemini(video_path, meta, focus, settings, tmp_dir)
                    mode_label = f"长视频快速增强模式（完整语音 + 关键帧联合理解：{settings.gemini_model}）"
                else:
                    upload_path = _compress_video_for_gemini(video_path, tmp_dir, dur)
                    analysis = _analyze_with_gemini(upload_path, meta, focus, settings)
                    mode_label = f"增强模式（Gemini 原生音画联合理解：{settings.gemini_model}）"
                header.append(f"- **解析模式**: {mode_label}")
                header.extend(["", "---", "", analysis])
                return "\n".join(header)
            except Exception as gemini_err:
                gemini_note = f"> ⚠️ 增强模式（Gemini 原生视频）执行失败，已自动降级：{gemini_err}"
        else:
            gemini_note = (
                "> 💡 当前未配置 `GEMINI_API_KEY`，已使用基础降级模式。"
                "在 `.env` 中填入 `GEMINI_API_KEY` 即可开启**增强模式（同时看视频画面 + 听语音）**。"
            )

        # 2. Fallback path: Subtitles / local ASR + Keyframes (+ optional VLM)
        sections: list[str] = [gemini_note, ""]
        if description:
            sections.extend(["## 视频简介", "", description[:1500], ""])

        subtitles = "" if pw_video_path else _extract_subtitles(url, tmp_dir, settings)
        frames: list[Path] = []
        vlm_text = ""
        asr_text = ""

        # Download video if we need keyframes or local ASR
        need_media = (not subtitles) or bool(_get_ffmpeg_exe())
        if need_media:
            try:
                video_path = pw_video_path or _download_video_mp4(url, tmp_dir, settings)
                if not subtitles:
                    asr_text = _transcribe_local_whisper(video_path)
                frames = _extract_keyframes(video_path, video_id, settings)
                if frames and settings.vlm_api_key:
                    vlm_text = _describe_frames_with_vlm(frames, focus, settings)
            except Exception as dl_err:
                sections.append(f"> ⚠️ 媒体下载或抽帧失败：{dl_err}\n")

        if subtitles:
            sections.extend(["## 字幕内容", "", subtitles, ""])
        elif asr_text:
            sections.extend(["## 本地语音转写（ASR）", "", asr_text, ""])
        else:
            sections.extend(
                [
                    "## 语音/字幕说明",
                    "",
                    "该视频未提供公开字幕，且当前未配置 `GEMINI_API_KEY` 或本地 `faster-whisper`。",
                    "",
                ]
            )

        if vlm_text:
            sections.extend(["## 画面关键帧视觉解析（VLM）", "", vlm_text, ""])
        elif frames:
            sections.append("## 已抽取关键帧截图（可供客户端 AI 直接读图）")
            sections.append("")
            for fp in frames:
                sections.append(f"- `{fp}`")
            sections.append("")

        header.append("- **解析模式**: 降级模式（元数据 / 字幕 / 关键帧）")
        header.extend(["", "---", ""])
        header.extend(sections)
        return "\n".join(header)
