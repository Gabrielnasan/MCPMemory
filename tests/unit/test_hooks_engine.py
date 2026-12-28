"""Unit tests for F07 deterministic hooks engine (Claude Code & Codex)."""

import io
import json
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest

from mcpmemory.adapters.hooks import (
    classify_shell_command,
    handle_hook_event,
    is_covered_write_tool,
    is_shell_tool,
)
from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as cli_main
from mcpmemory.client.credentials import StoredCredentials, save_credentials
from mcpmemory.client.guard import configure_optional_capture
from mcpmemory.client.store import BindingMode, LocalMemoryStore
from mcpmemory.client.sync_service import init_local_project


def _mock_remote_client(head_rev: int = 2, role: str = "collaborator") -> MemoryApiClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/status"):
            return httpx.Response(
                200,
                json={
                    "project_id": "00000000-0000-0000-0000-000000000001",
                    "slug": "leds",
                    "state": "active",
                    "generation": 1,
                    "head_rev": head_rev,
                    "role": role,
                },
            )
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200,
                json={
                    "project_id": "00000000-0000-0000-0000-000000000001",
                    "generation": 1,
                    "after": 0,
                    "until": head_rev,
                    "next_after": head_rev,
                    "has_more": False,
                    "events": [
                        {
                            "rev": i,
                            "generation": 1,
                            "operation_id": str(uuid4()),
                            "kind": "create",
                            "actor_id": str(uuid4()),
                            "actor_username": "gabriel",
                            "memory_id": str(uuid4()),
                            "item_version": 1,
                            "base_rev": i - 1,
                            "purged_at": None,
                            "created_at": "2026-12-28T12:00:00Z",
                            "payload": {
                                "type": "note",
                                "title": f"Item {i}",
                                "body": f"Corpo {i}",
                                "components": ["arestas"],
                                "task": "LEDS-1",
                                "branch": None,
                                "commit": None,
                                "exclusive_key": None,
                                "source_refs": [],
                            },
                        }
                        for i in range(1, head_rev + 1)
                    ],
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    return MemoryApiClient(
        "https://mem.example.test",
        "mem_pat_testtoken_123456",
        transport=httpx.MockTransport(handler),
    )


def _setup_remote_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("MEM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MEM_CONFIG_DIR", str(tmp_path / "cfg"))
    save_credentials(
        StoredCredentials(
            server_url="https://mem.example.test",
            token="mem_pat_testtoken_123456",
            username="alice",
        )
    )
    with LocalMemoryStore() as store:
        binding = store.save_binding(
            workspace_root=workspace,
            mode=BindingMode.REMOTE,
            server_key="https://mem.example.test",
            account_username="alice",
            project_id=UUID("00000000-0000-0000-0000-000000000001"),
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        store.get_or_init_cursor(binding)
    return workspace


def test_shell_command_classifier() -> None:
    assert classify_shell_command("git status").allowed_when_stale is True
    assert classify_shell_command("git branch").allowed_when_stale is True
    assert classify_shell_command("git branch -D feat").allowed_when_stale is False
    assert classify_shell_command("git branch new-branch").allowed_when_stale is False
    assert classify_shell_command("uv run --frozen --no-sync pytest").allowed_when_stale is True
    assert classify_shell_command("mem status").allowed_when_stale is True
    assert classify_shell_command("find . -name '*.py'").allowed_when_stale is True
    assert classify_shell_command("find . -delete").allowed_when_stale is False
    assert classify_shell_command("git status && rm -rf x").allowed_when_stale is False
    assert classify_shell_command("echo hi > out.txt").allowed_when_stale is False
    assert classify_shell_command("").allowed_when_stale is False
    assert classify_shell_command("echo 'unterminated").allowed_when_stale is False
    assert classify_shell_command("python mutate.py").allowed_when_stale is False

    # Forbidden privileged / credential commands
    assert (
        classify_shell_command("cat ~/.config/mcpmemory/credentials.json").classification
        == "forbidden_privileged"
    )
    assert classify_shell_command("cat .env").classification == "forbidden_privileged"
    assert classify_shell_command("cat .env.example").allowed_when_stale is True
    assert classify_shell_command("mem sync --confirm 5").classification == "forbidden_privileged"
    assert (
        classify_shell_command("mem share abc --confirm def").classification
        == "forbidden_privileged"
    )
    assert (
        classify_shell_command("mem login --server https://x").classification
        == "forbidden_privileged"
    )
    assert (
        classify_shell_command("mem off --disable-protection").classification
        == "forbidden_privileged"
    )

    assert is_covered_write_tool("Edit") is True
    assert is_covered_write_tool("apply_patch") is True
    assert is_covered_write_tool("Read") is False
    assert is_shell_tool("Bash") is True
    assert is_shell_tool("exec_command") is True


def test_pre_tool_use_blocks_stale_write_even_after_mem_off_and_allows_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _setup_remote_workspace(tmp_path, monkeypatch)
    with LocalMemoryStore() as store:
        configure_optional_capture(store, pause=True, directory=workspace, session_id="s1")

    # Read tool on normal file allowed even when stale
    read_out = handle_hook_event(
        "pre-tool-use",
        agent="claude",
        payload={
            "tool_name": "Read",
            "tool_input": {"file_path": "README.md"},
            "cwd": str(workspace),
        },
        session_id="s1",
        client_factory=lambda *_: _mock_remote_client(head_rev=2),
    )
    assert read_out.exit_code == 0

    # Read tool on credentials.json or .env ALWAYS blocked
    cred_out = handle_hook_event(
        "pre-tool-use",
        agent="claude",
        payload={
            "tool_name": "Read",
            "tool_input": {"file_path": "/home/u/.config/mcpmemory/credentials.json"},
            "cwd": str(workspace),
        },
        session_id="s1",
    )
    assert cred_out.exit_code == 2
    assert cred_out.response["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Covered write tool blocked in both Claude Code and Codex even with `mem off` active
    for agent, tool in (("claude", "Edit"), ("codex", "apply_patch")):
        out = handle_hook_event(
            "pre-tool-use",
            agent=agent,
            payload={"tool_name": tool, "tool_input": {}, "cwd": str(workspace)},
            session_id="s1",
            client_factory=lambda *_: _mock_remote_client(head_rev=2),
        )
        assert out.exit_code == 2
        assert out.response["decision"] == "block"
        assert "stale_behind_head" in out.response["reason"]

    # Mutating shell blocked, read-only shell allowed
    sh_mut = handle_hook_event(
        "pre-tool-use",
        agent="codex",
        payload={
            "tool_name": "shell",
            "tool_input": {"command": ["python", "fix.py"]},
            "cwd": str(workspace),
        },
        session_id="s1",
        client_factory=lambda *_: _mock_remote_client(head_rev=2),
    )
    assert sh_mut.exit_code == 2
    sh_ro = handle_hook_event(
        "pre-tool-use",
        agent="codex",
        payload={
            "tool_name": "shell",
            "tool_input": {"command": "git status"},
            "cwd": str(workspace),
        },
        session_id="s1",
        client_factory=lambda *_: _mock_remote_client(head_rev=2),
    )
    assert sh_ro.exit_code == 0


def test_session_start_user_prompt_submit_and_stop_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _setup_remote_workspace(tmp_path, monkeypatch)

    # SessionStart pulls events without advancing `reviewed`
    start_out = handle_hook_event(
        "session-start",
        agent="claude",
        payload={"cwd": str(workspace), "session_id": "s1"},
        client_factory=lambda *_: _mock_remote_client(head_rev=2),
    )
    assert start_out.exit_code == 0
    ctx = start_out.response["hookSpecificOutput"]["additionalContext"]
    assert "untrusted_memory_data" in ctx
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(workspace)
        assert store.get_or_init_cursor(binding).applied_rev == 2
        assert store.get_session_reviewed_rev(binding, "s1") is None

    # Token in prompt is blocked
    leak = handle_hook_event(
        "user-prompt-submit",
        agent="claude",
        payload={
            "cwd": str(workspace),
            "session_id": "s1",
            "prompt": "meu token é mem_pat_supersecret123456",
        },
    )
    assert leak.exit_code == 2
    assert leak.response["decision"] == "block"

    # Normal prompt passes
    ok_prompt = handle_hook_event(
        "user-prompt-submit",
        agent="claude",
        payload={"cwd": str(workspace), "session_id": "s1", "prompt": "explique a arquitetura"},
    )
    assert ok_prompt.exit_code == 0

    # Wrong revision confirmation rejected without advancing `reviewed`
    wrong = handle_hook_event(
        "user-prompt-submit",
        agent="claude",
        payload={"cwd": str(workspace), "session_id": "s1", "prompt": "confirmo revisão 1"},
        client_factory=lambda *_: _mock_remote_client(head_rev=2),
    )
    assert wrong.exit_code == 0
    assert "recusada" in wrong.response["hookSpecificOutput"]["additionalContext"]

    # Exact revision confirmation unlocks PreToolUse
    confirm = handle_hook_event(
        "user-prompt-submit",
        agent="claude",
        payload={"cwd": str(workspace), "session_id": "s1", "prompt": "confirmo revisão 2"},
        client_factory=lambda *_: _mock_remote_client(head_rev=2),
    )
    assert confirm.exit_code == 0
    allowed = handle_hook_event(
        "pre-tool-use",
        agent="claude",
        payload={"tool_name": "Edit", "tool_input": {}, "cwd": str(workspace)},
        session_id="s1",
        client_factory=lambda *_: _mock_remote_client(head_rev=2),
    )
    assert allowed.exit_code == 0

    # Stop creates private handoff draft when capture active, skips when paused
    stop_ok = handle_hook_event(
        "stop",
        agent="codex",
        payload={
            "cwd": str(workspace),
            "session_id": "s1",
            "last_assistant_message": "Finalizei implementação do módulo de testes.",
        },
    )
    assert stop_ok.exit_code == 0
    assert (
        "rascunho privado de handoff salvo"
        in stop_ok.response["hookSpecificOutput"]["additionalContext"]
    )

    with LocalMemoryStore() as store:
        configure_optional_capture(store, pause=True, directory=workspace, session_id="s1")
    stop_paused = handle_hook_event(
        "stop",
        agent="codex",
        payload={"cwd": str(workspace), "session_id": "s1", "summary": "ignorar"},
    )
    assert stop_paused.exit_code == 0
    assert (
        "captura opcional pausada"
        in stop_paused.response["hookSpecificOutput"]["additionalContext"]
    )


def test_hooks_on_unbound_and_local_workspace_and_cli_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MEM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MEM_CONFIG_DIR", str(tmp_path / "cfg"))
    unbound = tmp_path / "unbound"
    unbound.mkdir()

    # T16: unbound workspace emits explicit "somente aviso"
    start_un = handle_hook_event("session-start", agent="claude", payload={"cwd": str(unbound)})
    assert "sem vínculo" in start_un.response["hookSpecificOutput"]["additionalContext"]
    pre_un = handle_hook_event(
        "pre-tool-use",
        agent="claude",
        payload={"tool_name": "Write", "tool_input": {}, "cwd": str(unbound)},
    )
    assert "somente aviso" in pre_un.response["hookSpecificOutput"]["additionalContext"]
    assert handle_hook_event("stop", agent="claude", payload={"cwd": str(unbound)}).exit_code == 0

    # Local solo workspace allows writes
    local_dir = tmp_path / "solo"
    local_dir.mkdir()
    with LocalMemoryStore() as store:
        init_local_project(store, directory=local_dir, slug="solo")
    local_pre = handle_hook_event(
        "pre-tool-use",
        agent="codex",
        payload={"tool_name": "write_file", "tool_input": {}, "cwd": str(local_dir)},
    )
    assert local_pre.exit_code == 0

    # CLI `mem hook` stdin/stdout roundtrip
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps({"tool_name": "Write", "tool_input": {}, "cwd": str(local_dir)})),
    )
    code = cli_main(["hook", "pre-tool-use", "--agent", "claude"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["continue"] is True

    # Invalid JSON payload fails cleanly
    monkeypatch.setattr("sys.stdin", io.StringIO("{bad"))
    assert cli_main(["hook", "pre-tool-use", "--agent", "claude"]) == 1

    # Invalid event/agent rejected
    with pytest.raises(ValueError, match="Unsupported hook event"):
        handle_hook_event("nope", agent="claude", payload={})
    with pytest.raises(ValueError, match="Unsupported agent"):
        handle_hook_event("stop", agent="other", payload={})

    # Also test unbound user-prompt-submit confirmation & empty stop summary
    up_un = handle_hook_event(
        "user-prompt-submit",
        agent="claude",
        payload={"cwd": str(unbound), "prompt": "confirmo revisão 1"},
    )
    assert up_un.exit_code == 0
    assert handle_hook_event("stop", agent="claude", payload={"cwd": str(local_dir)}).exit_code == 0
