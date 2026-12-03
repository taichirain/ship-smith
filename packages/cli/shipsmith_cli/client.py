"""The CLI's single HTTP boundary; never retry mutating requests."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import CliError, _validate_token, normalize_url


class ApiClient:
    def __init__(self, url: str, token: str | None = None, transport: httpx.BaseTransport | None = None):
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {_validate_token(token)}"
        self._client = httpx.Client(
            base_url=normalize_url(url) + "/",
            headers=headers,
            transport=transport if transport is not None else httpx.HTTPTransport(retries=0),
            timeout=30.0,
            follow_redirects=False,
            verify=True,
        )

    def __enter__(self) -> ApiClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._request(method, path, **kwargs)
        try:
            return response.json()
        except (ValueError, UnicodeError):
            raise CliError("The server returned an invalid JSON response.") from None

    def request_text(self, method: str, path: str, **kwargs: Any) -> str:
        """Fetch a text snapshot using the same authentication/error boundary."""
        return self._request(method, path, **kwargs).text

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        method = method.upper()
        try:
            parsed = urlsplit(path)
        except ValueError:
            raise CliError("Invalid API request path.") from None
        if parsed.scheme or parsed.netloc or parsed.fragment or "\\" in path or any(
            part in (".", "..") or "%" in part for part in parsed.path.split("/")
        ):
            raise CliError("Invalid API request path.")
        # These safety settings cannot be overridden by a call site.
        if "follow_redirects" in kwargs or "auth" in kwargs:
            raise CliError("Unsafe API request options.")
        try:
            response = self._client.request(method, path.lstrip("/"), **kwargs)
        except httpx.RequestError:
            if method == "POST":
                raise CliError("Network failure: submission outcome is uncertain. Check deployment history before submitting again; do not retry automatically.") from None
            raise CliError("Cannot reach the server; check your connection and server URL.") from None
        except (ValueError, RuntimeError, TypeError):
            raise CliError("Cannot send API request; check the client configuration.") from None
        if response.status_code == 401:
            raise CliError("Authentication failed; run shipsmith login again.")
        if not 200 <= response.status_code < 300:
            hints = {
                400: "Request rejected; check the project configuration and request parameters.",
                403: "Access denied; check your account permissions.",
                404: "Project, status, deployment or API endpoint not found.",
                409: "Conflict; another operation may be in progress. Check deployment history before retrying.",
                422: "Invalid request parameters; check compatibility with this Core version.",
            }
            hint = hints.get(response.status_code, "API request failed; check server availability and your account permissions.")
            raise CliError(f"HTTP {response.status_code}: {hint}")
        return response
