"""Pure domain helper for deterministic consistent snapshot integrity digests (F12)."""

import hashlib
import json
from typing import Any
from uuid import UUID


def compute_snapshot_digest(
    *,
    project_id: str | UUID,
    generation: int,
    snapshot_rev: int,
    memories: list[dict[str, Any]],
    relations: list[dict[str, Any]],
) -> str:
    """Compute a deterministic SHA-256 hex digest over the canonical snapshot payload."""
    canonical = {
        "project_id": str(project_id),
        "generation": generation,
        "snapshot_rev": snapshot_rev,
        "memories": memories,
        "relations": relations,
    }
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
