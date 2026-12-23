"""Unit tests for the local credential leak scanner."""

import pytest

from mcpmemory.client.secret_scanner import scan_memory_for_secrets


def test_clean_engineering_text_has_no_findings() -> None:
    findings = scan_memory_for_secrets(
        title="Sistema de pilastras",
        body="Implementei o encaixe entre pilastras e arestas. Falta testar colisão.",
    )
    assert findings == ()


@pytest.mark.parametrize(
    ("field", "sample_secret", "expected_rule"),
    [
        ("body", "mem_pat_abcd1234efgh5678ijkl9012", "mcpmemory_pat"),
        ("body", "ghp_1234567890abcdefghij1234567890abcd", "github_token"),
        ("body", "sk-1234567890abcdefghijklmnop", "api_secret_key"),
        ("body", "AKIAIOSFODNN7EXAMPLE", "api_secret_key"),
        ("body", "-----BEGIN RSA PRIVATE KEY-----", "private_key_pem"),
        (
            "body",
            "postgresql+psycopg://appuser:supersecretpw@db.example:5432/mem",
            "connection_uri_credentials",
        ),
        ("title", "api_key=very_secret_value_12345", "credential_assignment"),
        ("body", "Authorization: Bearer abcdefghijklmnopqrstuvwx", "bearer_header"),
    ],
)
def test_detects_secret_patterns_without_echoing_matched_value(
    field: str,
    sample_secret: str,
    expected_rule: str,
) -> None:
    title = sample_secret if field == "title" else "Nota técnica"
    body = sample_secret if field == "body" else "Texto sem segredos."

    findings = scan_memory_for_secrets(title=title, body=body)
    rule_ids = {item.rule_id for item in findings}
    assert expected_rule in rule_ids
    for finding in findings:
        assert finding.field == field
        assert sample_secret not in finding.description
        assert sample_secret not in repr(finding)
