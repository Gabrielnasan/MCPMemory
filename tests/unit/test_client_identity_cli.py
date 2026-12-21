"""Unit tests for client credential storage, HTTPS validation and CLI identity commands."""

import io
import json
from pathlib import Path

import httpx
import pytest

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.cli import main
from mcpmemory.client.credentials import (
    CONFIG_DIR_ENV,
    StoredCredentials,
    load_credentials,
    save_credentials,
    validate_server_url,
)
from mcpmemory.domain.errors import (
    AuthenticationError,
    ConflictError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)


def test_validate_server_url_enforces_https_and_rejects_embedded_credentials() -> None:
    assert validate_server_url("https://memoria.example.com/") == "https://memoria.example.com"
    assert (
        validate_server_url("http://127.0.0.1:8000", allow_insecure_http=True)
        == "http://127.0.0.1:8000"
    )

    for bad_url in (
        "http://memoria.example.com",
        "http://127.0.0.1:8000",
        "https://user:pass@memoria.example.com",
        "not-a-url",
    ):
        with pytest.raises(ValidationDomainError):
            validate_server_url(bad_url)


def test_credentials_repr_masks_token_and_roundtrips(tmp_path: Path) -> None:
    secret = "mem_pat_secret_value_should_never_leak_12345"
    creds = StoredCredentials(
        server_url="https://memoria.example.com",
        token=secret,
        username="gabriel",
    )
    assert secret not in repr(creds)

    saved = save_credentials(creds, config_dir=tmp_path)
    assert saved.exists()
    loaded = load_credentials(config_dir=tmp_path)
    assert loaded == creds


def test_load_credentials_errors_when_missing_or_corrupt(tmp_path: Path) -> None:
    with pytest.raises(AuthenticationError, match="mem login"):
        load_credentials(config_dir=tmp_path)

    bad_file = tmp_path / "credentials.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(AuthenticationError):
        load_credentials(config_dir=tmp_path)


def test_cli_login_requires_tty_without_token_stdin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    code = main(["login", "--server", "https://memoria.example.com"])
    assert code == 1
    captured = capsys.readouterr()
    assert "terminal interativo" in captured.err
    assert not (tmp_path / "credentials.json").exists()


def test_cli_login_stdin_and_projects_list_and_create(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    token = "mem_pat_unit_test_token_1234567890abcdef"
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{token}\n"))

    created_project = {
        "id": "018f0000-0000-7000-8000-000000000010",
        "workspace_id": "018f0000-0000-7000-8000-000000000001",
        "workspace_slug": "leds",
        "slug": "arestas",
        "name": "Arestas",
        "state": "active",
        "generation": 1,
        "head_rev": 0,
        "role": "owner",
        "created_by": "018f0000-0000-7000-8000-000000000099",
        "created_at": "2026-12-21T15:00:00Z",
        "updated_at": "2026-12-21T15:00:00Z",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {token}"
        if request.method == "GET" and request.url.path == "/v1/me":
            return httpx.Response(
                200,
                json={
                    "user_id": "018f0000-0000-7000-8000-000000000099",
                    "username": "gabriel",
                    "display_name": "Gabriel",
                    "workspaces": [],
                },
            )
        if request.method == "POST" and request.url.path == "/v1/projects":
            return httpx.Response(201, json=created_project)
        if request.method == "GET" and request.url.path == "/v1/projects":
            return httpx.Response(200, json=[created_project])
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    def factory(url: str, raw_token: str, ca_cert: str | None) -> MemoryApiClient:
        return MemoryApiClient(
            url,
            raw_token,
            ca_cert=ca_cert,
            transport=httpx.MockTransport(handler),
        )

    assert (
        main(
            ["login", "--server", "https://memoria.example.com", "--token-stdin"],
            client_factory=factory,
        )
        == 0
    )
    stored = json.loads((tmp_path / "credentials.json").read_text(encoding="utf-8"))
    assert stored["username"] == "gabriel"
    assert stored["token"] == token

    assert (
        main(
            ["project", "create", "arestas", "--name", "Arestas"],
            client_factory=factory,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Projeto criado: arestas" in out

    assert main(["projects", "list", "--json"], client_factory=factory) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1
    assert listed[0]["slug"] == "arestas"


def test_cli_login_does_not_save_credentials_on_401(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO("mem_pat_rejected_token_1234567890abcdef\n"))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"code": "invalid_token", "message": "Invalid token."}},
        )

    def factory(url: str, raw_token: str, ca_cert: str | None) -> MemoryApiClient:
        return MemoryApiClient(
            url,
            raw_token,
            ca_cert=ca_cert,
            transport=httpx.MockTransport(handler),
        )

    code = main(
        ["login", "--server", "https://memoria.example.com", "--token-stdin"],
        client_factory=factory,
    )
    assert code == 1
    assert not (tmp_path / "credentials.json").exists()


@pytest.mark.parametrize(
    ("status_code", "err_code", "expected_substr", "expected_exc"),
    [
        (403, "forbidden", "Forbidden", PermissionDeniedError),
        (404, "not_found", "Not found", NotFoundError),
        (409, "conflict", "Conflict", ConflictError),
        (400, "bad_request", "Bad request", ValidationDomainError),
        (500, "internal", "Internal", DomainError),
    ],
)
def test_api_client_maps_http_error_statuses(
    status_code: int,
    err_code: str,
    expected_substr: str,
    expected_exc: type[DomainError],
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"error": {"code": err_code, "message": expected_substr}},
        )

    with (
        MemoryApiClient(
            "https://memoria.example.com",
            "mem_pat_test_token_1234567890abcdef",
            transport=httpx.MockTransport(handler),
        ) as client,
        pytest.raises(expected_exc, match=expected_substr),
    ):
        client.get_me()


def test_api_client_handles_network_error_and_cli_rejects_bad_uuid(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with (
        MemoryApiClient(
            "https://memoria.example.com",
            "mem_pat_test_token_1234567890abcdef",
            transport=httpx.MockTransport(failing_handler),
        ) as client,
        pytest.raises(DomainError, match="ConnectError"),
    ):
        client.get_me()

    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    save_credentials(
        StoredCredentials(
            server_url="https://memoria.example.com",
            token="mem_pat_test_token_1234567890abcdef",
            username="gabriel",
        ),
        config_dir=tmp_path,
    )
    assert main(["projects", "list", "--workspace-id", "not-a-uuid"]) == 1
    assert "UUID válido" in capsys.readouterr().err
