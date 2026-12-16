"""Versioned, bidirectional NDJSON RPC. stdout is reserved for the wire."""
import asyncio
import json
import queue
import sys
import threading
import uuid

from .errors import AppError

VERSION = 2
MAX_FRAME = 16 * 1024 * 1024


class Peer:
    def __init__(self):
        self.pending = {}
        self.tasks = set()
        self.closed = False
        self.outgoing = queue.Queue(maxsize=128)
        self.handler = None

    async def send(self, message):
        if self.closed:
            raise AppError("桌面连接已关闭", "DISCONNECTED")
        frame = (json.dumps({"v": VERSION, **message}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(frame) > MAX_FRAME:
            raise AppError("通信消息超过大小限制", "FRAME_TOO_LARGE")
        while True:
            try:
                self.outgoing.put_nowait(frame)
                return
            except queue.Full:
                if self.closed:
                    raise AppError("桌面连接已关闭", "DISCONNECTED")
                await asyncio.sleep(.01)

    async def request(self, method, params=None, timeout=30):
        request_id = "py:" + str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.send({"type": "request", "id": request_id, "method": method, "params": params or {}})
            if timeout:
                async with asyncio.timeout(timeout):
                    return await future
            return await future
        finally:
            self.pending.pop(request_id, None)

    async def event(self, event, **payload):
        await self.send({"type": "event", "event": event, **payload})

    async def dispatch(self, message):
        if message.get("v") != VERSION:
            raise AppError("通信协议版本不匹配", "PROTOCOL_VERSION")
        kind = message.get("type")
        if kind == "response":
            future = self.pending.get(message.get("id"))
            if future and not future.done():
                error = message.get("error")
                if error:
                    future.set_exception(AppError(error.get("message", "桌面操作失败"), error.get("code", "HOST_ERROR"), error.get("data")))
                else:
                    future.set_result(message.get("result"))
        elif kind == "request" and isinstance(message.get("id"), str) and isinstance(message.get("method"), str):
            task = asyncio.create_task(self._respond(message))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        else:
            raise AppError("无效通信消息", "PROTOCOL_ERROR")

    async def _respond(self, message):
        try:
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise AppError("参数必须为对象", "INVALID_PARAMS")
            result = await self.handler(message["method"], params)
            await self.send({"type": "response", "id": message["id"], "result": result})
        except asyncio.CancelledError:
            if not self.closed:
                await self.send({"type": "response", "id": message["id"], "error": {"code": "CANCELLED", "message": "操作已停止"}})
        except Exception as error:
            public = error if isinstance(error, AppError) else AppError("后端操作失败，请检查配置或本机文件权限", "INTERNAL_ERROR")
            if not self.closed:
                await self.send({"type": "response", "id": message["id"], "error": {"code": public.code, "message": str(public)}})

    async def run(self):
        loop = asyncio.get_running_loop()
        incoming = asyncio.Queue(maxsize=128)

        def deliver(value):
            try:
                asyncio.run_coroutine_threadsafe(incoming.put(value), loop).result()
            except Exception:
                pass

        def reader():
            try:
                while True:
                    line = sys.stdin.buffer.readline(MAX_FRAME + 1)
                    if not line:
                        break
                    if len(line) > MAX_FRAME:
                        deliver(None)
                        return
                    deliver(line)
            finally:
                deliver(None)

        def writer():
            try:
                while (frame := self.outgoing.get()) is not None:
                    sys.stdout.buffer.write(frame)
                    sys.stdout.buffer.flush()
            except (OSError, ValueError):
                deliver(None)

        threading.Thread(target=reader, daemon=True, name="rpc-input").start()
        threading.Thread(target=writer, daemon=True, name="rpc-output").start()
        try:
            while (line := await incoming.get()) is not None:
                try:
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise ValueError()
                    await self.dispatch(message)
                except (ValueError, AppError):
                    print("Invalid desktop protocol frame; closing connection.", file=sys.stderr)
                    break
        finally:
            self.closed = True
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(AppError("桌面连接已关闭", "DISCONNECTED"))
            for task in list(self.tasks):
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)

