"""Run trusted, registered synchronous operations outside the RPC process."""
import asyncio
from contextvars import ContextVar
from contextlib import contextmanager
import json
import os
import subprocess
import sys
import time

from .errors import AppError

_invocation = ContextVar("tool_invocation", default=None)


@contextmanager
def invocation(trace, ledger):
    token = _invocation.set((trace, ledger))
    try:
        yield
    finally:
        _invocation.reset(token)


def phase(value):
    current = _invocation.get()
    if current:
        current[0]["executionPhase"] = value


def record_receipt(receipt):
    current = _invocation.get()
    if current:
        trace = current[0]
        trace["executionPhase"] = "committed"
        trace.setdefault("artifactReceipts", []).append({
            key: receipt[key] for key in ("id", "name", "version") if key in receipt
        })


async def execute_isolated(policy, prepare, commit, args):
    """Apply one active-time deadline to preparation, compute and publication."""
    current = _invocation.get()
    ledger = current[1] if current else None
    timeout = policy.timeout
    if ledger and ledger.limits["maxActiveMs"]:
        remaining = (ledger.limits["maxActiveMs"] * .95 - ledger.active_ms()) / 1000
        if remaining < 1:
            raise AppError("剩余执行时间不足", "TOOL_BUDGET")
        timeout = min(timeout, remaining)

    async def execute():
        inputs = await prepare(args)
        result = await run_operation(policy.operation, inputs)
        return await commit(args, result) if commit else result

    started = time.monotonic()
    initial_wait = ledger.waiting_ms() if ledger else 0
    task = asyncio.create_task(execute())
    try:
        while True:
            waiting = (ledger.waiting_ms() - initial_wait) / 1000 if ledger else 0
            left = timeout - (time.monotonic() - started - waiting)
            if left <= 0:
                break
            done, _ = await asyncio.wait({task}, timeout=left)
            if done:
                return task.result()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    stage = current[0].get("executionPhase") if current else None
    effect = {"submitting": "unknown", "committed": "applied"}.get(stage, "none")
    raise AppError("工具执行超时", "TOOL_TIMEOUT", {"effectState": effect})


async def run_operation(operation, arguments):
    phase("computing")
    command = [sys.executable]
    if not getattr(sys, "frozen", False):
        command.extend(["-m", "dv_agent.local_worker"])
    else:
        command.append("--local-worker")
    request = json.dumps({"operation": operation, "arguments": arguments}, ensure_ascii=False).encode()
    # Shield startup so cancellation cannot orphan a child between spawn and assignment.
    startup = asyncio.create_task(asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ))
    try:
        process = await asyncio.shield(startup)
        output, _ = await process.communicate(request)
    finally:
        process = await startup
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
    if process.returncode:
        raise AppError("本地工作进程异常退出", "WORKER_FAILED", {"effectState": "none"})
    response = json.loads(output)
    if "error" in response:
        error = response["error"]
        raise AppError(error["message"], error["code"], {"effectState": "none"})
    return response["result"]
