"""Configuration loader for Universal Reader MCP."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _find_project_root() -> Path:
    """Resolve project root (two levels above src/universal_reader/config.py)."""
    here = Path(__file__).resolve()
    # src/universal_reader/config.py -> project root
    candidate = here.parents[2]
    if (candidate / "pyproject.toml").exists():
        return candidate
    return Path.cwd()


PROJECT_ROOT = _find_project_root()

# Load .env from project root first, then current working directory if present.
load_dotenv(PROJECT_ROOT / ".env", override=False)
load_dotenv(Path.cwd() / ".env", override=False)


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str
    gemini_model: str
    vlm_api_key: str
    vlm_base_url: str
    vlm_model: str
    cookies_file: str
    jina_api_key: str
    max_video_size_mb: int
    keyframes_dir: Path
    # 浏览器桥接（借用用户自己的浏览器获取视频流）
    bridge_url: str = "http://127.0.0.1:8765"
    bridge_token: str = ""
    bridge_timeout: int = 150


def get_settings() -> Settings:
    # Re-load .env dynamically so users can edit .env without always restarting.
    load_dotenv(PROJECT_ROOT / ".env", override=True)

    keyframes_raw = os.getenv("KEYFRAMES_DIR", "").strip()
    keyframes_dir = Path(keyframes_raw) if keyframes_raw else (PROJECT_ROOT / "keyframes")

    try:
        max_size = int(os.getenv("MAX_VIDEO_SIZE_MB", "100").strip() or "100")
    except ValueError:
        max_size = 100

    try:
        bridge_timeout = int(os.getenv("BRIDGE_TIMEOUT", "150").strip() or "150")
    except ValueError:
        bridge_timeout = 150

    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash",
        vlm_api_key=os.getenv("VLM_API_KEY", "").strip(),
        vlm_base_url=os.getenv("VLM_BASE_URL", "").strip(),
        vlm_model=os.getenv("VLM_MODEL", "").strip(),
        cookies_file=os.getenv("COOKIES_FILE", "").strip(),
        jina_api_key=os.getenv("JINA_API_KEY", "").strip(),
        max_video_size_mb=max_size,
        keyframes_dir=keyframes_dir,
        bridge_url=(os.getenv("BRIDGE_URL", "").strip() or "http://127.0.0.1:8765").rstrip("/"),
        bridge_token=os.getenv("BRIDGE_TOKEN", "").strip(),
        bridge_timeout=bridge_timeout,
    )
