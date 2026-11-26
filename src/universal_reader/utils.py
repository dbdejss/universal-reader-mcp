"""URL parsing, share-text cleanup, and platform detection utilities."""

from __future__ import annotations

import re
from urllib.parse import urlparse

URL_REGEX = re.compile(r"https?://[^\s<>\"'\]\)]+", re.IGNORECASE)

# Domains strongly associated with video content.
VIDEO_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "bilibili.com",
    "b23.tv",
    "douyin.com",
    "iesdouyin.com",
    "tiktok.com",
    "kuaishou.com",
    "ixigua.com",
    "vimeo.com",
    "twitch.tv",
    "dailymotion.com",
)


def extract_url(text: str) -> str:
    """Extract the first HTTP(S) URL from raw input or mobile app share text.

    Handles copy-pasted Douyin / Xiaohongshu / Bilibili share strings such as:
    '1.58 复制打开抖音，看看【xxx】... https://v.douyin.com/DdI16vHrX_A/ i@c.Nj'
    """
    cleaned = text.strip()
    match = URL_REGEX.search(cleaned)
    if not match:
        raise ValueError(f"未在输入中找到有效的 http/https 链接：{text[:120]}")
    url = match.group(0).rstrip(".,;:!?，。；：！？）》】")
    return url


def is_video_url(url: str) -> bool:
    """Heuristically determine whether a URL points to a video platform."""
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower()

    for domain in VIDEO_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return True

    # Direct video file links
    if any(path.endswith(ext) for ext in (".mp4", ".webm", ".mkv", ".mov", ".m3u8")):
        return True

    return False
