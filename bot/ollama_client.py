"""Asynchronous client for the Ollama chat API."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import Any

import httpx


LOGGER = logging.getLogger(__name__)


class OllamaError(RuntimeError):
    """A safe, user-facing abstraction for an Ollama request failure."""


class OllamaClient:
    """Small async wrapper around ``POST /api/chat``."""

    def __init__(
        self,
        base_url: str,
        model: str,
        timeout_seconds: float,
        keep_alive: str = "1m",
    ) -> None:
        self._base_url = base_url
        self._model = model
        self._keep_alive = keep_alive
        self._timeout = httpx.Timeout(timeout_seconds)
        self._http_client: httpx.AsyncClient | None = None
        self._request_lock: asyncio.Lock | None = None

    @property
    def model(self) -> str:
        """Return the configured model name for status reporting."""

        return self._model

    @property
    def keep_alive(self) -> str:
        """Return the normal Ollama model retention setting."""

        return self._keep_alive

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                trust_env=False,
            )
        return self._http_client

    def _get_request_lock(self) -> asyncio.Lock:
        if self._request_lock is None:
            self._request_lock = asyncio.Lock()
        return self._request_lock

    async def _post(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        operation: str,
    ) -> httpx.Response:
        """POST to Ollama while serializing chat and unload requests."""

        try:
            async with self._get_request_lock():
                response = await self._get_http_client().post(
                    endpoint,
                    json=payload,
                )
                response.raise_for_status()
        except httpx.TimeoutException as exc:
            LOGGER.error("Ollama %s timed out.", operation)
            raise OllamaError("Ollama request timed out.") from exc
        except httpx.HTTPStatusError as exc:
            LOGGER.error(
                "Ollama returned an HTTP error during %s (status=%s).",
                operation,
                exc.response.status_code,
            )
            raise OllamaError("Ollama returned an HTTP error.") from exc
        except httpx.RequestError as exc:
            LOGGER.error(
                "Could not connect to Ollama during %s (error_type=%s).",
                operation,
                type(exc).__name__,
            )
            raise OllamaError("Could not connect to Ollama.") from exc
        return response

    async def chat(
        self, messages: Sequence[Mapping[str, str]]
    ) -> str:
        """Send a non-streaming chat request and return the generated text."""

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [dict(message) for message in messages],
            "stream": False,
            "think": False,
            "keep_alive": self._keep_alive,
            "options": {"num_predict": 512},
        }
        LOGGER.info(
            "Sending request to Ollama (model=%s, message_count=%d).",
            self._model,
            len(payload["messages"]),
        )

        response = await self._post(
            "/api/chat",
            payload,
            operation="chat request",
        )

        try:
            response_data = response.json()
        except ValueError as exc:
            LOGGER.error("Ollama returned invalid JSON.")
            raise OllamaError("Ollama returned invalid JSON.") from exc

        if not isinstance(response_data, dict):
            LOGGER.error("Ollama returned an unexpected JSON shape.")
            raise OllamaError("Ollama returned an unexpected response.")

        message_data = response_data.get("message")
        content = message_data.get("content") if isinstance(message_data, dict) else None
        if not isinstance(content, str) or not content.strip():
            LOGGER.error("Ollama response did not contain message.content.")
            raise OllamaError("Ollama returned an empty response.")

        return content.strip()

    async def unload_model(self) -> None:
        """Ask Ollama to unload this bot's model without stopping Ollama itself."""

        payload: dict[str, Any] = {
            "model": self._model,
            "prompt": "",
            "stream": False,
            "think": False,
            "keep_alive": 0,
        }
        LOGGER.info("Ollama model unload requested (model=%s).", self._model)
        await self._post(
            "/api/generate",
            payload,
            operation="model unload",
        )
        LOGGER.info("Ollama model unload completed (model=%s).", self._model)

    async def close(self) -> None:
        """Close the underlying HTTP client if it was opened."""

        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
