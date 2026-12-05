"""Container commands for a separate Codex controller and executor."""

from __future__ import annotations

import argparse
import os
import select
import shutil
import socket
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from .socket_relay import relay_stdio

DEFAULT_EXECUTOR_PORT = 8765


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))


def _install_auth() -> None:
    home = _codex_home()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile("wb", dir=home, delete=False) as stream:
        staged = Path(stream.name)
        try:
            shutil.copyfileobj(sys.stdin.buffer, stream)
            stream.flush()
            staged.replace(home / "auth.json")
        finally:
            staged.unlink(missing_ok=True)


def _read_session(path: Path, session_id: str) -> None:
    session = path.resolve()
    root = (_codex_home() / "sessions").resolve()
    filename = f"{session_id}.jsonl"
    if (
        not session_id
        or "/" in session_id
        or "\\" in session_id
        or path.absolute() != session
        or not session.is_relative_to(root)
        or not (session.name == filename or session.name.endswith(f"-{filename}"))
        or not session.is_file()
    ):
        raise ValueError("The session file does not match the requested controller session")
    with session.open("rb") as source:
        shutil.copyfileobj(source, sys.stdout.buffer)


def _listen(timeout_seconds: float) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        print(server.getsockname()[1], flush=True)
        stdin = sys.stdin.fileno()
        readable, _, _ = select.select([server, stdin], [], [], timeout_seconds)
        if server in readable:
            with server.accept()[0] as peer:
                relay_stdio(peer, sys.stdin.buffer, sys.stdout.buffer)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    executor = commands.add_parser("executor")
    executor.add_argument("--executable", default="codex")
    for command in (executor, commands.add_parser("forward"), commands.add_parser("executor-ready")):
        command.add_argument("--port", type=int, default=DEFAULT_EXECUTOR_PORT)
    listen = commands.add_parser("listen")
    listen.add_argument("--timeout", type=float, default=30)
    ready = commands.add_parser("socket-ready")
    ready.add_argument("path")
    commands.add_parser("install-auth")
    session = commands.add_parser("read-session")
    session.add_argument("path", type=Path)
    session.add_argument("session_id")
    args = parser.parse_args()

    if args.action == "executor":
        os.execvp(args.executable, [args.executable, "exec-server", "--listen", f"ws://127.0.0.1:{args.port}"])
    elif args.action in {"forward", "executor-ready"}:
        with socket.create_connection(("127.0.0.1", args.port), timeout=2) as peer:
            if args.action == "forward":
                peer.settimeout(None)
                relay_stdio(peer, sys.stdin.buffer, sys.stdout.buffer)
    elif args.action == "listen":
        _listen(args.timeout)
    elif args.action == "socket-ready":
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(2)
            peer.connect(args.path)
    elif args.action == "install-auth":
        _install_auth()
    else:
        _read_session(args.path, args.session_id)


if __name__ == "__main__":
    main()
