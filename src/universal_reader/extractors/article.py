"""Web article and post extractor with trafilatura + Jina Reader fallback + Image VLM."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any

import httpx
import trafilatura

from universal_reader.config import Settings, get_settings
from universal_reader.utils import extract_url

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

MIN_CONTENT_LENGTH = 150


@dataclass
class ArticleResult:
    url: str
    title: str
    author: str
    date: str
    content: str
    extractor: str

    def to_markdown(self) -> str:
        lines = [f"# {self.title or '网页内容'}", ""]
        lines.append(f"- **来源链接**: {self.url}")
        if self.author:
            lines.append(f"- **作者**: {self.author}")
        if self.date:
            lines.append(f"- **发布时间**: {self.date}")
        lines.append(f"- **提取方式**: {self.extractor}")
        lines.extend(["", "---", "", self.content.strip()])
        return "\n".join(lines)


def _fetch_via_trafilatura(url: str, timeout: float = 20.0) -> ArticleResult | None:
    try:
        with httpx.Client(
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
            timeout=timeout,
        ) as client:
            resp = client.get(url)
            resp.raise_for_status()
            html = resp.text
            final_url = str(resp.url)
    except Exception:
        return None

    if not html:
        return None

    extracted = trafilatura.extract(
        html,
        url=final_url,
        output_format="markdown",
        include_links=True,
        include_images=True,
        include_tables=True,
        favor_recall=True,
    )
    if not extracted or len(extracted.strip()) < MIN_CONTENT_LENGTH:
        return None

    meta = trafilatura.extract_metadata(html, default_url=final_url)
    return ArticleResult(
        url=final_url,
        title=(meta.title or "") if meta else "",
        author=(meta.author or "") if meta else "",
        date=(meta.date or "") if meta else "",
        content=extracted.strip(),
        extractor="direct (httpx + trafilatura)",
    )


def _fetch_via_jina(url: str, timeout: float = 35.0) -> ArticleResult:
    settings = get_settings()
    jina_url = f"https://r.jina.ai/{url}"
    headers = {
        "Accept": "text/markdown",
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
    }
    if settings.jina_api_key:
        headers["Authorization"] = f"Bearer {settings.jina_api_key}"

    with httpx.Client(headers=headers, follow_redirects=True, timeout=timeout) as client:
        resp = client.get(jina_url)
        resp.raise_for_status()
        text = resp.text.strip()

    title = ""
    for line in text.splitlines()[:10]:
        if line.lower().startswith("title:"):
            title = line.split(":", 1)[1].strip()
            break

    return ArticleResult(
        url=url,
        title=title,
        author="",
        date="",
        content=text,
        extractor="fallback (r.jina.ai)",
    )


IMG_URL_REGEX = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", re.IGNORECASE)
IGNORED_IMG_KEYWORDS = (
    "logo",
    "avatar",
    "qr-logo",
    "qrcode",
    "favicon",
    "icon",
    "fe-platform",
    "rednotelogo",
)


def _is_social_image_post(url: str) -> bool:
    lower = url.lower()
    return any(d in lower for d in ("xhslink.cn", "xiaohongshu.com", "rednote.com"))


def _extract_content_image_urls(markdown_text: str, limit: int = 8) -> list[str]:
    """Extract unique content image URLs from Markdown, filtering UI/avatar icons."""
    seen_keys: set[str] = set()
    urls: list[str] = []
    for raw_url in IMG_URL_REGEX.findall(markdown_text):
        lower = raw_url.lower()
        if any(k in lower for k in IGNORED_IMG_KEYWORDS):
            continue
        # Deduplicate http vs https and query-less path
        norm_key = re.sub(r"^https?://", "", raw_url.split("?")[0])
        if norm_key in seen_keys:
            continue
        seen_keys.add(norm_key)
        urls.append(raw_url)
        if len(urls) >= limit:
            break
    return urls


def _analyze_images_with_vlm(
    img_urls: list[str],
    title: str,
    settings: Settings,
) -> str:
    """Download post images and describe them using Gemini or OpenAI-compatible VLM."""
    if not img_urls:
        return ""
    if not (settings.gemini_api_key or (settings.vlm_api_key and settings.vlm_model)):
        return ""

    downloaded: list[tuple[bytes, str]] = []
    with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=20.0) as client:
        for u in img_urls:
            try:
                r = client.get(u)
                r.raise_for_status()
                ct = (r.headers.get("content-type") or "image/jpeg").split(";")[0].strip()
                if not ct.startswith("image/"):
                    ct = "image/jpeg"
                if len(r.content) > 4096:
                    downloaded.append((r.content, ct))
            except Exception:
                continue

    if not downloaded:
        return ""

    prompt = (
        f"以下是图文帖子《{title or '网络帖子'}》中的 {len(downloaded)} 张配图（按原帖顺序）。\n"
        "请仔细观察每张图片里的真实画面内容、文字标注、穿搭/产品/操作细节，"
        "用中文按图片顺序逐张提炼关键信息，并总结整组配图传递的核心内容。"
    )

    if settings.gemini_api_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=settings.gemini_api_key)
            parts: list[Any] = [prompt]
            for data, mime in downloaded:
                parts.append(types.Part.from_bytes(data=data, mime_type=mime))
            resp = client.models.generate_content(
                model=settings.gemini_model,
                contents=parts,
            )
            return (resp.text or "").strip()
        except Exception:
            pass

    if settings.vlm_api_key and settings.vlm_model:
        from openai import OpenAI

        oai = OpenAI(api_key=settings.vlm_api_key, base_url=settings.vlm_base_url or None)
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for data, mime in downloaded:
            b64 = base64.b64encode(data).decode("ascii")
            content.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
            )
        resp = oai.chat.completions.create(
            model=settings.vlm_model,
            messages=[{"role": "user", "content": content}],
        )
        return (resp.choices[0].message.content or "").strip()

    return ""


def read_article_content(url_or_text: str, force_jina: bool = False) -> str:
    """Extract clean Markdown from an article/post URL or share text."""
    url = extract_url(url_or_text)
    settings = get_settings()

    result: ArticleResult | None = None
    # Social image-heavy posts (e.g., Xiaohongshu) work much better via Jina Reader
    use_jina_first = force_jina or _is_social_image_post(url)

    if not use_jina_first:
        result = _fetch_via_trafilatura(url)

    if result is None:
        try:
            result = _fetch_via_jina(url)
        except Exception as exc:
            if use_jina_first:
                result = _fetch_via_trafilatura(url)
            if result is None:
                raise RuntimeError(
                    f"无法提取该网页内容（直连与 Jina Reader 降级均失败）。\n"
                    f"- URL: {url}\n"
                    f"- 错误信息: {exc}\n"
                    f"- 建议：该站点可能需要登录态或存在强反爬，可稍后重试或复制页面内容。"
                ) from exc

    md = result.to_markdown()
    img_urls = _extract_content_image_urls(result.content, limit=8)
    if img_urls:
        vision_text = _analyze_images_with_vlm(img_urls, result.title, settings)
        if vision_text:
            md += f"\n\n---\n\n## 配图内容视觉解析（共 {len(img_urls)} 张）\n\n{vision_text}"
    return md
