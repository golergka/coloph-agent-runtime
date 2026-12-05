"""Verify Docker command construction and relay behavior without an account."""

from __future__ import annotations

import asyncio
import json
import select
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from coloph_agent_runtime import CodexControllerAuth
from coloph_agent_runtime.codex_docker import DockerCodexRuntime
from coloph_agent_runtime.docker import DockerBackend
from coloph_agent_runtime.socket_relay import loopback_to_unix


@pytest.fixture
def runtime(tmp_path: Path) -> DockerCodexRuntime:
    # Execute the same in-container Python module without a Docker daemon.
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "assert sys.argv[1] == 'exec'\n"
        "args = sys.argv[2:]\n"
        "if args[0] == '-i':\n"
        "    args.pop(0)\n"
        "container, command, *argv = args\n"
        "os.environ['CODEX_HOME'] = str(Path(__file__).parent / container)\n"
        "os.execvp(command, [command, *argv])\n"
    )
    docker.chmod(0o755)
    return DockerCodexRuntime(DockerBackend(executable=str(docker)), python=sys.executable)


def test_app_server_preserves_controller_context_and_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    constructor = Mock()
    monkeypatch.setattr("coloph_agent_runtime.codex_docker.CodexAppServer", constructor)
    runtime = DockerCodexRuntime(DockerBackend(context="isolated"))
    actual = runtime.app_server(
        "controller",
        command_prefix=("flock", "-n", "/private/lock"),
        codex_args=("-c", 'web_search="disabled"'),
    )
    assert actual is constructor.return_value
    constructor.assert_called_once_with(
        [
            "docker",
            "--context",
            "isolated",
            "exec",
            "-i",
            "controller",
            "flock",
            "-n",
            "/private/lock",
            "codex",
            "app-server",
            "--listen",
            "stdio://",
            "-c",
            'web_search="disabled"',
        ]
    )


def test_executor_command_starts_cli_on_loopback(runtime: DockerCodexRuntime, tmp_path: Path) -> None:
    codex = tmp_path / "codex"
    codex.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    codex.chmod(0o755)
    command = runtime.executor_command(executable=str(codex), port=32768)
    result = subprocess.run(command, check=True, capture_output=True, timeout=3)
    assert json.loads(result.stdout) == ["exec-server", "--listen", "ws://127.0.0.1:32768"]
    with pytest.raises(ValueError, match="port"):
        runtime.executor_command(port=0)


def test_auth_snapshot_stays_private(runtime: DockerCodexRuntime, tmp_path: Path) -> None:
    data = '{"auth_mode": "chatgpt", "tokens": {"access_token": "synthetic-test-token"}}'
    runtime.install_auth("controller", CodexControllerAuth(data))

    auth = tmp_path / "controller" / "auth.json"
    assert auth.read_text() == data
    assert auth.stat().st_mode & 0o777 == 0o600
    assert list(auth.parent.iterdir()) == [auth]


def test_capture_checks_session_path_and_keeps_the_existing_file_on_failure(
    runtime: DockerCodexRuntime,
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "controller" / "sessions"
    actual = sessions / "2026" / "rollout-2026-12-04T21-30-00-sample.jsonl"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b'{"event":"sample"}\n')
    destination = tmp_path / "copy.jsonl"
    server = Mock()
    server.session_path.return_value = str(actual)

    runtime.capture_session("controller", server, "sample", destination)
    assert server.session_path.call_args.args == ("sample",)
    assert destination.read_bytes() == actual.read_bytes()

    outside = tmp_path / "rollout-2026-12-04T21-30-00-sample.jsonl"
    outside.write_bytes(b"outside")
    redirect = sessions / "sample.jsonl"
    redirect.symlink_to(actual)
    for wrong, session_id in ((outside, "sample"), (redirect, "sample"), (actual, "ample")):
        server.session_path.return_value = str(wrong)
        with pytest.raises(subprocess.CalledProcessError):
            runtime.capture_session("controller", server, session_id, destination)
        assert destination.read_bytes() == actual.read_bytes()


def test_executor_route_stays_on_loopback_and_preserves_request_and_reply(runtime: DockerCodexRuntime) -> None:
    async def test_route() -> None:
        handled = asyncio.Event()

        async def worker(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            first = await reader.read(1)
            if first:
                request = first + await reader.readexactly(6)
                writer.write(request.upper())
                await writer.drain()
                handled.set()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(worker, "127.0.0.1", 0) as executor:
            port = executor.sockets[0].getsockname()[1]
            await asyncio.to_thread(runtime.wait_for_executor, "worker", port=port)
            async with runtime.executor_connection("controller", "worker", port=port) as url:
                endpoint = urlsplit(url)
                assert endpoint.scheme == "ws" and endpoint.hostname == "127.0.0.1"
                reader, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port)
                try:
                    writer.write(b"request")
                    await writer.drain()
                    assert await asyncio.wait_for(reader.read(), 3) == b"REQUEST"
                finally:
                    writer.close()
                    await writer.wait_closed()
                assert handled.is_set()

    asyncio.run(test_route())


def test_bridge_stops_when_peer_closes_while_stdin_stays_open() -> None:
    command = [sys.executable, "-m", "coloph_agent_runtime.codex_container", "listen"]
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as bridge:
        try:
            assert select.select([bridge.stdout], [], [], 3)[0]
            port = int(bridge.stdout.readline())
            with socket.create_connection(("127.0.0.1", port), timeout=3) as peer, peer.makefile("rb") as reader:
                bridge.stdin.write(b"request")
                bridge.stdin.flush()
                assert reader.read(7) == b"request"
                peer.sendall(b"response")
            assert bridge.wait(timeout=3) == 0, bridge.stderr.read()
            assert bridge.stdout.read() == b"response"
        finally:
            if bridge.poll() is None:
                bridge.kill()


def test_unix_socket_relay_is_bound_only_to_loopback(runtime: DockerCodexRuntime) -> None:
    with TemporaryDirectory(prefix="codex-relay-") as directory, socket.socket(socket.AF_UNIX) as target:
        socket_path = Path(directory) / "test.sock"
        target.bind(str(socket_path))
        target.listen()
        target.settimeout(3)
        runtime.wait_for_socket("controller", socket_path)
        with target.accept()[0] as probe:
            probe.settimeout(3)
            assert probe.recv(1) == b""

        with loopback_to_unix(0, socket_path) as relay:
            host, port = relay.server_address
            assert host == "127.0.0.1"
            thread = Thread(target=relay.serve_forever)
            thread.start()
            try:
                with socket.create_connection((host, port), timeout=3) as client, target.accept()[0] as peer:
                    peer.settimeout(3)
                    client.sendall(b"x")
                    assert peer.recv(1) == b"x"
                    peer.sendall(b"y")
                    assert client.recv(1) == b"y"
            finally:
                relay.shutdown()
                thread.join(timeout=3)
