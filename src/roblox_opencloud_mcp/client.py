"""Async client for the Roblox Open Cloud endpoints this server exposes.

Endpoint paths and payloads follow Roblox's official OpenAPI description
(https://create.roblox.com/docs/cloud/openapi.json). Every method returns the
decoded JSON from Roblox so the AI client sees exactly what Roblox said.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from urllib.parse import quote

import httpx

BASE_URL = "https://apis.roblox.com"
TERMINAL_TASK_STATES = {"COMPLETE", "FAILED", "CANCELLED"}


class OpenCloudError(Exception):
    """Roblox returned an error. The message includes Roblox's own explanation."""

    def __init__(self, status: int, message: str, hint: str = ""):
        self.status = status
        text = f"Roblox Open Cloud error {status}: {message}"
        if hint:
            text += f"\nHint: {hint}"
        super().__init__(text)


_HINTS = {
    401: "The API key is missing, wrong or expired. Check ROBLOX_API_KEY.",
    403: "The API key doesn't have permission for this. In Creator Hub > Open Cloud > API Keys, "
         "add the needed API system and operations for this experience, and check the key's IP allow-list.",
    404: "Not found. Check the universe id (not the place id!), data store name and key.",
    429: "Rate limited by Roblox. Wait a few seconds and try again.",
}


def _seg(value: Any) -> str:
    """URL-encode one path segment (data store names and keys can contain anything)."""
    return quote(str(value), safe="")


