"""Relay bytes between isolated processes without opening a public listener."""

from __future__ import annotations

import os
import select
import socket
import socketserver
from contextlib import suppress
from pathlib import Path
from threading import Event, Thread
from typing import BinaryIO


def relay_sockets(first: socket.socket, second: socket.socket) -> None:
    """Copy bytes in both directions and propagate each peer's write shutdown."""
    destinations = {first: second, second: first}
    while destinations:
        readable, _, _ = select.select(list(destinations), [], [])
        for source in readable:
            target = destinations[source]
            data = source.recv(65536)
            if data:
                target.sendall(data)
            else:
                with suppress(OSError):
                    target.shutdown(socket.SHUT_WR)
                del destinations[source]


def relay_stdio(peer: socket.socket, source: BinaryIO, destination: BinaryIO) -> None:
    """Connect a socket to process pipes and reap the input pump on peer EOF."""
    stopped = Event()
    source_fd = source.fileno()

    def send() -> None:
        with suppress(OSError):
            while not stopped.is_set():
                if not select.select([source_fd], [], [], 0.1)[0]:
                    continue
                data = os.read(source_fd, 65536)
                if not data:
                    peer.shutdown(socket.SHUT_WR)
                    return
                peer.sendall(data)

    sender = Thread(target=send)
    sender.start()
    try:
        while data := peer.recv(65536):
            destination.write(data)
            destination.flush()
    finally:
        stopped.set()
        with suppress(OSError):
            peer.shutdown(socket.SHUT_RDWR)
        sender.join()


class _UnixRelayConnection(socketserver.BaseRequestHandler):
    server: _UnixRelayServer

    def handle(self) -> None:
        with suppress(OSError), socket.socket(socket.AF_UNIX) as target:
            target.connect(str(self.server.socket_path))
            relay_sockets(self.request, target)


class _UnixRelayServer(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, port: int, socket_path: Path) -> None:
        self.socket_path = socket_path
        super().__init__(("127.0.0.1", port), _UnixRelayConnection)


def loopback_to_unix(port: int, socket_path: str | Path) -> socketserver.ThreadingTCPServer:
    """Bind a loopback-only TCP server that forwards to a caller-owned Unix socket."""
    return _UnixRelayServer(port, Path(socket_path))
