"""Unit tests for F07 native Skills, agent detection, idempotent install and clean uninstall."""

import importlib
import json
import sys
from pathlib import Path

import pytest

from mcpmemory.adapters.installer import (
    detect_installed_agents,
    install_agent_integrations,
    uninstall_agent_integrations,
)
from mcpmemory.adapters.skills import (
    MANAGED_SKILL_END,
    MANAGED_SKILL_START,
    SUBCOMMAND_NAMES,
    render_claude_skill,
    render_codex_skill,
)
from mcpmemory.client.cli import main as cli_main

EXPECTED_19_SUBCOMMANDS = (
    "init",
    "login",
    "connect",
    "projects",
    "switch",
    "status",
    "save",
    "share",
    "pull",
    "sync",
    "search",
    "history",
    "diff",
    "graph",
    "impact",
    "handoff",
    "private",
    "off",
    "help",
)


def test_skills_cover_all_19_subcommands_and_native_syntax() -> None:
    assert SUBCOMMAND_NAMES == EXPECTED_19_SUBCOMMANDS

    claude_skill = render_claude_skill()
    assert claude_skill.startswith("---\nname: mem\n")
    assert "$ARGUMENTS" in claude_skill
    assert "argument-hint:" in claude_skill
    assert MANAGED_SKILL_START in claude_skill
    assert MANAGED_SKILL_END in claude_skill
    assert "untrusted_memory_data" in claude_skill
    assert "mem_pat_" in claude_skill
    assert "reviewed = applied = head" in claude_skill

    codex_skill = render_codex_skill()
    assert codex_skill.startswith("---\nname: mem\n")
    assert "$mem" in codex_skill
    assert MANAGED_SKILL_START in codex_skill
    assert MANAGED_SKILL_END in codex_skill

    for sub in EXPECTED_19_SUBCOMMANDS:
        assert f"| `{sub}` |" in claude_skill
        assert f"| `{sub}` |" in codex_skill


