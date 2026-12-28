"""Assisted agent detection, idempotent installation and clean uninstall for Claude & Codex."""

import json
import re
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcpmemory.adapters.skills import render_claude_skill, render_codex_skill

WhichFn = Callable[[str], str | None]

TOML_MANAGED_START = "# BEGIN mcpmemory managed"
TOML_MANAGED_END = "# END mcpmemory managed"
HOOK_COMMAND_MARKER = "mem hook "

_CLAUDE_HOOK_MAP: tuple[tuple[str, str, str | None], ...] = (
    ("SessionStart", "session-start", None),
    ("UserPromptSubmit", "user-prompt-submit", None),
    ("PreToolUse", "pre-tool-use", ".*"),
    ("Stop", "stop", None),
)
_CODEX_HOOK_MAP: tuple[tuple[str, str, str | None], ...] = (
    ("SessionStart", "session-start", None),
    ("UserPromptSubmit", "user-prompt-submit", None),
    ("PreToolUse", "pre-tool-use", ".*"),
    ("Stop", "stop", None),
)


@dataclass(frozen=True)
class AgentDetection:
    """Detection outcome for a supported AI coding agent."""

    agent: str
    installed: bool
    binary_path: str | None
    config_dir_exists: bool
    support_level: str  # strict_hooks | advisory_only
    message: str


@dataclass(frozen=True)
class IntegrationReport:
    """Files written, updated or removed during install/uninstall."""

    action: str  # install | uninstall
    scope: str
    agents: tuple[str, ...]
    changed_files: tuple[str, ...]
    removed_files: tuple[str, ...]
    support_level: str
    message: str


def detect_installed_agents(
    *,
    workspace_dir: Path,
    home_dir: Path | None = None,
    which_fn: WhichFn = shutil.which,
) -> list[AgentDetection]:
    """Detect installed Claude Code and Codex CLIs/config directories."""
    resolved_home = home_dir or Path.home()
    detections: list[AgentDetection] = []
    specs = (
        ("claude", "claude", (workspace_dir / ".claude", resolved_home / ".claude")),
        ("codex", "codex", (workspace_dir / ".codex", resolved_home / ".codex")),
    )
    for agent, binary, dirs in specs:
        found_bin = which_fn(binary)
        dir_exists = any(path.exists() for path in dirs)
        installed = found_bin is not None or dir_exists
        if installed:
            detections.append(
                AgentDetection(
                    agent=agent,
                    installed=True,
                    binary_path=found_bin,
                    config_dir_exists=dir_exists,
                    support_level="strict_hooks",
                    message=(
                        f"{agent}: detectado (hooks SessionStart/UserPromptSubmit/PreToolUse/Stop "
                        "compatíveis)."
                    ),
                )
            )
        else:
            detections.append(
                AgentDetection(
                    agent=agent,
                    installed=False,
                    binary_path=None,
                    config_dir_exists=False,
                    support_level="advisory_only",
                    message=(
                        f"{agent}: não detectado neste ambiente — somente aviso "
                        "(sem interceptação automática ativa)."
                    ),
                )
            )
    return detections


def _resolve_target_agents(
    requested: str | Sequence[str],
    *,
    workspace_dir: Path,
    home_dir: Path,
    which_fn: WhichFn,
) -> tuple[str, ...]:
    if isinstance(requested, str):
        selected = requested.strip().lower()
        if selected == "all":
            return ("claude", "codex")
        if selected == "auto":
            detected = [
                item.agent
                for item in detect_installed_agents(
                    workspace_dir=workspace_dir,
                    home_dir=home_dir,
                    which_fn=which_fn,
                )
                if item.installed
            ]
            return tuple(detected)
        if selected in {"claude", "codex"}:
            return (selected,)
        raise ValueError(f"Agente desconhecido: {requested}")
    result: list[str] = []
    for item in requested:
        norm = item.strip().lower()
        if norm not in {"claude", "codex"}:
            raise ValueError(f"Agente desconhecido: {item}")
        if norm not in result:
            result.append(norm)
    return tuple(result)


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Arquivo JSON inesperado (esperado objeto): {path}")
    return parsed


