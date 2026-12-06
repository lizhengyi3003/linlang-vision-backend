import asyncio
import unittest

from backend.gateway import RequestBudgetMiddleware


class RequestBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def invoke(self, chunks, headers=(), limit=10):
        called, output, received = [], [], []
        queue = asyncio.Queue()
        for index, chunk in enumerate(chunks):
            queue.put_nowait({"type": "http.request", "body": chunk, "more_body": index < len(chunks)-1})

        async def downstream(scope, receive, send):
            called.append(True)
            while True:
                message = await receive()
                received.append(message["body"])
                if not message["more_body"]:
                    break
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        await RequestBudgetMiddleware(downstream, limit=limit)(
            {"type": "http", "method": "POST", "headers": headers}, queue.get, self._sender(output))
        return called, output[0]["status"], b"".join(received)

    def _sender(self, output):
        async def send(value):
            output.append(value)
        return send

    async def test_exact_limit_is_replayed_once(self):
        called, status, body = await self.invoke([b"123", b"4567890"])
        self.assertEqual((called, status, body), ([True], 204, b"1234567890"))

    async def test_chunked_or_lying_length_cannot_commit_overrun(self):
        for headers in ((), ((b"content-length", b"1"),)):
            called, status, _ = await self.invoke([b"1234567890", b"1"], headers)
            self.assertEqual((called, status), ([], 413))

    async def test_declared_overrun_never_calls_route(self):
        called, status, _ = await self.invoke([], ((b"content-length", b"11"),))
        self.assertEqual((called, status), ([], 413))


if __name__ == "__main__":
    unittest.main()
