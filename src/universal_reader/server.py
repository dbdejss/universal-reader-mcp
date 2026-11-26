"""Universal Reader MCP Server.

Supports both:
- stdio transport (default, for local Antigravity / Cursor / Claude Code)
- streamable-http transport (optional, for self-hosted remote MCP deployment)
"""

from __future__ import annotations

import argparse
import os
import secrets

import anyio

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x compatibility
    from mcp.server.fastmcp import FastMCP as MCPServer

from universal_reader.config import get_settings
from universal_reader.extractors.article import read_article_content
from universal_reader.extractors.video import read_video_content
from universal_reader.utils import extract_url, is_video_url

mcp = MCPServer(
    "universal-reader",
    instructions=(
        "通用内容读取工具：自动识别并读取网页文章、社区帖子以及在线视频（抖音/B站/YouTube等）。"
        "视频支持多模态增强模式（同时理解视频画面、屏幕文字操作与语音口播）。"
    ),
)


@mcp.tool()
async def read_url(url_or_share_text: str, focus: str = "") -> str:
    """自动识别并读取任意文章/帖子/视频链接（支持直接粘贴抖音、小红书等带口令的分享文本）。

    Args:
        url_or_share_text: 完整 URL 或包含链接的分享文案。
        focus: 可选，用户特别关注的问题或想重点提取的信息。
    """
    try:
        url = extract_url(url_or_share_text)
        if is_video_url(url):
            return await anyio.to_thread.run_sync(read_video_content, url, focus)
        return await anyio.to_thread.run_sync(read_article_content, url)
    except Exception as exc:
        return f"❌ 读取失败：{exc}"


@mcp.tool()
async def read_article(url_or_share_text: str, force_jina: bool = False) -> str:
    """读取网页文章、技术文档、博客或社区帖子正文，返回干净的 Markdown。

    Args:
        url_or_share_text: 文章 URL 或分享文本。
        force_jina: 若为 True，直接通过 r.jina.ai 渲染提取（适合重度 JS 动态页面）。
    """
    try:
        return await anyio.to_thread.run_sync(read_article_content, url_or_share_text, force_jina)
    except Exception as exc:
        return f"❌ 读取文章失败：{exc}"


@mcp.tool()
async def read_video(url_or_share_text: str, focus: str = "") -> str:
    """读取在线视频（抖音/B站/YouTube/TikTok等）的完整音画内容。

    配置 GEMINI_API_KEY 时自动启用增强模式（同时看视频画面、界面操作与听语音口播）；
    未配置时自动降级为字幕/本地ASR + 关键帧截图。

    Args:
        url_or_share_text: 视频 URL 或带口令的分享文案。
        focus: 可选，希望重点关注的画面细节或问题。
    """
    try:
        return await anyio.to_thread.run_sync(read_video_content, url_or_share_text, focus)
    except Exception as exc:
        return f"❌ 读取视频失败：{exc}"


class _BearerAuthMiddleware:
    """Lightweight ASGI middleware enforcing MCP_AUTH_TOKEN for remote HTTP mode."""

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        auth_val = headers.get(b"authorization", b"").decode("utf-8", errors="ignore")
        bearer = auth_val[7:].strip() if auth_val.lower().startswith("bearer ") else ""

        query = scope.get("query_string", b"").decode("utf-8", errors="ignore")
        query_token = ""
        for part in query.split("&"):
            if part.startswith("token="):
                query_token = part.split("=", 1)[1]
                break

        provided = bearer or query_token
        if not provided or not secrets.compare_digest(provided, self.token):
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"error":"Unauthorized: valid Bearer token required"}',
                }
            )
            return

        await self.app(scope, receive, send)


def main() -> None:
    parser = argparse.ArgumentParser(description="Universal Reader MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host for streamable-http transport (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for streamable-http transport (default: 8000)",
    )
    args = parser.parse_args()

    if args.transport == "streamable-http":
        import uvicorn

        get_settings()
        token = os.getenv("MCP_AUTH_TOKEN", "").strip()
        try:
            from mcp.server.transport_security import TransportSecuritySettings

            app = mcp.streamable_http_app(
                transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)
            )
        except TypeError:
            app = mcp.streamable_http_app()
        if token:
            app = _BearerAuthMiddleware(app, token)
        uvicorn.run(app, host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
