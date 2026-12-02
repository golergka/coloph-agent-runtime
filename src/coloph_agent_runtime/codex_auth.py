"""Explicit portable ChatGPT login cache. Secret material is never represented."""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import subprocess
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


class CodexSessionExpiredError(ValueError):
    """The host must renew its session before launching a controller."""


@dataclass(frozen=True)
class CodexControllerAuth:
    """A short-lived controller snapshot whose refresh token stays on the host."""

    _auth_json: str = field(repr=False)

    def install(self, command: Sequence[str], *, timeout: float = 20) -> None:
        """Send the snapshot to a trusted controller command over stdin."""
        result = subprocess.run(
            command,
            input=self._auth_json,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        if result.returncode:
            raise RuntimeError("Could not install Codex authentication in the trusted controller")


@dataclass
class CodexSubscriptionAuth:
    _auth_json: str = field(repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, init=False, compare=False)
    _source: Path | None = field(default=None, repr=False, init=False, compare=False)
    _source_snapshot: str | None = field(default=None, repr=False, init=False, compare=False)

    @classmethod
    def from_local(cls, *, codex_home: Path | None = None) -> CodexSubscriptionAuth:
        home = codex_home or Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        result = cls.from_file(home / "auth.json")
        result._source = home / "auth.json"
        result._source_snapshot = result._auth_json
        return result

    @classmethod
    def from_file(cls, path: Path) -> CodexSubscriptionAuth:
        try:
            value = path.read_text()
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                "No file-based Codex login found; run codex login with file credential storage"
            ) from exc
        result = cls(value)
        result._validate()
        return result

    def _validate(self) -> None:
        data = json.loads(self._auth_json)
        tokens = data.get("tokens")
        if data.get("auth_mode") != "chatgpt" or not isinstance(tokens, dict) or not tokens.get("access_token"):
            raise ValueError("Expected a Codex ChatGPT subscription login cache")

    def controller_snapshot(self, *, min_valid_seconds: float = 0) -> CodexControllerAuth:
        """Make an access-only file snapshot for an isolated, trusted controller."""
        if not math.isfinite(min_valid_seconds) or min_valid_seconds < 0:
            raise ValueError("min_valid_seconds must be finite and nonnegative")
        self._validate()
        tokens = json.loads(self._auth_json)["tokens"]
        fields = ("access_token", "id_token", "account_id")
        if not all(isinstance(tokens.get(name), str) and tokens[name] for name in fields):
            raise ValueError("Incomplete file-based Codex ChatGPT login")
        now = datetime.now(timezone.utc)
        try:
            encoded = tokens["access_token"].split(".")[1]
            expiration = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))["exp"]
            if isinstance(expiration, bool) or not math.isfinite(expiration):
                raise ValueError("Invalid token expiration")
        except (IndexError, KeyError, TypeError, ValueError, UnicodeError, binascii.Error):
            raise ValueError("Could not read the expiration of the Codex ChatGPT session") from None
        if expiration <= now.timestamp() + min_valid_seconds:
            raise CodexSessionExpiredError("The host Codex ChatGPT session expires too soon. Renew it in the host CLI.")
        return CodexControllerAuth(
            json.dumps(
                {
                    "auth_mode": "chatgpt",
                    "tokens": {**{name: tokens[name] for name in fields}, "refresh_token": ""},
                    "last_refresh": now.isoformat(),
                }
            )
        )

    def _accept_refresh(self, value: str) -> None:
        candidate = CodexSubscriptionAuth(value)
        candidate._validate()
        self._auth_json = value
        if self._source is not None and value != self._source_snapshot:
            if self._source.read_text() != self._source_snapshot:
                raise RuntimeError(
                    "Local Codex login changed during execution; refreshed credentials retained in auth object"
                )
            self.save(self._source)
            self._source_snapshot = value

    def save(self, path: Path) -> None:
        """Persist refreshed credentials explicitly, with atomic replacement and mode 0600."""
        self._validate()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=".codex-auth-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(self._auth_json)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
