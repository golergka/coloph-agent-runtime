"""Connect a trusted Docker Codex controller to isolated Docker executors."""

from __future__ import annotations

import asyncio
import math
import subprocess
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

from .codex_app_server import CodexAppServer
from .codex_auth import CodexControllerAuth
from .codex_container import DEFAULT_EXECUTOR_PORT
from .docker import DockerBackend


def _timeout(value: float, name: str) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


def _port(value: int) -> str:
    if not 1 <= value <= 65535:
        raise ValueError("Executor port must be between 1 and 65535")
    return str(value)


async def _copy_stream(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
    try:
        while data := await source.read(65536):
            target.write(data)
            await target.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        target.close()


class DockerCodexRuntime:
    """Access caller-managed containers that have the Runtime package installed."""

    def __init__(self, backend: DockerBackend | None = None, *, python: str = "python") -> None:
        self._docker = (backend or DockerBackend()).command
        self._container_command = (python, "-m", "coloph_agent_runtime.codex_container")

    def executor_command(self, *, port: int = DEFAULT_EXECUTOR_PORT, executable: str = "codex") -> tuple[str, ...]:
        """Build the in-container command for a loopback-only Codex executor."""
        return (*self._container_command, "executor", "--port", _port(port), "--executable", executable)

    def app_server(
        self,
        controller: str,
        *,
        executable: str = "codex",
        command_prefix: Sequence[str] = (),
        codex_args: Sequence[str] = (),
    ) -> CodexAppServer:
        """Start the controller's stdio app-server with caller-selected CLI arguments."""
        return CodexAppServer(
            [
                *self._docker,
                "exec",
                "-i",
                controller,
                *command_prefix,
                executable,
                "app-server",
                "--listen",
                "stdio://",
                *codex_args,
            ]
        )

    def install_auth(self, controller: str, snapshot: CodexControllerAuth) -> None:
        """Write an access-only snapshot over stdin into the trusted controller."""
        snapshot.install([*self._docker, "exec", "-i", controller, *self._container_command, "install-auth"])

    def capture_session(
        self,
        controller: str,
        server: CodexAppServer,
        session_id: str,
        destination: Path,
        *,
        timeout_seconds: float = 30,
    ) -> None:
        """Copy a persistent session JSONL out of the controller's private sessions directory."""
        _timeout(timeout_seconds, "Session capture timeout")
        session_path = server.session_path(session_id)
        with NamedTemporaryFile("wb", dir=destination.parent, delete=False) as output:
            staged = Path(output.name)
            try:
                subprocess.run(
                    [
                        *self._docker,
                        "exec",
                        controller,
                        *self._container_command,
                        "read-session",
                        session_path,
                        session_id,
                    ],
                    stdout=output,
                    stderr=subprocess.PIPE,
                    timeout=timeout_seconds,
                    check=True,
                )
                staged.replace(destination)
            finally:
                staged.unlink(missing_ok=True)

    def wait_for_executor(
        self,
        worker: str,
        *,
        port: int = DEFAULT_EXECUTOR_PORT,
        timeout_seconds: float = 15,
    ) -> None:
        """Wait for the executor to accept TCP connections in the worker."""
        self._wait(worker, "executor-ready", "--port", _port(port), timeout_seconds=timeout_seconds)

    def wait_for_socket(
        self,
        container: str,
        socket_path: str | Path,
        *,
        timeout_seconds: float = 10,
    ) -> None:
        """Wait for a caller-managed Unix socket to accept connections."""
        self._wait(container, "socket-ready", str(socket_path), timeout_seconds=timeout_seconds)

    def _wait(self, container: str, *args: str, timeout_seconds: float) -> None:
        deadline = time.monotonic() + _timeout(timeout_seconds, "Readiness timeout")
        command = [*self._docker, "exec", container, *self._container_command, *args]
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = subprocess.run(command, capture_output=True, timeout=min(remaining, 4), check=False)
                if result.returncode == 0:
                    return
            except subprocess.TimeoutExpired:
                pass
            if (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(remaining, 0.1))
        raise TimeoutError(f"Docker process did not become ready in {container}")

    @asynccontextmanager
    async def _exec_stream(
        self,
        container: str,
        *args: str,
        shutdown_timeout_seconds: float,
    ) -> AsyncIterator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
        process = await asyncio.create_subprocess_exec(
            *self._docker,
            "exec",
            "-i",
            container,
            *self._container_command,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None and process.stdout is not None
        output, input_pipe = process.stdout, process.stdin

        async def reap() -> None:
            # A child can exit while asyncio still has its stdout pipe paused.
            while await output.read(65536):
                pass
            await process.wait()

        try:
            yield output, input_pipe
        finally:
            input_pipe.close()
            try:
                await asyncio.wait_for(reap(), timeout=shutdown_timeout_seconds)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await reap()

    @asynccontextmanager
    async def executor_connection(
        self,
        controller: str,
        worker: str,
        *,
        port: int = DEFAULT_EXECUTOR_PORT,
        startup_timeout_seconds: float = 10,
        connection_timeout_seconds: float = 30,
        shutdown_timeout_seconds: float = 2,
    ) -> AsyncIterator[str]:
        """Open one WebSocket route between two Docker loopback namespaces."""
        worker_port = _port(port)
        _timeout(startup_timeout_seconds, "Startup timeout")
        _timeout(connection_timeout_seconds, "Connection timeout")
        _timeout(shutdown_timeout_seconds, "Shutdown timeout")
        async with (
            self._exec_stream(
                controller,
                "listen",
                "--timeout",
                str(connection_timeout_seconds),
                shutdown_timeout_seconds=shutdown_timeout_seconds,
            ) as (listener_output, listener_input),
            self._exec_stream(
                worker,
                "forward",
                "--port",
                worker_port,
                shutdown_timeout_seconds=shutdown_timeout_seconds,
            ) as (executor_output, executor_input),
        ):
            line = (await asyncio.wait_for(listener_output.readline(), timeout=startup_timeout_seconds)).strip()
            if not line.isdigit() or not 1 <= int(line) <= 65535:
                raise RuntimeError("Docker executor bridge did not report a listener port")
            pumps = (
                asyncio.create_task(_copy_stream(executor_output, listener_input)),
                asyncio.create_task(_copy_stream(listener_output, executor_input)),
            )
            try:
                yield f"ws://127.0.0.1:{int(line)}"
            finally:
                for pump in pumps:
                    pump.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
