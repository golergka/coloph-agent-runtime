"""A shared Codex app-server with a dedicated executor for each invocation."""

from __future__ import annotations

import json
import math
import subprocess
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Lock, Thread
from typing import Any

from .codex import CodexCancelledError, CodexInvocationError, CodexProtocolError, CodexResult, CodexRunOptions
from .stream import EventCallback

Message = dict[str, Any]

_ITEM_TYPES = {
    "agentMessage": "agent_message",
    "commandExecution": "command_execution",
    "fileChange": "file_change",
    "mcpToolCall": "mcp_tool_call",
    "dynamicToolCall": "dynamic_tool_call",
    "webSearch": "web_search",
    "reasoning": "reasoning",
    "plan": "plan",
}
_ITEM_FIELDS = {"aggregatedOutput": "aggregated_output", "exitCode": "exit_code", "durationMs": "duration_ms"}


class CodexAppServer:
    """Own one stdio app-server process. Pass a command for the trusted controller."""

    def __init__(self, command: Sequence[str]) -> None:
        self._lock = Lock()
        self._ids = count(1)
        self._responses: dict[int, Queue[Message | None]] = {}
        self._threads: dict[str, Queue[Message | None]] = {}
        self._closed = False
        self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self._reader = Thread(target=self._read, daemon=True)
        self._reader.start()
        try:
            self._request(
                "initialize",
                {
                    "clientInfo": {"name": "coloph_agent_runtime", "version": "0.3.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            with self._lock:
                self._send({"method": "initialized"})
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Close the controller process and wake pending requests."""
        with self._lock:
            self._closed = True
            if self._process.stdin is not None:
                with suppress(OSError):
                    self._process.stdin.close()
        try:
            self._process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._reader.join(timeout=3)
        if self._process.stdout is not None:
            self._process.stdout.close()

    def __enter__(self) -> CodexAppServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def client(
        self,
        environment_id: str,
        executor_url: str,
        *,
        developer_instructions: str | None = None,
        allow_account_capabilities: bool = False,
    ) -> CodexExecutorClient:
        """Create a client for one executor. Supply a unique environment ID per invocation.

        Account apps and orchestrator skills are disabled unless explicitly allowed.
        """
        return CodexExecutorClient(
            self,
            environment_id,
            executor_url,
            developer_instructions=developer_instructions,
            allow_account_capabilities=allow_account_capabilities,
        )

    def session_path(self, session_id: str) -> str:
        """Return the controller-local recording path for a persistent thread."""
        thread = self._request("thread/read", {"threadId": session_id, "includeTurns": False})["thread"]
        path = thread.get("path")
        if not isinstance(path, str) or not path:
            raise CodexProtocolError(f"Codex did not provide a session file for {session_id}")
        return path

    def _read(self) -> None:
        assert self._process.stdout is not None
        try:
            for line in self._process.stdout:
                message = json.loads(line)
                with self._lock:
                    if "id" in message and "method" in message:
                        self._send(
                            {
                                "id": message["id"],
                                "error": {"code": -32601, "message": "Interactive requests are disabled"},
                            }
                        )
                    else:
                        queue = (
                            self._responses.get(message["id"])
                            if "id" in message
                            else self._threads.get(message.get("params", {}).get("threadId"))
                        )
                        if queue is not None:
                            queue.put(message)
        except (CodexInvocationError, ValueError, OSError):
            pass
        finally:
            with self._lock:
                self._closed = True
                for queue in (*self._responses.values(), *self._threads.values()):
                    queue.put(None)

    def _send(self, message: Message) -> None:
        assert self._process.stdin is not None
        try:
            self._process.stdin.write(json.dumps(message) + "\n")
            self._process.stdin.flush()
        except (OSError, ValueError) as error:
            raise CodexInvocationError("Codex app-server stopped") from error

    def _request(self, method: str, params: Message, *, timeout: float = 20) -> Any:
        response: Queue[Message | None] = Queue()
        with self._lock:
            if self._closed:
                raise CodexInvocationError("Codex app-server stopped")
            identifier = next(self._ids)
            self._responses[identifier] = response
            try:
                self._send({"id": identifier, "method": method, "params": params})
            except BaseException:
                del self._responses[identifier]
                raise
        try:
            message = response.get(timeout=timeout)
            if message is None:
                raise CodexInvocationError("Codex app-server stopped")
            if "error" in message:
                raise CodexInvocationError(message["error"]["message"])
            return message["result"]
        except Empty as error:
            raise CodexInvocationError(f"Codex app-server timed out on {method}") from error
        finally:
            with self._lock:
                del self._responses[identifier]


class CodexExecutorClient:
    """Run a fresh Codex thread on an executor owned by the caller."""

    def __init__(
        self,
        server: CodexAppServer,
        environment_id: str,
        executor_url: str,
        *,
        developer_instructions: str | None = None,
        allow_account_capabilities: bool = False,
    ) -> None:
        self._server = server
        self._environment_id = environment_id
        self._executor_url = executor_url
        self._developer_instructions = developer_instructions
        self._allow_account_capabilities = allow_account_capabilities

    def run(
        self,
        prompt: str,
        *,
        cwd: Path,
        options: CodexRunOptions,
        session_id: str | None = None,
        resume: bool = True,
        env_overrides: Mapping[str, str] | None = None,
        base_env: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
        on_event: EventCallback | None = None,
        cancel: Event | None = None,
    ) -> CodexResult:
        if session_id is not None:
            raise ValueError("A dedicated executor client starts a fresh Codex thread")
        if env_overrides is not None or base_env is not None or options.ignore_user_config:
            raise ValueError("Set environment and user-config policy when launching the shared controller")
        if not math.isfinite(options.timeout_seconds) or options.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        deadline = time.monotonic() + options.timeout_seconds

        def active_time() -> float:
            if cancel is not None and cancel.is_set():
                raise CodexCancelledError("Codex invocation cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CodexInvocationError("Codex invocation timed out")
            return remaining

        def emit(event: Message) -> None:
            if options.capture_events:
                result.events.append(event)
            if on_event is not None:
                on_event(event)

        environment = {"environmentId": self._environment_id, "cwd": str(cwd)}
        self._server._request(
            "environment/add",
            {"environmentId": self._environment_id, "execServerUrl": self._executor_url},
            timeout=min(20, active_time()),
        )
        start: Message = {
            "cwd": str(cwd),
            "model": options.model,
            "ephemeral": options.ephemeral,
            "approvalPolicy": "never",
            "sandbox": options.sandbox,
            "environments": [environment],
        }
        if self._developer_instructions:
            start["developerInstructions"] = self._developer_instructions
        if not self._allow_account_capabilities:
            start["config"] = {
                "features.apps": False,
                "orchestrator.skills.enabled": False,
                "orchestrator.mcp.enabled": False,
            }
        started = self._server._request("thread/start", start, timeout=min(20, active_time()))
        thread: str = started["thread"]["id"]
        result = CodexResult(session_id=thread, model=started.get("model") or options.model)
        events: Queue[Message | None] = Queue()
        with self._server._lock:
            self._server._threads[thread] = events
        turn: str | None = None
        terminal = False
        try:
            emit({"type": "thread.started", "thread_id": thread})
            text = prompt if stdin_text is None else f"{prompt}\n<stdin>\n{stdin_text}\n</stdin>"
            params: Message = {
                "threadId": thread,
                "input": [{"type": "text", "text": text}],
                "environments": [environment],
            }
            if options.effort is not None:
                params["effort"] = options.effort
            if options.json_schema is not None:
                params["outputSchema"] = options.json_schema
            turn = self._server._request("turn/start", params, timeout=min(20, active_time()))["turn"]["id"]
            while True:
                remaining = active_time()
                try:
                    message = events.get(timeout=min(0.2, remaining))
                except Empty:
                    continue
                if message is None:
                    raise CodexInvocationError("Codex app-server stopped")
                method, params = message["method"], message["params"]
                if params.get("turnId") not in (None, turn):
                    continue
                observed_at = datetime.now(timezone.utc).isoformat()
                emit({"type": "app_server.notification", "observed_at": observed_at, "notification": message})
                if method == "item/completed":
                    item = params["item"]
                    kind = _ITEM_TYPES.get(item["type"], item["type"])
                    if kind == "agent_message":
                        result.response_text = item["text"]
                    normalized = {**item, "type": kind}
                    for source, target in _ITEM_FIELDS.items():
                        if source in normalized:
                            normalized[target] = normalized.pop(source)
                    emit({"type": "item.completed", "observed_at": observed_at, "item": normalized})
                elif method == "thread/tokenUsage/updated":
                    total = params["tokenUsage"]["total"]
                    result.input_tokens = total["inputTokens"]
                    result.cache_read_tokens = total["cachedInputTokens"]
                    result.output_tokens = total["outputTokens"]
                elif method == "turn/completed":
                    terminal = True
                    completed = params["turn"]
                    if completed["status"] != "completed":
                        error = (completed.get("error") or {}).get("message") or completed["status"]
                        emit({"type": "turn.failed", "error": {"message": error}})
                        raise CodexInvocationError(error, events=result.events)
                    result.terminal_event = {
                        "type": "turn.completed",
                        "usage": {
                            "input_tokens": result.input_tokens,
                            "cached_input_tokens": result.cache_read_tokens,
                            "output_tokens": result.output_tokens,
                        },
                    }
                    emit(result.terminal_event)
                    if options.json_schema is not None:
                        try:
                            result.structured_output = json.loads(result.response_text or "")
                        except json.JSONDecodeError as error:
                            raise CodexProtocolError(
                                "Codex did not return valid structured JSON", events=result.events
                            ) from error
                    return result
        finally:
            if turn is not None and not terminal:
                with suppress(CodexInvocationError):
                    self._server._request("turn/interrupt", {"threadId": thread, "turnId": turn}, timeout=5)
            with self._server._lock:
                self._server._threads.pop(thread, None)
            with suppress(CodexInvocationError):
                self._server._request("thread/unsubscribe", {"threadId": thread}, timeout=2)
