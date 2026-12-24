"""与服务端的同步客户端：会话、消息、记忆。"""

from __future__ import annotations

from typing import Any

import httpx


class ServerError(RuntimeError):
    """服务端返回错误。"""


class ServerClient:
    def __init__(self, base_url: str, timeout: float = 90.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(base_url=f"{self.base_url}/api", timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._client.request(method, path, **kwargs)
        if response.status_code >= 400:
            raise ServerError(
                f"{method} {path} 失败：{response.status_code} {response.text[:300]}"
            )
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/health")

    async def list_sessions(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/sessions")

    async def create_session(self, title: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"channel": "cli"}
        if title:
            payload["title"] = title
        return await self._request("POST", "/sessions", json=payload)

    async def session_detail(self, session_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/sessions/{session_id}")

    async def sync_message(
        self,
        session_id: str,
        role: str,
        content: str,
        memory_path: str = "",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/sessions/{session_id}/messages/sync",
            json={"role": role, "content": content, "memory_path": memory_path},
        )

    async def retrieve_memory(
        self, question: str, model_config: dict[str, str]
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/memory/retrieve",
            json={"question": question, "llm": model_config},
        )

    async def ingest_memory(
        self,
        *,
        session_id: str | None,
        user_text: str,
        assistant_text: str,
        tool_notes: list[str],
        model_config: dict[str, str],
        referenced_node_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/memory/ingest",
            json={
                "session_id": session_id,
                "user_text": user_text,
                "assistant_text": assistant_text,
                "tool_notes": tool_notes,
                "referenced_node_ids": referenced_node_ids or [],
                "llm": model_config,
            },
        )
