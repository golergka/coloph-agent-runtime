import base64
import json
import sys
import time
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from coloph_agent_runtime import (
    CodexAppServer,
    CodexCancelledError,
    CodexRunOptions,
    CodexSessionExpiredError,
    CodexSubscriptionAuth,
)

FAKE_SERVER = r"""
import json
import sys

def send(payload):
    print(json.dumps(payload), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method, params = request["method"], request["params"]
    result = {}
    if method == "thread/start":
        assert params["environments"][0]["environmentId"] == "worker"
        assert params["developerInstructions"] == "Use the package."
        assert params.get("config") == {
            "features.apps": False,
            "orchestrator.skills.enabled": False,
            "orchestrator.mcp.enabled": False,
        }
        result = {"thread": {"id": "sample"}, "model": "resolved"}
    elif method == "thread/read":
        result = {"thread": {"path": "/sessions/sample.jsonl"}}
    elif method == "turn/start":
        assert params["effort"] == "high"
        assert params["outputSchema"] == {"type": "object"}
        assert params["input"][0]["text"] == "prompt\n<stdin>\nextra\n</stdin>"
        result = {"turn": {"id": "turn"}}
    send({"id": request["id"], "result": result})
    if method == "turn/start":
        for item in (
            {"type": "agentMessage", "text": '{"answer": true}'},
            {"type": "mcpToolCall", "id": "call", "tool": "example"},
            {"type": "commandExecution", "exitCode": 0, "aggregatedOutput": "output"},
        ):
            send({"method": "item/completed", "params": {"threadId": "sample", "turnId": "turn", "item": item}})
        send({"method": "thread/tokenUsage/updated", "params": {
            "threadId": "sample", "tokenUsage": {"total": {"inputTokens": 11, "cachedInputTokens": 3, "outputTokens": 5}}
        }})
        send({"method": "turn/completed", "params": {
            "threadId": "sample", "turn": {"id": "turn", "status": "completed"}
        }})
"""


def test_app_server_preserves_options_events_and_usage():
    events = []
    with CodexAppServer([sys.executable, "-c", FAKE_SERVER]) as server:
        client = server.client("worker", "ws://127.0.0.1", developer_instructions="Use the package.")
        result = client.run(
            "prompt",
            cwd=Path("/workspace"),
            options=CodexRunOptions(effort="high", json_schema={"type": "object"}),
            stdin_text="extra",
            on_event=events.append,
        )

        assert server.session_path("sample") == "/sessions/sample.jsonl"

    assert result.model == "resolved"
    assert result.structured_output == {"answer": True}
    assert (result.input_tokens, result.cache_read_tokens, result.output_tokens) == (11, 3, 5)
    assert result.events == events
    items = [event["item"] for event in events if event["type"] == "item.completed"]
    assert [item["type"] for item in items] == [
        "agent_message",
        "mcp_tool_call",
        "command_execution",
    ]
    assert items[-1]["aggregated_output"] == "output"
    assert items[-1]["exit_code"] == 0


def test_cancelled_invocation_sends_no_app_server_requests():
    server = Mock()
    from coloph_agent_runtime import CodexExecutorClient

    client = CodexExecutorClient(server, "worker", "ws://127.0.0.1")
    cancel = Event()
    cancel.set()
    with pytest.raises(CodexCancelledError):
        client.run("prompt", cwd=Path("/workspace"), options=CodexRunOptions(), cancel=cancel)
    server._request.assert_not_called()


def test_account_capabilities_can_be_allowed():
    from coloph_agent_runtime import CodexExecutorClient

    server = Mock()
    client = CodexExecutorClient(server, "worker", "ws://127.0.0.1", allow_account_capabilities=True)
    server._request.side_effect = [{}, RuntimeError("stop after thread start")]
    with pytest.raises(RuntimeError, match="stop after thread start"):
        client.run("prompt", cwd=Path("/workspace"), options=CodexRunOptions())
    assert "config" not in server._request.call_args.args[1]


def test_controller_snapshot_excludes_refresh_token_and_checks_expiry(tmp_path):
    home = tmp_path / "host"
    home.mkdir()
    path = home / "auth.json"

    def source(expires):
        payload = base64.urlsafe_b64encode(json.dumps({"exp": expires}).encode()).decode().rstrip("=")
        path.write_text(
            json.dumps(
                {
                    "auth_mode": "chatgpt",
                    "tokens": {
                        "access_token": f"header.{payload}.signature",
                        "id_token": "identity",
                        "account_id": "account",
                        "refresh_token": "private-refresh",
                    },
                }
            )
        )

    source(time.time() + 60)
    original = path.read_bytes()
    snapshot = CodexSubscriptionAuth.from_local(codex_home=home).controller_snapshot()
    assert "identity" not in repr(snapshot)
    target = tmp_path / "controller.json"
    snapshot.install(
        [
            sys.executable,
            "-c",
            "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(sys.stdin.read())",
            str(target),
        ]
    )
    assert json.loads(target.read_text())["tokens"]["refresh_token"] == ""
    assert path.read_bytes() == original

    source(time.time() - 1)
    with pytest.raises(CodexSessionExpiredError):
        CodexSubscriptionAuth.from_local(codex_home=home).controller_snapshot()