class OpenCloudClient:
    def __init__(self, api_key: str, *, base_url: str = BASE_URL,
                 transport: Optional[httpx.AsyncBaseTransport] = None, timeout: float = 30.0,
                 poll_interval: float = 2.0):
        if not api_key:
            raise ValueError("An Open Cloud API key is required (set ROBLOX_API_KEY).")
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"x-api-key": api_key, "User-Agent": "roblox-opencloud-mcp"},
            timeout=timeout,
            transport=transport,
        )
        self.poll_interval = poll_interval

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core

    async def _request(self, method: str, path: str, *, params: Optional[Dict[str, Any]] = None,
                       json_body: Any = None, content: Optional[bytes] = None,
                       headers: Optional[Dict[str, str]] = None,
                       data: Optional[Dict[str, Any]] = None, files: Any = None) -> Any:
        if params:
            params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(3):
            resp = await self._http.request(method, path, params=params, json=json_body, content=content,
                                            headers=headers, data=data, files=files)
            if resp.status_code == 429 and attempt < 2:
                retry_after = resp.headers.get("retry-after")
                await asyncio.sleep(float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt)
                continue
            break
        if resp.status_code >= 400:
            try:
                body = resp.json()
                message = body.get("message") or body.get("errors") or body
            except ValueError:
                message = resp.text[:500] or resp.reason_phrase
            raise OpenCloudError(resp.status_code, json.dumps(message) if not isinstance(message, str) else message,
                                 _HINTS.get(resp.status_code, ""))
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {"raw": resp.text}

    # ------------------------------------------------------------------ universe

    async def get_universe(self, universe_id: int) -> Any:
        return await self._request("GET", f"/cloud/v2/universes/{universe_id}")

    async def restart_servers(self, universe_id: int, close_all_versions: bool = False,
                              place_ids: Optional[Iterable[int]] = None) -> Any:
        body: Dict[str, Any] = {"closeAllVersions": close_all_versions}
        if place_ids:
            body["placeIds"] = [int(p) for p in place_ids]
        return await self._request("POST", f"/cloud/v2/universes/{universe_id}:restartServers", json_body=body)

    async def publish_message(self, universe_id: int, topic: str, message: str) -> Any:
        return await self._request("POST", f"/cloud/v2/universes/{universe_id}:publishMessage",
                                   json_body={"topic": topic, "message": message})

    # ------------------------------------------------------------------ data stores

    @staticmethod
    def _entries_base(universe_id: int, data_store: str, scope: str) -> str:
        base = f"/cloud/v2/universes/{universe_id}/data-stores/{_seg(data_store)}"
        if scope and scope != "global":
            base += f"/scopes/{_seg(scope)}"
        return base + "/entries"

    async def list_data_stores(self, universe_id: int, prefix: str = "", page_size: int = 100,
                               page_token: Optional[str] = None) -> Any:
        flt = f'id.startsWith("{prefix}")' if prefix else None
        return await self._request("GET", f"/cloud/v2/universes/{universe_id}/data-stores",
                                   params={"maxPageSize": page_size, "pageToken": page_token, "filter": flt})

    async def list_entries(self, universe_id: int, data_store: str, scope: str = "global", prefix: str = "",
                           page_size: int = 100, page_token: Optional[str] = None) -> Any:
        flt = f'id.startsWith("{prefix}")' if prefix else None
        return await self._request("GET", self._entries_base(universe_id, data_store, scope),
                                   params={"maxPageSize": page_size, "pageToken": page_token, "filter": flt})

    async def get_entry(self, universe_id: int, data_store: str, key: str, scope: str = "global") -> Any:
        return await self._request("GET", f"{self._entries_base(universe_id, data_store, scope)}/{_seg(key)}")

    async def set_entry(self, universe_id: int, data_store: str, key: str, value: Any, scope: str = "global",
                        user_ids: Optional[Iterable[int]] = None) -> Any:
        body: Dict[str, Any] = {"value": value}
        if user_ids:
            body["users"] = [f"users/{int(u)}" for u in user_ids]
        return await self._request("PATCH", f"{self._entries_base(universe_id, data_store, scope)}/{_seg(key)}",
                                   params={"allowMissing": "true"}, json_body=body)

    async def increment_entry(self, universe_id: int, data_store: str, key: str, amount: float,
                              scope: str = "global") -> Any:
        return await self._request(
            "POST", f"{self._entries_base(universe_id, data_store, scope)}/{_seg(key)}:increment",
            json_body={"amount": amount})

    async def delete_entry(self, universe_id: int, data_store: str, key: str, scope: str = "global") -> Any:
        return await self._request("DELETE", f"{self._entries_base(universe_id, data_store, scope)}/{_seg(key)}")

    async def list_entry_revisions(self, universe_id: int, data_store: str, key: str, scope: str = "global",
                                   page_size: int = 20) -> Any:
        return await self._request(
            "GET", f"{self._entries_base(universe_id, data_store, scope)}/{_seg(key)}:listRevisions",
            params={"maxPageSize": page_size})

    async def list_ordered_entries(self, universe_id: int, data_store: str, scope: str = "global",
                                   descending: bool = True, page_size: int = 25,
                                   page_token: Optional[str] = None) -> Any:
        path = (f"/cloud/v2/universes/{universe_id}/ordered-data-stores/{_seg(data_store)}"
                f"/scopes/{_seg(scope)}/entries")
        return await self._request("GET", path, params={
            "maxPageSize": page_size, "pageToken": page_token, "orderBy": "value desc" if descending else "value"})

    # ------------------------------------------------------------------ moderation

    async def get_ban(self, universe_id: int, user_id: int) -> Any:
        return await self._request("GET", f"/cloud/v2/universes/{universe_id}/user-restrictions/{int(user_id)}")

    async def list_bans(self, universe_id: int, page_size: int = 50, page_token: Optional[str] = None) -> Any:
        return await self._request("GET", f"/cloud/v2/universes/{universe_id}/user-restrictions",
                                   params={"maxPageSize": page_size, "pageToken": page_token})

    async def set_ban(self, universe_id: int, user_id: int, active: bool, *, duration_seconds: Optional[int] = None,
                      display_reason: str = "", private_reason: str = "", exclude_alt_accounts: bool = False) -> Any:
        restriction: Dict[str, Any] = {"active": active}
        if active:
            restriction.update({
                "displayReason": display_reason or "You are banned from this experience.",
                "privateReason": private_reason or "Banned via roblox-opencloud-mcp",
                "excludeAltAccounts": exclude_alt_accounts,
            })
            if duration_seconds:
                restriction["duration"] = f"{int(duration_seconds)}s"
        return await self._request(
            "PATCH", f"/cloud/v2/universes/{universe_id}/user-restrictions/{int(user_id)}",
            json_body={"gameJoinRestriction": restriction})

    # ------------------------------------------------------------------ places / luau

    async def publish_place(self, universe_id: int, place_id: int, file_path: str, publish: bool = True) -> Any:
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"No such place file: {path}")
        suffix = path.suffix.lower()
        if suffix not in (".rbxl", ".rbxlx"):
            raise ValueError("Place file must be .rbxl or .rbxlx")
        content_type = "application/xml" if suffix == ".rbxlx" else "application/octet-stream"
        return await self._request(
            "POST", f"/universes/v1/{universe_id}/places/{place_id}/versions",
            params={"versionType": "Published" if publish else "Saved"},
            content=path.read_bytes(), headers={"Content-Type": content_type})

    async def run_luau(self, universe_id: int, place_id: int, script: str, timeout_seconds: int = 60,
                       version: Optional[int] = None, wait: bool = True, max_wait: float = 300.0) -> Dict[str, Any]:
        base = f"/cloud/v2/universes/{universe_id}/places/{place_id}"
        if version:
            base += f"/versions/{int(version)}"
        task = await self._request("POST", f"{base}/luau-execution-session-tasks",
                                   json_body={"script": script, "timeout": f"{int(timeout_seconds)}s"})
        if not wait:
            return task
        waited = 0.0
        while task.get("state") not in TERMINAL_TASK_STATES and waited < max_wait:
            await asyncio.sleep(self.poll_interval)
            waited += self.poll_interval
            task = await self._request("GET", f"/cloud/v2/{task['path']}")
        result: Dict[str, Any] = {
            "state": task.get("state"),
            "results": (task.get("output") or {}).get("results"),
            "error": task.get("error"),
            "path": task.get("path"),
        }
        if task.get("state") in TERMINAL_TASK_STATES:
            try:
                logs = await self._request("GET", f"/cloud/v2/{task['path']}/logs")
                lines = []
                for chunk in logs.get("luauExecutionSessionTaskLogs", []):
                    lines.extend(chunk.get("messages", []))
                result["logs"] = lines
            except OpenCloudError:
                result["logs"] = []
        else:
            result["note"] = f"Still running after {max_wait:.0f}s; check later with the task path."
        return result

    # ------------------------------------------------------------------ monetization

    async def list_game_passes(self, universe_id: int, page_size: int = 50, page_token: Optional[str] = None) -> Any:
        return await self._request("GET", f"/game-passes/v1/universes/{universe_id}/game-passes/creator",
                                   params={"pageSize": page_size, "pageToken": page_token})

    async def list_developer_products(self, universe_id: int, page_size: int = 50,
                                      page_token: Optional[str] = None) -> Any:
        return await self._request("GET", f"/developer-products/v2/universes/{universe_id}/developer-products/creator",
                                   params={"pageSize": page_size, "pageToken": page_token})

    @staticmethod
    def _product_form(name: Optional[str], description: Optional[str], price: Optional[int],
                      for_sale: Optional[bool]) -> Dict[str, str]:
        form: Dict[str, str] = {}
        if name is not None:
            form["name"] = name
        if description is not None:
            form["description"] = description
        if price is not None:
            form["price"] = str(int(price))
        if for_sale is not None:
            form["isForSale"] = "true" if for_sale else "false"
        return form

    async def create_game_pass(self, universe_id: int, name: str, description: str = "",
                               price: Optional[int] = None, for_sale: bool = True) -> Any:
        form = self._product_form(name, description, price, for_sale)
        # multipart/form-data, as the API requires
        return await self._request("POST", f"/game-passes/v1/universes/{universe_id}/game-passes",
                                   files={k: (None, v) for k, v in form.items()})

    async def update_game_pass(self, universe_id: int, game_pass_id: int, name: Optional[str] = None,
                               description: Optional[str] = None, price: Optional[int] = None,
                               for_sale: Optional[bool] = None) -> Any:
        form = self._product_form(name, description, price, for_sale)
        if not form:
            raise ValueError("Nothing to update: give a name, description, price or for_sale.")
        return await self._request("PATCH", f"/game-passes/v1/universes/{universe_id}/game-passes/{int(game_pass_id)}",
                                   files={k: (None, v) for k, v in form.items()})

    async def create_developer_product(self, universe_id: int, name: str, description: str = "",
                                       price: Optional[int] = None, for_sale: bool = True) -> Any:
        form = self._product_form(name, description, price, for_sale)
        return await self._request("POST", f"/developer-products/v2/universes/{universe_id}/developer-products",
                                   files={k: (None, v) for k, v in form.items()})

    async def update_developer_product(self, universe_id: int, product_id: int, name: Optional[str] = None,
                                       description: Optional[str] = None, price: Optional[int] = None,
                                       for_sale: Optional[bool] = None) -> Any:
        form = self._product_form(name, description, price, for_sale)
        if not form:
            raise ValueError("Nothing to update: give a name, description, price or for_sale.")
        return await self._request(
            "PATCH", f"/developer-products/v2/universes/{universe_id}/developer-products/{int(product_id)}",
            files={k: (None, v) for k, v in form.items()})
