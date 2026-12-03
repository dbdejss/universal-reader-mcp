"""Universal Reader 浏览器桥接服务。

职责：
- 维护与 Chrome 扩展之间的 WebSocket 长连接；
- 接收 MCP 进程的视频获取请求（POST /api/fetch），转发给扩展，
  由扩展在用户自己的浏览器中正常打开页面并拿到视频播放流；
- 接收扩展上传的 mp4，供 MCP 进程下载（下载后立即删除，不长期保存）。

设计原则：不伪造签名、不绕过风控；如遇验证码，由用户在可见的浏览器标签页中自行完成。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import logging
import logging.handlers
import os
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from universal_reader.config import PROJECT_ROOT, get_settings

logger = logging.getLogger("universal-reader-bridge")

# 上传后、被 MCP 取走前的文件最长保留时间（秒）
FILE_TTL_SECONDS = 600


@dataclass
class Job:
    job_id: str
    url: str
    created_at: float
    future: asyncio.Future
    file_path: Path | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    progress: str = "queued"


class BridgeState:
    def __init__(self, token: str, cache_dir: Path, max_per_minute: int, max_size_mb: int) -> None:
        self.token = token
        self.cache_dir = cache_dir
        self.max_per_minute = max_per_minute
        self.max_size_mb = max_size_mb
        self.ws: WebSocket | None = None
        self.extension_info: dict[str, Any] = {}
        self.jobs: dict[str, Job] = {}
        self.job_lock = asyncio.Lock()
        self.recent_requests: deque[float] = deque()
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def check_token(self, provided: str) -> bool:
        return bool(provided) and secrets.compare_digest(provided, self.token)

    def allow_request(self) -> bool:
        """简单的滑动窗口频率限制，保持接近真人的使用节奏。"""
        now = time.time()
        while self.recent_requests and now - self.recent_requests[0] > 60:
            self.recent_requests.popleft()
        if len(self.recent_requests) >= self.max_per_minute:
            return False
        self.recent_requests.append(now)
        return True

    def cleanup_expired_files(self) -> None:
        now = time.time()
        for path in self.cache_dir.glob("*.mp4"):
            try:
                if now - path.stat().st_mtime > FILE_TTL_SECONDS:
                    path.unlink(missing_ok=True)
            except OSError:
                pass


def _bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.query_params.get("token", "")


def _unauthorized() -> JSONResponse:
    return JSONResponse({"error": "Unauthorized: invalid bridge token"}, status_code=401)


def build_app(state: BridgeState) -> Starlette:
    async def ws_extension(websocket: WebSocket) -> None:
        if not state.check_token(websocket.query_params.get("token", "")):
            # 先 accept 再用 4401 关闭，扩展端才能收到明确的「令牌错误」而不是笼统的断开
            logger.warning("拒绝扩展连接：BRIDGE_TOKEN 不匹配")
            await websocket.accept()
            await websocket.close(code=4401)
            return
        await websocket.accept()
        old_ws = state.ws
        state.ws = websocket
        if old_ws is not None:
            try:
                await old_ws.close(code=4000)
            except Exception:
                pass
        logger.info("浏览器扩展已连接")
        try:
            while True:
                msg = await websocket.receive_json()
                mtype = msg.get("type")
                if mtype == "hello":
                    state.extension_info = {
                        "version": msg.get("version", ""),
                        "user_agent": msg.get("user_agent", ""),
                        "connected_at": time.time(),
                    }
                elif mtype == "ping":
                    await websocket.send_json({"type": "pong"})
                elif mtype == "job_progress":
                    job = state.jobs.get(str(msg.get("job_id")))
                    if job:
                        job.progress = str(msg.get("message", ""))
                        logger.info("[%s] %s", job.job_id, job.progress)
                elif mtype == "job_error":
                    job = state.jobs.get(str(msg.get("job_id")))
                    if job and not job.future.done():
                        job.future.set_exception(RuntimeError(str(msg.get("error", "扩展端未知错误"))))
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.warning("扩展连接异常: %s", exc)
        finally:
            if state.ws is websocket:
                state.ws = None
                state.extension_info = {}
                logger.info("浏览器扩展已断开")

    async def extension_upload(request: Request) -> JSONResponse:
        if not state.check_token(_bearer_token(request)):
            return _unauthorized()
        job_id = request.path_params["job_id"]
        job = state.jobs.get(job_id)
        if job is None or job.future.done():
            return JSONResponse({"error": "任务不存在或已结束"}, status_code=404)

        meta: dict[str, Any] = {}
        raw_meta = request.headers.get("x-meta", "")
        if raw_meta:
            try:
                meta = json.loads(base64.b64decode(raw_meta).decode("utf-8"))
            except Exception:
                meta = {}

        limit = state.max_size_mb * 1024 * 1024
        file_path = state.cache_dir / f"{job_id}.mp4"
        total = 0
        try:
            with open(file_path, "wb") as f:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > limit:
                        raise ValueError(f"视频体积超过上限 MAX_VIDEO_SIZE_MB={state.max_size_mb} MB")
                    f.write(chunk)
        except Exception as exc:
            file_path.unlink(missing_ok=True)
            if not job.future.done():
                job.future.set_exception(RuntimeError(str(exc)))
            return JSONResponse({"error": str(exc)}, status_code=413)

        if total < 10240:
            file_path.unlink(missing_ok=True)
            err = "扩展上传的视频文件过小，可能不是有效视频"
            if not job.future.done():
                job.future.set_exception(RuntimeError(err))
            return JSONResponse({"error": err}, status_code=422)

        job.file_path = file_path
        job.meta = meta
        if not job.future.done():
            job.future.set_result(True)
        return JSONResponse({"ok": True, "size": total})

    async def api_fetch(request: Request) -> JSONResponse:
        if not state.check_token(_bearer_token(request)):
            return _unauthorized()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "请求体必须是 JSON"}, status_code=400)

        url = str(body.get("url", "")).strip()
        timeout = int(body.get("timeout") or 150)
        if not url.startswith(("http://", "https://")):
            return JSONResponse({"error": "url 无效"}, status_code=400)
        if state.ws is None:
            return JSONResponse(
                {"error": "浏览器扩展未连接：请确认 Chrome 已打开且「Universal Reader 浏览器桥接」扩展已启用并填好令牌"},
                status_code=503,
            )
        if not state.allow_request():
            return JSONResponse(
                {"error": f"请求过于频繁（每分钟最多 {state.max_per_minute} 条），请稍后再试"},
                status_code=429,
            )

        async with state.job_lock:
            if state.ws is None:
                return JSONResponse({"error": "浏览器扩展已断开"}, status_code=503)
            job_id = uuid.uuid4().hex
            job = Job(
                job_id=job_id,
                url=url,
                created_at=time.time(),
                future=asyncio.get_running_loop().create_future(),
            )
            state.jobs[job_id] = job
            try:
                await state.ws.send_json(
                    {
                        "type": "job",
                        "job_id": job_id,
                        "url": url,
                        "timeout_s": timeout,
                        "max_size_mb": state.max_size_mb,
                    }
                )
                await asyncio.wait_for(job.future, timeout=timeout)
            except asyncio.TimeoutError:
                state.jobs.pop(job_id, None)
                return JSONResponse(
                    {"error": f"等待浏览器获取视频超时（{timeout}s），最后状态：{job.progress}"},
                    status_code=504,
                )
            except Exception as exc:
                state.jobs.pop(job_id, None)
                return JSONResponse({"error": str(exc)}, status_code=502)

        size = job.file_path.stat().st_size if job.file_path else 0
        return JSONResponse(
            {
                "job_id": job_id,
                "meta": job.meta,
                "size": size,
                "download_url": f"/api/files/{job_id}",
            }
        )

    async def api_file(request: Request):
        if not state.check_token(_bearer_token(request)):
            return _unauthorized()
        job_id = request.path_params["job_id"]
        job = state.jobs.get(job_id)
        if job is None or job.file_path is None or not job.file_path.exists():
            return JSONResponse({"error": "文件不存在或已被取走"}, status_code=404)

        file_path = job.file_path

        def _cleanup() -> None:
            file_path.unlink(missing_ok=True)
            state.jobs.pop(job_id, None)

        # 取走即删，不在本机长期保存视频
        return FileResponse(file_path, media_type="video/mp4", background=BackgroundTask(_cleanup))

    async def api_status(request: Request) -> JSONResponse:
        if not state.check_token(_bearer_token(request)):
            return _unauthorized()
        return JSONResponse(
            {
                "extension_connected": state.ws is not None,
                "extension": state.extension_info,
                "pending_jobs": len([j for j in state.jobs.values() if not j.future.done()]),
                "max_per_minute": state.max_per_minute,
            }
        )

    async def _cleanup_loop() -> None:
        while True:
            state.cleanup_expired_files()
            now = time.time()
            for jid, job in list(state.jobs.items()):
                if now - job.created_at > FILE_TTL_SECONDS:
                    state.jobs.pop(jid, None)
            await asyncio.sleep(60)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        task = asyncio.create_task(_cleanup_loop())
        try:
            yield
        finally:
            task.cancel()

    routes = [
        WebSocketRoute("/ws/extension", ws_extension),
        Route("/api/extension/upload/{job_id}", extension_upload, methods=["POST"]),
        Route("/api/fetch", api_fetch, methods=["POST"]),
        Route("/api/files/{job_id}", api_file, methods=["GET"]),
        Route("/api/status", api_status, methods=["GET"]),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


def main() -> None:
    parser = argparse.ArgumentParser(description="Universal Reader 浏览器桥接服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    parser.add_argument("--port", type=int, default=0, help="监听端口（默认读取 BRIDGE_URL，否则 8765）")
    parser.add_argument("--log-file", default="", help="日志文件路径（后台无窗口运行时使用）")
    args = parser.parse_args()

    log_kwargs: dict[str, Any] = {"level": logging.INFO, "format": "%(asctime)s [%(levelname)s] %(message)s"}
    if args.log_file:
        log_kwargs["handlers"] = [
            logging.handlers.RotatingFileHandler(args.log_file, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        ]
    logging.basicConfig(**log_kwargs)
    settings = get_settings()
    if not settings.bridge_token:
        raise SystemExit("缺少 BRIDGE_TOKEN：请在 .env 中设置一个随机字符串，并在浏览器扩展设置页填入同一个值。")

    port = args.port
    if not port:
        try:
            port = int(settings.bridge_url.rsplit(":", 1)[-1].split("/")[0])
        except ValueError:
            port = 8765

    max_per_minute = int(os.getenv("BRIDGE_MAX_PER_MINUTE", "6") or "6")
    state = BridgeState(
        token=settings.bridge_token,
        cache_dir=PROJECT_ROOT / "bridge_cache",
        max_per_minute=max_per_minute,
        max_size_mb=settings.max_video_size_mb,
    )
    logger.info("桥接服务启动：http://%s:%s （等待浏览器扩展连接）", args.host, port)
    # log_config=None：不让 uvicorn 覆盖上面的日志配置（pythonw 无窗口时没有 stderr）
    uvicorn.run(build_app(state), host=args.host, port=port, log_level="warning", log_config=None)


if __name__ == "__main__":
    main()
