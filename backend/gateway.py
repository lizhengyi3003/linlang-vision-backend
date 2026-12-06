"""Validate the complete request body before any mutating route can commit."""

import asyncio
from tempfile import TemporaryFile

from starlette.responses import JSONResponse


class RequestBudgetMiddleware:
    def __init__(self, app, limit=64 * 1024 * 1024, read_timeout=110):
        self.app = app
        self.limit = limit
        self.read_timeout = read_timeout

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH", "DELETE"}:
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        try:
            declared = int(headers.get(b"content-length", b"0"))
            if declared < 0:
                raise ValueError
        except ValueError:
            return await JSONResponse({"code": "INVALID_CONTENT_LENGTH", "detail": "请求长度无效"}, 400)(scope, receive, send)
        if declared > self.limit:
            return await self.too_large(scope, receive, send)
        # Disk staging avoids a second 64 MiB in RAM and prevents a late overrun
        # from arriving after a route has already changed the database/files.
        with TemporaryFile() as staged:
            size = 0
            try:
                async with asyncio.timeout(self.read_timeout):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        size += len(chunk)
                        if size > self.limit:
                            return await self.too_large(scope, receive, send)
                        if chunk:
                            await asyncio.to_thread(staged.write, chunk)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                return await JSONResponse({"code": "UPLOAD_TIMEOUT", "detail": "请求接收超时，请先核对结果再重试"}, 408)(scope, receive, send)
            await asyncio.to_thread(staged.seek, 0)
            remaining = size
            delivered = False

            async def replay():
                nonlocal remaining, delivered
                if delivered:
                    return await receive()
                chunk = await asyncio.to_thread(staged.read, min(65536, remaining))
                remaining -= len(chunk)
                delivered = remaining == 0
                return {"type": "http.request", "body": chunk, "more_body": not delivered}

            await self.app(scope, replay, send)

    async def too_large(self, scope, receive, send):
        return await JSONResponse({"code": "REQUEST_TOO_LARGE", "detail": "单次请求不得超过 64 MiB（含上传封装）"}, 413)(scope, receive, send)
