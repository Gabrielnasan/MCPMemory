"""Unit tests for read-only Git adapter, SQLite v2->v3 migration, `handoff` and `off`."""

import json
import sqlite3
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest

from mcpmemory.adapters.git_reader import inspect_git_workspace, verify_memory_commit
from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main as mem_main
from mcpmemory.client.credentials import CONFIG_DIR_ENV, StoredCredentials, save_credentials
from mcpmemory.client.store import DATA_DIR_ENV, SCHEMA_VERSION, BindingMode, LocalMemoryStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(  # noqa: S603 - fixed git commands in temp repo
        ["git", *args],  # noqa: S607
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_repo(path: Path) -> tuple[str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "app.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "app.txt")
    _git(path, "commit", "-m", "initial commit")
    base_sha = _git(path, "rev-parse", "HEAD")

    # Create a divergent commit on a side branch
    _git(path, "checkout", "-b", "side")
    (path / "side.txt").write_text("divergent\n", encoding="utf-8")
    _git(path, "add", "side.txt")
    _git(path, "commit", "-m", "side commit")
    side_sha = _git(path, "rev-parse", "HEAD")

    _git(path, "checkout", "main")
    (path / "app.txt").write_text("base\nuncommitted\n", encoding="utf-8")
    return base_sha, side_sha


def test_git_reader_readonly_checks_and_t16_warnings(tmp_path: Path) -> None:
    non_git = tmp_path / "plain"
    non_git.mkdir()
    plain_snap = inspect_git_workspace(non_git)
    assert plain_snap.available is False
    assert verify_memory_commit(non_git, "abcdef1234").status == "git_unavailable"

    repo = tmp_path / "repo"
    base_sha, side_sha = _init_temp_repo(repo)
    snap = inspect_git_workspace(repo)
    assert snap.available is True
    assert snap.branch == "main"
    assert snap.head_commit == base_sha
    assert snap.has_uncommitted_changes is True
    assert "app.txt" in snap.changed_files

    assert verify_memory_commit(repo, base_sha).status == "integrated"
    div = verify_memory_commit(repo, side_sha)
    assert div.status == "divergent"
    assert div.warning is not None
    assert "não faz parte" in div.warning

    missing = verify_memory_commit(repo, "deadbeef12345678")
    assert missing.status == "missing"
    assert missing.warning is not None
    assert "não está disponível localmente" in missing.warning

    bad_sha = verify_memory_commit(repo, "--version")
    assert bad_sha.status == "invalid_sha"


def test_sqlite_schema_migrates_from_v2_to_v3(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_v2.sqlite3"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE directory_bindings (
                workspace_root TEXT PRIMARY KEY,
                mode TEXT NOT NULL CHECK (mode IN ('local', 'remote')),
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                project_slug TEXT NOT NULL,
                project_name TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE private_notes (
                note_id TEXT PRIMARY KEY,
                server_key TEXT NOT NULL,
                account_username TEXT NOT NULL,
                project_id TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                base_rev INTEGER NOT NULL CHECK (base_rev >= 0),
                memory_type TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                components_json TEXT NOT NULL,
                task TEXT,
                branch TEXT,
                commit_sha TEXT,
                exclusive_key TEXT,
                source_refs_json TEXT NOT NULL DEFAULT '[]',
                target_memory_id TEXT,
                expected_version INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            PRAGMA user_version = 2;
            """
        )
        conn.commit()
    finally:
        conn.close()

    with LocalMemoryStore(db_file) as store:
        ver = store._conn.execute("PRAGMA user_version").fetchone()[0]
        assert int(ver) == SCHEMA_VERSION
        device_id = store.get_or_create_device_id()
        assert uuid.UUID(device_id)
        # Stable across repeated reads
        assert store.get_or_create_device_id() == device_id


def test_handoff_autodetects_git_off_invariant_and_advisory_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    repo = tmp_path / "ws"
    base_sha, _side_sha = _init_temp_repo(repo)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    save_credentials(
        StoredCredentials("https://memoria.local", "mem_pat_dummy_unit_1234567890", "gabriel"),
        config_dir=cfg_dir,
    )

    with LocalMemoryStore(data_dir / "memory.sqlite3") as store:
        binding = store.save_binding(
            workspace_root=repo,
            mode=BindingMode.REMOTE,
            server_key="https://memoria.local",
            account_username="gabriel",
            project_id=uuid.uuid4(),
            project_slug="leds",
            project_name="LEDS",
            generation=1,
        )
        project_id = binding.project_id

    # Structured handoff auto-fills branch, commit and modified files
    assert (
        mem_main(
            [
                "handoff",
                "--dir",
                str(repo),
                "--task",
                "LEDS-42",
                "--changes",
                "Ajuste nas pilastras",
                "--tests",
                "pytest unit OK",
                "--pending",
                "Integrar com arestas",
                "--json",
            ]
        )
        == 0
    )
    handoff_note = json.loads(capsys.readouterr().out)
    assert handoff_note["payload"]["type"] == "handoff"
    assert handoff_note["payload"]["branch"] == "main"
    assert handoff_note["payload"]["commit"] == base_sha
    assert "app.txt" in handoff_note["payload"]["body"]
    assert "pytest unit OK" in handoff_note["payload"]["body"]

    # `mem off` pauses optional capture ONLY and refuses --disable-protection
    assert mem_main(["off", "--dir", str(repo), "--session-id", "s1", "--json"]) == 0
    off_data = json.loads(capsys.readouterr().out)
    assert off_data["optional_capture_paused"] is True
    assert off_data["mandatory_sync_protection_active"] is True

    assert mem_main(["off", "--disable-protection", "--dir", str(repo), "--session-id", "s1"]) == 1
    assert "jamais pode desativar" in capsys.readouterr().err

    # `mem check` still blocks when behind head even after `mem off`
    def status_behind(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "project_id": str(project_id),
                "slug": "leds",
                "state": "active",
                "generation": 1,
                "head_rev": 2,
                "role": "owner",
            },
        )

    def factory(url: str, token: str, ca: str | None) -> MemoryApiClient:
        return MemoryApiClient(url, token, ca_cert=ca, transport=httpx.MockTransport(status_behind))

    assert (
        mem_main(
            [
                "check",
                "--dir",
                str(repo),
                "--session-id",
                "s1",
                "--client-mode",
                "advisory",
                "--json",
            ],
            client_factory=factory,
        )
        == 1
    )
    chk = json.loads(capsys.readouterr().out)
    assert chk["allowed"] is False
    assert chk["code"] == "stale_behind_head"
    assert chk["optional_capture_paused"] is True
    assert chk["protection_level"] == "advisory_only"
    assert "somente aviso" in chk["message"]

    # Resume optional capture
    assert mem_main(["off", "--resume", "--dir", str(repo), "--session-id", "s1"]) == 0
    assert "reativados" in capsys.readouterr().out

    # Local status text includes paused/git summary
    assert mem_main(["status", "--dir", str(repo), "--session-id", "s1", "--offline"]) == 0
    status_out = capsys.readouterr().out
    assert "Git: branch=main" in status_out
