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
