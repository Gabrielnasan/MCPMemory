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