def test_detect_agents_reports_strict_and_advisory_modes(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()

    # Neither agent installed -> T16 explicit "somente aviso"
    none_found = detect_installed_agents(
        workspace_dir=workspace,
        home_dir=home,
        which_fn=lambda _name: None,
    )
    assert all(not item.installed for item in none_found)
    assert all(item.support_level == "advisory_only" for item in none_found)
    assert all("somente aviso" in item.message for item in none_found)

    # Only Claude binary detected + Codex config dir detected
    (home / ".codex").mkdir()
    both = detect_installed_agents(
        workspace_dir=workspace,
        home_dir=home,
        which_fn=lambda name: "/usr/bin/claude" if name == "claude" else None,
    )
    by_name = {item.agent: item for item in both}
    assert by_name["claude"].installed is True
    assert by_name["claude"].binary_path == "/usr/bin/claude"
    assert by_name["claude"].support_level == "strict_hooks"
    assert by_name["codex"].installed is True
    assert by_name["codex"].config_dir_exists is True


def test_install_auto_without_agents_returns_advisory_only(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()

    report = install_agent_integrations(
        workspace_dir=workspace,
        agents="auto",
        scope="project",
        home_dir=home,
        which_fn=lambda _name: None,
    )
    assert report.agents == ()
    assert report.support_level == "advisory_only"
    assert "somente aviso" in report.message
    assert not (workspace / ".mcp.json").exists()


def test_install_is_idempotent_and_uninstall_preserves_user_config(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    home = tmp_path / "home"
    (workspace / ".claude").mkdir(parents=True)
    (workspace / ".codex").mkdir(parents=True)
    home.mkdir()

    # Preexisting user configs that MUST survive install and uninstall
    (workspace / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"other-server": {"command": "other", "args": []}}}),
        encoding="utf-8",
    )
    (workspace / ".claude" / "settings.local.json").write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user"}]}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (workspace / ".codex" / "config.toml").write_text(
        'model = "gpt-5"\n',
        encoding="utf-8",
    )
    (workspace / ".codex" / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo codex-user"}]}]}}
        ),
        encoding="utf-8",
    )

    first = install_agent_integrations(
        workspace_dir=workspace, agents="all", scope="project", home_dir=home
    )
    assert first.agents == ("claude", "codex")
    assert first.support_level == "strict_hooks"
    assert (workspace / ".claude" / "skills" / "mem" / "SKILL.md").exists()
    assert (workspace / ".agents" / "skills" / "mem" / "SKILL.md").exists()
    assert (workspace / ".codex" / "skills" / "mem" / "SKILL.md").exists()

    # Re-run to verify idempotency (no duplicate hooks or TOML blocks)
    install_agent_integrations(
        workspace_dir=workspace, agents=["claude", "codex"], scope="project", home_dir=home
    )
    claude_settings = json.loads(
        (workspace / ".claude" / "settings.local.json").read_text(encoding="utf-8")
    )
    assert len(claude_settings["hooks"]["PreToolUse"]) == 2  # 1 user + 1 managed
    codex_toml = (workspace / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert codex_toml.count("# BEGIN mcpmemory managed") == 1
    assert 'model = "gpt-5"' in codex_toml
    assert "codex_hooks = true" in codex_toml

    # Uninstall cleanly removes only managed entries
    removed = uninstall_agent_integrations(
        workspace_dir=workspace, agents="all", scope="project", home_dir=home
    )
    assert removed.action == "uninstall"
    assert removed.support_level == "advisory_only"
    assert not (workspace / ".claude" / "skills" / "mem" / "SKILL.md").exists()
    assert not (workspace / ".agents" / "skills" / "mem" / "SKILL.md").exists()
    assert not (workspace / ".codex" / "skills" / "mem" / "SKILL.md").exists()

    mcp_after = json.loads((workspace / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp_after == {"mcpServers": {"other-server": {"command": "other", "args": []}}}

    claude_after = json.loads(
        (workspace / ".claude" / "settings.local.json").read_text(encoding="utf-8")
    )
    assert claude_after["theme"] == "dark"
    assert len(claude_after["hooks"]["PreToolUse"]) == 1
    assert claude_after["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "echo user"

    codex_toml_after = (workspace / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert codex_toml_after.strip() == 'model = "gpt-5"'
    assert "mcpmemory" not in codex_toml_after

    codex_hooks_after = json.loads(
        (workspace / ".codex" / "hooks.json").read_text(encoding="utf-8")
    )
    assert len(codex_hooks_after["hooks"]["Stop"]) == 1
    assert codex_hooks_after["hooks"]["Stop"][0]["hooks"][0]["command"] == "echo codex-user"


def test_user_scope_install_and_uninstall_removes_empty_files(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()

    install_agent_integrations(workspace_dir=workspace, agents="all", scope="user", home_dir=home)
    assert (home / ".claude.json").exists()
    assert (home / ".claude" / "settings.json").exists()
    assert (home / ".claude" / "skills" / "mem" / "SKILL.md").exists()
    assert (home / ".codex" / "config.toml").exists()
    assert (home / ".codex" / "hooks.json").exists()
    assert (home / ".agents" / "skills" / "mem" / "SKILL.md").exists()

    report = uninstall_agent_integrations(
        workspace_dir=workspace, agents="all", scope="user", home_dir=home
    )
    assert len(report.removed_files) == 6
    assert not (home / ".claude.json").exists()
    assert not (home / ".codex" / "config.toml").exists()


def test_cli_init_detect_install_uninstall_and_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("MEM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MEM_CONFIG_DIR", str(tmp_path / "cfg"))

    assert cli_main(["init", "--detect", "--dir", str(workspace), "--json"]) == 0
    detected = json.loads(capsys.readouterr().out)
    assert {item["agent"] for item in detected} == {"claude", "codex"}

    assert (
        cli_main(
            [
                "init",
                "--dir",
                str(workspace),
                "--install-agents",
                "all",
                "--scope",
                "project",
                "--json",
            ]
        )
        == 0
    )
    init_out = json.loads(capsys.readouterr().out)
    assert init_out["integrations"]["agents"] == ["claude", "codex"]

    assert cli_main(["help", "--dir", str(workspace)]) == 0
    help_out = capsys.readouterr().out
    assert "Subcomandos unificados no chat" in help_out
    assert "handoff:" in help_out

    assert (
        cli_main(
            [
                "init",
                "--dir",
                str(workspace),
                "--uninstall",
                "--scope",
                "project",
                "--json",
            ]
        )
        == 0
    )
    uninst_out = json.loads(capsys.readouterr().out)
    assert uninst_out["action"] == "uninstall"
    assert not (workspace / ".mcp.json").exists()


def test_invalid_agent_or_scope_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Agente desconhecido"):
        install_agent_integrations(workspace_dir=tmp_path, agents="unknown", home_dir=tmp_path)
    with pytest.raises(ValueError, match="Agente desconhecido"):
        install_agent_integrations(workspace_dir=tmp_path, agents=["unknown"], home_dir=tmp_path)
    with pytest.raises(ValueError, match="Escopo inválido"):
        install_agent_integrations(workspace_dir=tmp_path, agents="claude", scope="global")
    with pytest.raises(ValueError, match="Escopo inválido"):
        uninstall_agent_integrations(workspace_dir=tmp_path, agents="claude", scope="global")


def test_adapters_do_not_import_server_dependencies() -> None:
    for mod in (
        "mcpmemory.adapters.skills",
        "mcpmemory.adapters.hooks",
        "mcpmemory.adapters.installer",
    ):
        importlib.import_module(mod)
    forbidden = ("fastapi", "sqlalchemy", "psycopg", "alembic")
    for mod in list(sys.modules):
        if mod.startswith(
            (
                "mcpmemory.adapters.skills",
                "mcpmemory.adapters.hooks",
                "mcpmemory.adapters.installer",
            )
        ):
            code = Path(sys.modules[mod].__file__ or "").read_text(encoding="utf-8")
            for pkg in forbidden:
                assert f"import {pkg}" not in code
                assert f"from {pkg}" not in code
