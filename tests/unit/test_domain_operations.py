"""Unit tests for operation payload validation and canonical idempotency fingerprints."""

import uuid

import pytest

from mcpmemory.domain import (
    MemoryPayload,
    MemoryState,
    MemoryType,
    OperationKind,
    SubmitOperationCommand,
    ValidationDomainError,
    compute_operation_fingerprint,
)


def _sample_command(
    *,
    title: str = "Sistema de pilastras",
    body: str = "Implementei pilastras.",
    components: tuple[str, ...] = ("pilastras", "pilastras", " arestas "),
    base_rev: int = 40,
    generation: int = 1,
    expected_version: int | None = None,
) -> SubmitOperationCommand:
    return SubmitOperationCommand(
        operation_id=uuid.UUID("018f0000-0000-7000-8000-000000000042"),
        generation=generation,
        base_rev=base_rev,
        kind=OperationKind.CREATE,
        memory_id=uuid.UUID("018f0000-0000-7000-8000-000000000002"),
        expected_version=expected_version,
        payload=MemoryPayload(
            memory_type=MemoryType.HANDOFF,
            title=title,
            body=body,
            components=components,
            task=" LEDS-18 ",
            branch="feature/pilastras",
            commit="  ",
        ),
    )


def test_payload_normalization_and_canonical_fingerprint() -> None:
    cmd_a = _sample_command()
    cmd_b = _sample_command(
        title="  Sistema de pilastras  ",
        components=("pilastras", "arestas"),
    )
    assert MemoryState.ACTIVE.value == "active"
    assert MemoryState.DELETED.value == "deleted"

    assert cmd_a.payload is not None
    norm = cmd_a.payload.normalized()
    assert norm.components == ("pilastras", "arestas")
    assert norm.task == "LEDS-18"
    assert norm.commit is None

    fp_a = compute_operation_fingerprint(cmd_a)
    fp_b = compute_operation_fingerprint(cmd_b)
    assert len(fp_a) == 64
    assert fp_a == fp_b

    cmd_modified = _sample_command(body="Texto alterado.")
    assert compute_operation_fingerprint(cmd_modified) != fp_a


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": "   "},
        {"title": "a" * 201},
        {"body": ""},
        {"body": "b" * 65_537},
        {"components": tuple(f"c{i}" for i in range(33))},
        {"components": ("  ",)},
        {"base_rev": -1},
        {"generation": 0},
        {"expected_version": 1},
    ],
)
def test_invalid_commands_raise_validation_error(kwargs: dict[str, object]) -> None:
    cmd = _sample_command(**kwargs)  # type: ignore[arg-type]
    with pytest.raises(ValidationDomainError):
        cmd.validate()


def test_long_optional_metadata_rejected() -> None:
    payload = MemoryPayload(
        memory_type=MemoryType.NOTE,
        title="Title",
        body="Body",
        task="x" * 129,
    )
    with pytest.raises(ValidationDomainError, match="task"):
        payload.normalized()


def test_exclusive_key_and_source_refs_normalization() -> None:
    payload = MemoryPayload(
        memory_type=MemoryType.DECISION,
        title="Contrato arestas",
        body="Define formato.",
        exclusive_key="  Decision:Arestas-Contract  ",
        source_refs=("memory:1@v1", "memory:1@v1", " memory:2@v3 "),
    ).normalized()
    assert payload.exclusive_key == "decision:arestas-contract"
    assert payload.source_refs == ("memory:1@v1", "memory:2@v3")

    canonical = payload.to_canonical_dict()
    assert canonical["exclusive_key"] == "decision:arestas-contract"
    assert canonical["source_refs"] == ["memory:1@v1", "memory:2@v3"]

    # Invalid exclusive key rejected
    with pytest.raises(ValidationDomainError) as bad_key:
        MemoryPayload(
            memory_type=MemoryType.DECISION,
            title="Bad",
            body="Bad",
            exclusive_key="bad key with spaces!",
        ).normalized()
    assert bad_key.value.code == "invalid_exclusive_key"


def test_update_and_delete_command_validation_and_fingerprint() -> None:
    op_id = uuid.uuid4()
    mem_id = uuid.uuid4()
    payload = MemoryPayload(
        memory_type=MemoryType.NOTE,
        title="Updated",
        body="Revised text.",
        exclusive_key="decision:core",
        source_refs=(f"memory:{mem_id}@v1",),
    )

    # UPDATE requires expected_version >= 1 and payload
    upd = SubmitOperationCommand(
        operation_id=op_id,
        generation=1,
        base_rev=5,
        kind=OperationKind.UPDATE,
        memory_id=mem_id,
        expected_version=1,
        payload=payload,
    )
    assert upd.validate().expected_version == 1
    assert len(compute_operation_fingerprint(upd)) == 64

    with pytest.raises(ValidationDomainError):
        SubmitOperationCommand(
            operation_id=op_id,
            generation=1,
            base_rev=5,
            kind=OperationKind.UPDATE,
            memory_id=mem_id,
            expected_version=None,
            payload=payload,
        ).validate()

    with pytest.raises(ValidationDomainError):
        SubmitOperationCommand(
            operation_id=op_id,
            generation=1,
            base_rev=5,
            kind=OperationKind.UPDATE,
            memory_id=mem_id,
            expected_version=1,
            payload=None,
        ).validate()

    # CREATE requires non-null payload
    with pytest.raises(ValidationDomainError):
        SubmitOperationCommand(
            operation_id=op_id,
            generation=1,
            base_rev=0,
            kind=OperationKind.CREATE,
            memory_id=mem_id,
            expected_version=None,
            payload=None,
        ).validate()

    # DELETE requires expected_version >= 1 and payload=None
    delete_cmd = SubmitOperationCommand(
        operation_id=op_id,
        generation=1,
        base_rev=5,
        kind=OperationKind.DELETE,
        memory_id=mem_id,
        expected_version=2,
        payload=None,
    )
    assert delete_cmd.validate().payload is None
    assert compute_operation_fingerprint(delete_cmd) != compute_operation_fingerprint(upd)

    with pytest.raises(ValidationDomainError):
        SubmitOperationCommand(
            operation_id=op_id,
            generation=1,
            base_rev=5,
            kind=OperationKind.DELETE,
            memory_id=mem_id,
            expected_version=2,
            payload=payload,
        ).validate()
