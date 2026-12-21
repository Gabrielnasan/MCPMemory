"""Unit tests for pure identity, role, slug and personal access token domain rules."""

import hashlib

import pytest

from mcpmemory.domain import (
    TOKEN_PREFIX,
    AuthenticationError,
    ConflictError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    ProjectState,
    Role,
    UserStatus,
    ValidationDomainError,
    generate_personal_access_token,
    hash_personal_access_token,
    validate_slug,
    validate_username,
)


@pytest.mark.parametrize(
    ("role", "can_read", "can_write", "can_administer"),
    [
        (Role.READER, True, False, False),
        (Role.COLLABORATOR, True, True, False),
        (Role.OWNER, True, True, True),
    ],
)
def test_role_capability_matrix(
    role: Role,
    can_read: bool,
    can_write: bool,
    can_administer: bool,
) -> None:
    assert role.can_read() is can_read
    assert role.can_write() is can_write
    assert role.can_administer() is can_administer


def test_status_and_project_state_enums() -> None:
    assert {status.value for status in UserStatus} == {"active", "disabled"}
    assert {state.value for state in ProjectState} == {"active", "archived", "deleted"}


@pytest.mark.parametrize(
    ("raw_slug", "expected"),
    [
        ("leds", "leds"),
        ("  project-01_alpha  ", "project-01_alpha"),
        ("a1", "a1"),
    ],
)
def test_validate_slug_accepts_valid_values(raw_slug: str, expected: str) -> None:
    assert validate_slug(raw_slug) == expected


@pytest.mark.parametrize(
    "invalid_slug",
    [
        "",
        "a",
        "Leds",
        "-leds",
        "leds project",
        "leds/sub",
        "a" * 64,
    ],
)
def test_validate_slug_rejects_invalid_values(invalid_slug: str) -> None:
    with pytest.raises(ValidationDomainError) as exc_info:
        validate_slug(invalid_slug)
    assert exc_info.value.code == "invalid_slug"


@pytest.mark.parametrize(
    ("raw_username", "expected"),
    [
        ("gabriel", "gabriel"),
        ("  dev.user_01-br  ", "dev.user_01-br"),
    ],
)
def test_validate_username_accepts_valid_values(raw_username: str, expected: str) -> None:
    assert validate_username(raw_username) == expected


@pytest.mark.parametrize(
    "invalid_username",
    [
        "",
        "g",
        "Gabriel",
        ".gabriel",
        "gabriel silva",
        "user@example.com",
        "u" * 64,
    ],
)
def test_validate_username_rejects_invalid_values(invalid_username: str) -> None:
    with pytest.raises(ValidationDomainError) as exc_info:
        validate_username(invalid_username)
    assert exc_info.value.code == "invalid_username"


def test_generate_and_hash_personal_access_token() -> None:
    token_a = generate_personal_access_token()
    token_b = generate_personal_access_token()

    assert token_a.plaintext.startswith(TOKEN_PREFIX)
    assert token_a.plaintext != token_b.plaintext
    assert token_a.token_prefix == token_a.plaintext[:16]
    assert len(token_a.token_hash) == 64
    assert token_a.token_hash == hashlib.sha256(token_a.plaintext.encode("utf-8")).hexdigest()
    assert hash_personal_access_token(f"  {token_a.plaintext}\n") == token_a.token_hash

    rendered = repr(token_a)
    assert token_a.plaintext not in rendered
    assert token_a.token_prefix in rendered
    assert token_a.token_hash in rendered


@pytest.mark.parametrize(
    "invalid_token",
    [
        "",
        "bearer-secret-without-prefix-1234567890",
        "mem_pat_short",
    ],
)
def test_hash_personal_access_token_rejects_invalid_without_leaking_value(
    invalid_token: str,
) -> None:
    with pytest.raises(AuthenticationError) as exc_info:
        hash_personal_access_token(invalid_token)
    assert exc_info.value.code == "invalid_token"
    if invalid_token:
        assert invalid_token not in exc_info.value.message


def test_domain_error_defaults() -> None:
    assert isinstance(AuthenticationError(), DomainError)
    assert PermissionDeniedError().code == "forbidden"
    assert NotFoundError().code == "not_found"
    assert ConflictError("last_owner", "Cannot remove last owner.").code == "last_owner"
