"""Lightweight HTTP/HTTPS client for the MCPMemory API."""

from typing import Any
from uuid import UUID

import httpx

from mcpmemory.domain.errors import (
    AuthenticationError,
    ConflictError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)


class MemoryApiClient:
    """Minimal synchronous API client using httpx without server-side dependencies."""

    def __init__(
        self,
        server_url: str,
        token: str,
        *,
        ca_cert: str | None = None,
        timeout: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._server_url = server_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        verify: bool | str = ca_cert if ca_cert else True
        self._client = httpx.Client(
            base_url=self._server_url,
            headers=self._headers,
            verify=verify,
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "MemoryApiClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _raise_for_error(self, response: httpx.Response) -> None:
        if response.is_success:
            return
        code = f"http_{response.status_code}"
        message = f"Erro retornado pelo servidor (HTTP {response.status_code})."
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            err = body["error"]
            if isinstance(err.get("code"), str):
                code = err["code"]
            if isinstance(err.get("message"), str):
                message = err["message"]

        if response.status_code == 401:
            raise AuthenticationError(code, message)
        if response.status_code == 403:
            raise PermissionDeniedError(code, message)
        if response.status_code == 404:
            raise NotFoundError(code, message)
        if response.status_code == 409:
            raise ConflictError(code, message)
        if response.status_code in {400, 422}:
            raise ValidationDomainError(code, message)
        raise DomainError(code, message)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        try:
            response = self._client.request(method, path, params=params, json=json_body)
        except httpx.HTTPError as exc:
            raise DomainError(
                "network_error",
                f"Falha ao conectar ao servidor ({type(exc).__name__}).",
            ) from exc
        self._raise_for_error(response)
        return response.json()

    def get_me(self) -> dict[str, Any]:
        """Fetch authenticated user identity and visible workspaces."""
        data = self._request_json("GET", "/v1/me")
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /v1/me.")
        return data

    def list_projects(self, workspace_id: UUID | None = None) -> list[dict[str, Any]]:
        """List projects visible to the authenticated user."""
        params = {"workspace_id": str(workspace_id)} if workspace_id is not None else None
        data = self._request_json("GET", "/v1/projects", params=params)
        if not isinstance(data, list):
            raise DomainError("invalid_response", "Resposta inesperada de /v1/projects.")
        return data

    def create_project(
        self,
        *,
        slug: str,
        name: str | None = None,
        workspace_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Create a new project in the specified or default workspace."""
        payload: dict[str, Any] = {"slug": slug}
        if name is not None:
            payload["name"] = name
        if workspace_id is not None:
            payload["workspace_id"] = str(workspace_id)
        data = self._request_json("POST", "/v1/projects", json_body=payload)
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada ao criar projeto.")
        return data

    def get_project(self, project_id: UUID) -> dict[str, Any]:
        """Fetch metadata for a single project visible to the authenticated user."""
        data = self._request_json("GET", f"/v1/projects/{project_id}")
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /v1/projects/{id}.")
        return data

    def list_project_members(self, project_id: UUID) -> list[dict[str, Any]]:
        """List authorized members of a project."""
        data = self._request_json("GET", f"/v1/projects/{project_id}/members")
        if not isinstance(data, list):
            raise DomainError("invalid_response", "Resposta inesperada ao listar membros.")
        return data

    def upsert_project_member(
        self,
        project_id: UUID,
        *,
        username: str,
        role: str,
    ) -> dict[str, Any]:
        """Add or update a member role on a project."""
        data = self._request_json(
            "PUT",
            f"/v1/projects/{project_id}/members/{username}",
            json_body={"role": role},
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada ao atualizar membro.")
        return data

    def get_project_status(self, project_id: UUID) -> dict[str, Any]:
        """Fetch lightweight project revision marker for sync cycles."""
        data = self._request_json("GET", f"/v1/projects/{project_id}/status")
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /status.")
        return data

    def get_memory(self, project_id: UUID, memory_id: UUID) -> dict[str, Any]:
        """Fetch the current projection of a single memory visible to the caller."""
        data = self._request_json("GET", f"/v1/projects/{project_id}/memories/{memory_id}")
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /memories/{id}.")
        return data

    def submit_operation(
        self,
        project_id: UUID,
        operation: dict[str, Any],
    ) -> dict[str, Any]:
        """Submit an append-only operation (accepts 201 created and 200 idempotent replay)."""
        data = self._request_json(
            "POST",
            f"/v1/projects/{project_id}/operations",
            json_body=operation,
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /operations.")
        return data

    def list_project_events(
        self,
        project_id: UUID,
        *,
        generation: int,
        after: int = 0,
        until: int | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List ordered project events in the half-open interval (after, until]."""
        params: dict[str, str] = {
            "generation": str(generation),
            "after": str(after),
            "limit": str(limit),
        }
        if until is not None:
            params["until"] = str(until)
        data = self._request_json(
            "GET",
            f"/v1/projects/{project_id}/events",
            params=params,
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /events.")
        return data

    def search_memories(
        self,
        project_id: UUID,
        *,
        query: str,
        component: str | None = None,
        task: str | None = None,
        author: str | None = None,
        memory_type: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Run deterministic full-text / exact-symbol search on the remote project."""
        params: dict[str, str] = {"q": query, "limit": str(limit)}
        if component:
            params["component"] = component
        if task:
            params["task"] = task
        if author:
            params["author"] = author
        if memory_type:
            params["type"] = memory_type
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        data = self._request_json(
            "GET",
            f"/v1/projects/{project_id}/search",
            params=params,
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /search.")
        return data

    def get_relations(
        self,
        project_id: UUID,
        memory_id: UUID,
        *,
        direction: str = "both",
        relation_type: str | None = None,
    ) -> dict[str, Any]:
        """Fetch confirmed explicit relations touching a memory from the remote server."""
        params: dict[str, str] = {"direction": direction}
        if relation_type:
            params["type"] = relation_type
        data = self._request_json(
            "GET",
            f"/v1/projects/{project_id}/memories/{memory_id}/relations",
            params=params,
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /relations.")
        return data

    def get_impact(
        self,
        project_id: UUID,
        memory_id: UUID,
    ) -> dict[str, Any]:
        """Fetch bounded 2-hop inverse impact analysis from the remote server."""
        data = self._request_json(
            "GET",
            f"/v1/projects/{project_id}/memories/{memory_id}/impact",
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /impact.")
        return data

    def remove_project_member(self, project_id: UUID, username: str) -> dict[str, Any]:
        """Revoke a member's access from a project."""
        data = self._request_json("DELETE", f"/v1/projects/{project_id}/members/{username}")
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada ao remover membro.")
        return data

    def archive_project(
        self, project_id: UUID, *, confirm_name: str, confirm_project_id: UUID
    ) -> dict[str, Any]:
        """Archive a project with explicit name and ID confirmation."""
        data = self._request_json(
            "POST",
            f"/v1/projects/{project_id}/archive",
            json_body={
                "confirm_name": confirm_name,
                "confirm_project_id": str(confirm_project_id),
            },
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada ao arquivar projeto.")
        return data

    def restore_project(self, project_id: UUID) -> dict[str, Any]:
        """Restore an archived project back to active state."""
        data = self._request_json("POST", f"/v1/projects/{project_id}/restore")
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada ao restaurar projeto.")
        return data

    def clear_project(
        self, project_id: UUID, *, confirm_name: str, confirm_project_id: UUID
    ) -> dict[str, Any]:
        """Clear a project's history, bumping generation and resetting revision to 0."""
        data = self._request_json(
            "POST",
            f"/v1/projects/{project_id}/clear",
            json_body={
                "confirm_name": confirm_name,
                "confirm_project_id": str(confirm_project_id),
            },
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada ao limpar projeto.")
        return data

    def delete_project(
        self, project_id: UUID, *, confirm_name: str, confirm_project_id: UUID
    ) -> dict[str, Any]:
        """Permanently soft-delete a project (UUID stays reserved)."""
        data = self._request_json(
            "POST",
            f"/v1/projects/{project_id}/delete",
            json_body={
                "confirm_name": confirm_name,
                "confirm_project_id": str(confirm_project_id),
            },
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada ao excluir projeto.")
        return data

    def export_project_jsonl(self, project_id: UUID) -> str:
        """Download JSONL export text containing active memories and relations."""
        try:
            response = self._client.request("GET", f"/v1/projects/{project_id}/export")
        except httpx.HTTPError as exc:
            raise DomainError(
                "network_error",
                f"Falha ao conectar ao servidor ({type(exc).__name__}).",
            ) from exc
        self._raise_for_error(response)
        return response.text

    def import_project_jsonl(self, project_id: UUID, jsonl_text: str) -> dict[str, Any]:
        """Import a JSONL export into a target project with relation remapping."""
        data = self._request_json(
            "POST",
            f"/v1/projects/{project_id}/import",
            json_body={"jsonl": jsonl_text},
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada ao importar JSONL.")
        return data

    def list_inbox(
        self, *, project_id: UUID | None = None, unread_only: bool = True
    ) -> list[dict[str, Any]]:
        """List lightweight persistent revision notifications for the caller."""
        params: dict[str, str] = {"unread_only": "true" if unread_only else "false"}
        if project_id is not None:
            params["project_id"] = str(project_id)
        data = self._request_json("GET", "/v1/inbox", params=params)
        if not isinstance(data, dict) or not isinstance(data.get("notifications"), list):
            raise DomainError("invalid_response", "Resposta inesperada de /inbox.")
        return list(data["notifications"])

    def ack_inbox(self, notification_ids: list[UUID]) -> int:
        """Mark inbox notifications as delivered."""
        data = self._request_json(
            "POST",
            "/v1/inbox/ack",
            json_body={"notification_ids": [str(nid) for nid in notification_ids]},
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /inbox/ack.")
        return int(data.get("acknowledged", 0))

    def poll_or_stream_updates(
        self,
        project_id: UUID,
        *,
        generation: int,
        after: int = 0,
        max_events: int = 1,
        max_seconds: float = 5.0,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Try SSE stream first; fall back cleanly to lightweight /status polling on error."""
        import json

        events: list[dict[str, Any]] = []
        try:
            with self._client.stream(
                "GET",
                f"/v1/projects/{project_id}/stream",
                params={
                    "generation": str(generation),
                    "after": str(after),
                    "max_events": str(max_events),
                    "max_seconds": str(max_seconds),
                },
            ) as response:
                if not response.is_success:
                    self._raise_for_error(response)
                current_event = "message"
                for line in response.iter_lines():
                    if line.startswith("event:"):
                        current_event = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        raw = line.split(":", 1)[1].strip()
                        parsed = json.loads(raw)
                        events.append({"event": current_event, "data": parsed})
                        if current_event == "revoked" or len(events) >= max_events:
                            break
                return "sse", events
        except DomainError as exc:
            if exc.code != "network_error":
                raise
        except httpx.HTTPError:
            pass

        status = self.get_project_status(project_id)
        if int(status["generation"]) != generation:
            return (
                "polling_fallback",
                [
                    {
                        "event": "revoked",
                        "data": {"project_id": str(project_id), "reason": "generation_mismatch"},
                    }
                ],
            )
        head = int(status["head_rev"])
        if head > after:
            return (
                "polling_fallback",
                [
                    {
                        "event": "revision",
                        "data": {
                            "project_id": str(project_id),
                            "generation": generation,
                            "rev": head,
                        },
                    }
                ],
            )
        return "polling_fallback", []

    def get_project_snapshot(self, project_id: UUID) -> dict[str, Any]:
        """Download a read-only consistent project snapshot verified by SHA-256 digest."""
        data = self._request_json("GET", f"/v1/projects/{project_id}/snapshot")
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /snapshot.")
        return data

    def hybrid_search_memories(
        self,
        project_id: UUID,
        *,
        query: str,
        component: str | None = None,
        task: str | None = None,
        author: str | None = None,
        memory_type: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
        query_vector: list[float] | None = None,
        model_name: str | None = None,
        model_revision: str | None = None,
        dimensions: int | None = None,
    ) -> dict[str, Any]:
        """Query optional server hybrid search; server never loads ML models or paid APIs."""
        body: dict[str, Any] = {
            "query": query,
            "component": component,
            "task": task,
            "author": author,
            "type": memory_type,
            "since": since,
            "until": until,
            "limit": limit,
            "query_vector": query_vector,
            "model_name": model_name,
            "model_revision": model_revision,
            "dimensions": dimensions,
        }
        data = self._request_json(
            "POST",
            f"/v1/projects/{project_id}/search/hybrid",
            json_body=body,
        )
        if not isinstance(data, dict):
            raise DomainError("invalid_response", "Resposta inesperada de /search/hybrid.")
        return data
