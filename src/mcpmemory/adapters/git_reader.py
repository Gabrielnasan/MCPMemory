"""Strictly read-only Git inspection helper for context verification and handoff drafts."""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_GIT_TIMEOUT_SECONDS = 5.0
_MAX_CHANGED_FILES = 50


@dataclass(frozen=True)
class GitWorkspaceSnapshot:
    """Read-only snapshot of a local workspace repository state."""

    available: bool
    repo_root: str | None
    branch: str | None
    head_commit: str | None
    has_uncommitted_changes: bool
    changed_files: tuple[str, ...]
    warning: str | None = None


@dataclass(frozen=True)
class GitCommitVerification:
    """Result of checking whether a commit SHA cited by a memory is integrated locally."""

    commit_sha: str
    status: str
    warning: str | None = None


def _run_git_readonly(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(  # noqa: S603 - fixed read-only git binary invocations
            ["git", *args],  # noqa: S607
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def inspect_git_workspace(directory: Path | None = None) -> GitWorkspaceSnapshot:
    """Inspect repo root, branch, HEAD and dirty files without mutating repository state."""
    target = (directory or Path.cwd()).expanduser().resolve()
    if not target.exists():
        return GitWorkspaceSnapshot(
            available=False,
            repo_root=None,
            branch=None,
            head_commit=None,
            has_uncommitted_changes=False,
            changed_files=(),
            warning="Diretório de trabalho indisponível para leitura Git.",
        )

    top_proc = _run_git_readonly(target, ["rev-parse", "--show-toplevel"])
    if top_proc is None:
        return GitWorkspaceSnapshot(
            available=False,
            repo_root=None,
            branch=None,
            head_commit=None,
            has_uncommitted_changes=False,
            changed_files=(),
            warning="Git não está disponível neste ambiente.",
        )
    if top_proc.returncode != 0:
        return GitWorkspaceSnapshot(
            available=False,
            repo_root=None,
            branch=None,
            head_commit=None,
            has_uncommitted_changes=False,
            changed_files=(),
            warning="Diretório atual não é um repositório Git.",
        )

    repo_root = top_proc.stdout.strip()
    branch_proc = _run_git_readonly(target, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch: str | None = None
    if branch_proc is not None and branch_proc.returncode == 0:
        raw_branch = branch_proc.stdout.strip()
        if raw_branch:
            branch = raw_branch

    head_proc = _run_git_readonly(target, ["rev-parse", "HEAD"])
    head_commit: str | None = None
    if head_proc is not None and head_proc.returncode == 0:
        raw_head = head_proc.stdout.strip()
        if raw_head:
            head_commit = raw_head

    status_proc = _run_git_readonly(target, ["status", "--porcelain"])
    changed_files: list[str] = []
    if status_proc is not None and status_proc.returncode == 0:
        for line in status_proc.stdout.splitlines():
            stripped = line.strip()
            if stripped:
                entry = line[3:].strip() if len(line) > 3 else stripped
                if entry:
                    changed_files.append(entry)

    has_uncommitted = bool(changed_files)
    warning: str | None = None
    if head_commit is None:
        warning = "Repositório Git ainda não possui commits em HEAD."
    elif has_uncommitted:
        warning = f"Há {len(changed_files)} arquivo(s) com alterações locais sem commit."

    return GitWorkspaceSnapshot(
        available=True,
        repo_root=repo_root,
        branch=branch,
        head_commit=head_commit,
        has_uncommitted_changes=has_uncommitted,
        changed_files=tuple(changed_files[:_MAX_CHANGED_FILES]),
        warning=warning,
    )


def verify_memory_commit(directory: Path | None, commit_sha: str) -> GitCommitVerification:
    """Verify whether a commit SHA cited in a memory exists and is an ancestor of HEAD."""
    cleaned = commit_sha.strip()
    if not _COMMIT_SHA_RE.fullmatch(cleaned):
        return GitCommitVerification(
            commit_sha=cleaned,
            status="invalid_sha",
            warning=(
                f"Referência de commit '{cleaned}' possui formato inválido. "
                "Ler memória não integra código."
            ),
        )

    target = (directory or Path.cwd()).expanduser().resolve()
    top_proc = _run_git_readonly(target, ["rev-parse", "--show-toplevel"])
    if top_proc is None or top_proc.returncode != 0:
        return GitCommitVerification(
            commit_sha=cleaned,
            status="git_unavailable",
            warning=(
                f"Não foi possível verificar o commit {cleaned} (repositório Git indisponível). "
                "Ler memória não integra código."
            ),
        )

    exists_proc = _run_git_readonly(target, ["cat-file", "-e", f"{cleaned}^{{commit}}"])
    if exists_proc is None or exists_proc.returncode != 0:
        return GitCommitVerification(
            commit_sha=cleaned,
            status="missing",
            warning=(
                f"Commit {cleaned} mencionado na memória não está disponível localmente. "
                "Ler memória não integra código."
            ),
        )

    ancestor_proc = _run_git_readonly(target, ["merge-base", "--is-ancestor", cleaned, "HEAD"])
    if ancestor_proc is not None and ancestor_proc.returncode == 0:
        return GitCommitVerification(
            commit_sha=cleaned,
            status="integrated",
            warning=None,
        )

    return GitCommitVerification(
        commit_sha=cleaned,
        status="divergent",
        warning=(
            f"Commit {cleaned} existe localmente, mas não faz parte do histórico atual (HEAD). "
            "Ler memória não integra código."
        ),
    )
