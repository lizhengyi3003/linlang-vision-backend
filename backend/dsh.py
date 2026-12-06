"""Run the genuine DSH client with only authenticated application tool callbacks."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import signal
from tempfile import TemporaryDirectory

from fastapi import HTTPException

from .settings import DATA, ROOT

RUNTIME = ROOT / "runtime" / "dsh"
_slot = asyncio.Semaphore(1)


def node_path() -> str:
    bundled = ROOT / ".tools" / "node" / "bin" / "node"
    node = os.getenv("DSH_NODE") or (str(bundled) if bundled.is_file() else shutil.which("node"))
    if not node or not (RUNTIME / "node_modules" / "@deepseek-ai" / "dsh-sdk-client").is_dir():
        raise HTTPException(503, "DSH 运行时尚未安装，请先安装 Node 24 和 runtime/dsh 依赖")
    return node


def validate_dsh_url(base_url: str) -> None:
    # An additional client runtime must not create an arbitrary network gateway.
    if base_url != "https://api.xingchiapi.com/v1":
        raise HTTPException(422, "当前 DSH 接入仅支持 https://api.xingchiapi.com/v1")


async def run_dsh(*, base_url: str, model: str, api_key: str, instructions: str,
                  inputs: list[dict], tools: list[dict], reasoning_encrypted: bool,
                  execute=None, force_tool: str | None = None, timeout: int = 90) -> str:
    validate_dsh_url(base_url)
    node = node_path()
    try:
        await asyncio.wait_for(_slot.acquire(), timeout=0.05)
    except TimeoutError as exc:
        raise HTTPException(429, "智能体正在处理另一项查询，请稍后再试") from exc
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="agent-dsh-", dir=DATA) as directory:
            environment = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR") if key in os.environ}
            environment.update(HOME=directory, USERPROFILE=directory, TEMP=directory,
                               TMP=directory, TMPDIR=directory,
                               PATH=str(Path(node).parent) + os.pathsep + environment.get("PATH", ""))
            process = await asyncio.create_subprocess_exec(
                node, str(RUNTIME / "bridge.mjs"), cwd=RUNTIME, env=environment,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=2 * 1024 * 1024,
                start_new_session=os.name != "nt",
            )
            try:
                config = dict(base_url=base_url, model=model, api_key=api_key,
                              instructions=instructions, input=inputs, tools=tools,
                              reasoning_encrypted=reasoning_encrypted, force_tool=force_tool,
                              directory=directory, timeout_ms=timeout * 1000)
                process.stdin.write((json.dumps(config, ensure_ascii=False) + "\n").encode())
                await process.stdin.drain()
                async with asyncio.timeout(timeout + 5):
                    while line := await process.stdout.readline():
                        try:
                            event = json.loads(line)
                        except (ValueError, UnicodeDecodeError) as exc:
                            raise HTTPException(502, "DSH 运行时返回格式无效") from exc
                        if event.get("type") == "tool_call":
                            result = {"type": "tool_result", "id": event.get("id")}
                            if execute is None or event.get("name") not in {tool["name"] for tool in tools}:
                                result["error"] = "tool_not_allowed"
                            else:
                                try:
                                    result["result"] = await execute({"name": event["name"],
                                        "arguments": json.dumps(event.get("arguments"), ensure_ascii=False)})
                                except HTTPException as exc:
                                    raise exc
                            process.stdin.write((json.dumps(result, ensure_ascii=False) + "\n").encode())
                            await process.stdin.drain()
                        elif event.get("type") == "result":
                            answer = event.get("answer")
                            if not isinstance(answer, str) or not answer.strip() or api_key in answer:
                                raise HTTPException(502, "DSH 未返回有效答复")
                            return answer
                        elif event.get("type") == "error":
                            code = event.get("code", "")
                            if code == "provider_turn_limit":
                                raise HTTPException(502, "模型服务已达 100 轮会话上限；本次未完成，请重新发起独立查询")
                            if code == "provider_client_not_allowed":
                                raise HTTPException(502, "服务商未允许当前 DSH 运行时，请确认密钥分组权限")
                            if code == "runtime_timeout":
                                raise HTTPException(504, "DSH 模型服务响应超时")
                            raise HTTPException(502, "DSH 模型请求未完成，请稍后重试")
                    raise HTTPException(502, "DSH 运行时意外退出，请检查依赖是否完整")
            except (TimeoutError, asyncio.IncompleteReadError) as exc:
                raise HTTPException(504, "DSH 模型服务响应超时") from exc
            finally:
                if process.stdin:
                    process.stdin.close()
                if os.name != "nt":
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                elif process.returncode is None:
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except TimeoutError:
                    if os.name != "nt":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        process.kill()
                    await process.wait()
    finally:
        _slot.release()