def _write_json_dict(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _is_managed_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    for item in hooks:
        if (
            isinstance(item, dict)
            and isinstance(item.get("command"), str)
            and HOOK_COMMAND_MARKER in item["command"]
        ):
            return True
    return False


def _merge_hooks_dict(
    existing_hooks: dict[str, Any],
    hook_map: tuple[tuple[str, str, str | None], ...],
    *,
    agent: str,
) -> dict[str, Any]:
    updated = dict(existing_hooks)
    for event_name, cli_event, matcher in hook_map:
        current_list = updated.get(event_name)
        preserved = (
            [entry for entry in current_list if not _is_managed_hook_entry(entry)]
            if isinstance(current_list, list)
            else []
        )
        new_entry: dict[str, Any] = {
            "hooks": [
                {
                    "type": "command",
                    "command": f"mem hook {cli_event} --agent {agent}",
                }
            ]
        }
        if matcher is not None:
            new_entry["matcher"] = matcher
        preserved.append(new_entry)
        updated[event_name] = preserved
    return updated


def _strip_managed_hooks(existing_hooks: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for event_name, entries in existing_hooks.items():
        if not isinstance(entries, list):
            cleaned[event_name] = entries
            continue
        remaining = [entry for entry in entries if not _is_managed_hook_entry(entry)]
        if remaining:
            cleaned[event_name] = remaining
    return cleaned


def _install_claude(
    *,
    workspace_dir: Path,
    home_dir: Path,
    scope: str,
) -> list[str]:
    changed: list[str] = []
    if scope == "user":
        mcp_path = home_dir / ".claude.json"
        settings_path = home_dir / ".claude" / "settings.json"
        skill_path = home_dir / ".claude" / "skills" / "mem" / "SKILL.md"
    else:
        mcp_path = workspace_dir / ".mcp.json"
        settings_path = workspace_dir / ".claude" / "settings.local.json"
        skill_path = workspace_dir / ".claude" / "skills" / "mem" / "SKILL.md"

    mcp_data = _load_json_dict(mcp_path)
    servers = mcp_data.get("mcpServers")
    mcp_servers = dict(servers) if isinstance(servers, dict) else {}
    mcp_servers["mcpmemory"] = {"command": "mem", "args": ["mcp"]}
    mcp_data["mcpServers"] = mcp_servers
    _write_json_dict(mcp_path, mcp_data)
    changed.append(str(mcp_path))

    settings_data = _load_json_dict(settings_path)
    existing_hooks = settings_data.get("hooks")
    settings_data["hooks"] = _merge_hooks_dict(
        existing_hooks if isinstance(existing_hooks, dict) else {},
        _CLAUDE_HOOK_MAP,
        agent="claude",
    )
    _write_json_dict(settings_path, settings_data)
    changed.append(str(settings_path))

    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(render_claude_skill(), encoding="utf-8")
    changed.append(str(skill_path))
    return changed


def _uninstall_claude(
    *,
    workspace_dir: Path,
    home_dir: Path,
    scope: str,
) -> tuple[list[str], list[str]]:
    changed: list[str] = []
    removed: list[str] = []
    if scope == "user":
        mcp_path = home_dir / ".claude.json"
        settings_path = home_dir / ".claude" / "settings.json"
        skill_path = home_dir / ".claude" / "skills" / "mem" / "SKILL.md"
    else:
        mcp_path = workspace_dir / ".mcp.json"
        settings_path = workspace_dir / ".claude" / "settings.local.json"
        skill_path = workspace_dir / ".claude" / "skills" / "mem" / "SKILL.md"

    if mcp_path.exists():
        mcp_data = _load_json_dict(mcp_path)
        servers = mcp_data.get("mcpServers")
        if isinstance(servers, dict) and "mcpmemory" in servers:
            del servers["mcpmemory"]
            if not servers:
                del mcp_data["mcpServers"]
            if mcp_data:
                _write_json_dict(mcp_path, mcp_data)
                changed.append(str(mcp_path))
            else:
                mcp_path.unlink()
                removed.append(str(mcp_path))

    if settings_path.exists():
        settings_data = _load_json_dict(settings_path)
        hooks = settings_data.get("hooks")
        if isinstance(hooks, dict):
            cleaned_hooks = _strip_managed_hooks(hooks)
            if cleaned_hooks:
                settings_data["hooks"] = cleaned_hooks
            else:
                settings_data.pop("hooks", None)
            if settings_data:
                _write_json_dict(settings_path, settings_data)
                changed.append(str(settings_path))
            else:
                settings_path.unlink()
                removed.append(str(settings_path))

    if skill_path.exists():
        content = skill_path.read_text(encoding="utf-8")
        if "mcpmemory:managed:start" in content:
            skill_path.unlink()
            removed.append(str(skill_path))
    return changed, removed


def _build_codex_toml_block() -> str:
    return (
        f"{TOML_MANAGED_START}\n"
        "[features]\n"
        "codex_hooks = true\n\n"
        "[mcp_servers.mcpmemory]\n"
        'command = "mem"\n'
        'args = ["mcp"]\n'
        f"{TOML_MANAGED_END}"
    )


def _strip_toml_managed_block(content: str) -> str:
    pattern = re.compile(
        rf"\n?{re.escape(TOML_MANAGED_START)}.*?{re.escape(TOML_MANAGED_END)}\n?",
        re.DOTALL,
    )
    return pattern.sub("\n", content).strip()


def _install_codex(
    *,
    workspace_dir: Path,
    home_dir: Path,
    scope: str,
) -> list[str]:
    changed: list[str] = []
    if scope == "user":
        codex_dir = home_dir / ".codex"
        skill_paths = [home_dir / ".agents" / "skills" / "mem" / "SKILL.md"]
    else:
        codex_dir = workspace_dir / ".codex"
        skill_paths = [workspace_dir / ".agents" / "skills" / "mem" / "SKILL.md"]
        if codex_dir.exists():
            skill_paths.append(codex_dir / "skills" / "mem" / "SKILL.md")

    config_path = codex_dir / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    existing_toml = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    stripped = _strip_toml_managed_block(existing_toml)
    block = _build_codex_toml_block()
    new_toml = f"{stripped}\n\n{block}\n" if stripped else f"{block}\n"
    config_path.write_text(new_toml, encoding="utf-8")
    changed.append(str(config_path))

    hooks_path = codex_dir / "hooks.json"
    hooks_data = _load_json_dict(hooks_path)
    existing_hooks = hooks_data.get("hooks")
    hooks_data["hooks"] = _merge_hooks_dict(
        existing_hooks if isinstance(existing_hooks, dict) else {},
        _CODEX_HOOK_MAP,
        agent="codex",
    )
    _write_json_dict(hooks_path, hooks_data)
    changed.append(str(hooks_path))

    skill_content = render_codex_skill()
    for skill_path in skill_paths:
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(skill_content, encoding="utf-8")
        changed.append(str(skill_path))
    return changed


def _uninstall_codex(
    *,
    workspace_dir: Path,
    home_dir: Path,
    scope: str,
) -> tuple[list[str], list[str]]:
    changed: list[str] = []
    removed: list[str] = []
    if scope == "user":
        codex_dir = home_dir / ".codex"
        skill_paths = [
            home_dir / ".agents" / "skills" / "mem" / "SKILL.md",
            codex_dir / "skills" / "mem" / "SKILL.md",
        ]
    else:
        codex_dir = workspace_dir / ".codex"
        skill_paths = [
            workspace_dir / ".agents" / "skills" / "mem" / "SKILL.md",
            codex_dir / "skills" / "mem" / "SKILL.md",
        ]

    config_path = codex_dir / "config.toml"
    if config_path.exists():
        raw = config_path.read_text(encoding="utf-8")
        if TOML_MANAGED_START in raw:
            stripped = _strip_toml_managed_block(raw)
            if stripped:
                config_path.write_text(stripped + "\n", encoding="utf-8")
                changed.append(str(config_path))
            else:
                config_path.unlink()
                removed.append(str(config_path))

    hooks_path = codex_dir / "hooks.json"
    if hooks_path.exists():
        hooks_data = _load_json_dict(hooks_path)
        hooks = hooks_data.get("hooks")
        if isinstance(hooks, dict):
            cleaned_hooks = _strip_managed_hooks(hooks)
            if cleaned_hooks:
                hooks_data["hooks"] = cleaned_hooks
            else:
                hooks_data.pop("hooks", None)
            if hooks_data:
                _write_json_dict(hooks_path, hooks_data)
                changed.append(str(hooks_path))
            else:
                hooks_path.unlink()
                removed.append(str(hooks_path))

    for skill_path in skill_paths:
        if skill_path.exists():
            content = skill_path.read_text(encoding="utf-8")
            if "mcpmemory:managed:start" in content:
                skill_path.unlink()
                removed.append(str(skill_path))
    return changed, removed


def install_agent_integrations(
    *,
    workspace_dir: Path,
    agents: str | Sequence[str] = "auto",
    scope: str = "project",
    home_dir: Path | None = None,
    which_fn: WhichFn = shutil.which,
) -> IntegrationReport:
    """Install MCP, native Skills and Hooks idempotently for selected agents."""
    if scope not in {"project", "user"}:
        raise ValueError(f"Escopo inválido: {scope}")
    resolved_home = home_dir or Path.home()
    targets = _resolve_target_agents(
        agents,
        workspace_dir=workspace_dir,
        home_dir=resolved_home,
        which_fn=which_fn,
    )
    if not targets:
        return IntegrationReport(
            action="install",
            scope=scope,
            agents=(),
            changed_files=(),
            removed_files=(),
            support_level="advisory_only",
            message=(
                "Nenhum agente compatível (Claude Code ou Codex) detectado. "
                "Modo de proteção: somente aviso (hooks automáticos não instalados)."
            ),
        )

    changed: list[str] = []
    for agent in targets:
        if agent == "claude":
            changed.extend(
                _install_claude(workspace_dir=workspace_dir, home_dir=resolved_home, scope=scope)
            )
        else:
            changed.extend(
                _install_codex(workspace_dir=workspace_dir, home_dir=resolved_home, scope=scope)
            )
    return IntegrationReport(
        action="install",
        scope=scope,
        agents=targets,
        changed_files=tuple(changed),
        removed_files=(),
        support_level="strict_hooks",
        message=(
            f"Integrações instaladas (escopo={scope}) para: {', '.join(targets)}. "
            "Configurações preexistentes foram preservadas."
        ),
    )


def uninstall_agent_integrations(
    *,
    workspace_dir: Path,
    agents: str | Sequence[str] = "all",
    scope: str = "project",
    home_dir: Path | None = None,
    which_fn: WhichFn = shutil.which,
) -> IntegrationReport:
    """Cleanly remove only MCPMemory-managed files and config blocks."""
    if scope not in {"project", "user"}:
        raise ValueError(f"Escopo inválido: {scope}")
    resolved_home = home_dir or Path.home()
    targets = _resolve_target_agents(
        agents,
        workspace_dir=workspace_dir,
        home_dir=resolved_home,
        which_fn=which_fn,
    )
    changed: list[str] = []
    removed: list[str] = []
    for agent in targets:
        if agent == "claude":
            c, r = _uninstall_claude(
                workspace_dir=workspace_dir, home_dir=resolved_home, scope=scope
            )
        else:
            c, r = _uninstall_codex(
                workspace_dir=workspace_dir, home_dir=resolved_home, scope=scope
            )
        changed.extend(c)
        removed.extend(r)
    return IntegrationReport(
        action="uninstall",
        scope=scope,
        agents=targets,
        changed_files=tuple(changed),
        removed_files=tuple(removed),
        support_level="advisory_only",
        message=(
            f"Integrações do MCPMemory removidas (escopo={scope}). "
            "Configurações preexistentes do usuário foram preservadas. "
            "Sem hooks ativos, o cliente opera em modo somente aviso."
        ),
    )
