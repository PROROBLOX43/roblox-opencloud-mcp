"""MCP server exposing Roblox Open Cloud to AI assistants (Claude, Cursor, VS Code, ...).

Configuration (environment variables):
  ROBLOX_API_KEY        required. An Open Cloud API key from Creator Hub.
  ROBLOX_UNIVERSE_ID    optional default universe (experience) id, so tools don't need it every time.
  ROBLOX_PLACE_ID       optional default place id (for run_luau / publish_place).
  ROBLOX_MCP_READ_ONLY  set to 1 to disable every tool that changes anything.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, List, Optional

from .client import OpenCloudClient, OpenCloudError

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]

try:
    from mcp.types import ToolAnnotations
except ImportError:  # very old mcp
    ToolAnnotations = None  # type: ignore[assignment]

INSTRUCTIONS = """Tools for managing a live Roblox experience through Open Cloud.
- A universe id is the experience id, NOT the place id. Most tools fall back to ROBLOX_UNIVERSE_ID.
- Data store values are JSON. Read an entry before overwriting it, and tell the user what will change.
- Bans, deletes, restarts, publishing and price changes affect real players: confirm with the user first."""

logging.getLogger("httpx").setLevel(logging.WARNING)

mcp = _Server(name="roblox-opencloud", instructions=INSTRUCTIONS)

_client: Optional[OpenCloudClient] = None


def _get_client() -> OpenCloudClient:
    global _client
    if _client is None:
        _client = OpenCloudClient(os.environ.get("ROBLOX_API_KEY", ""))
    return _client


def set_client(client: Optional[OpenCloudClient]) -> None:
    """Swap the client (used by tests)."""
    global _client
    _client = client


def read_only() -> bool:
    return os.environ.get("ROBLOX_MCP_READ_ONLY", "").strip().lower() in ("1", "true", "yes")


def _universe(universe_id: Optional[int]) -> int:
    value = universe_id or os.environ.get("ROBLOX_UNIVERSE_ID")
    if not value:
        raise ToolError("No universe id given and ROBLOX_UNIVERSE_ID is not set. "
                         "Find it in Creator Hub > your experience > ... > Copy Universe ID.")
    return int(value)


def _place(place_id: Optional[int]) -> int:
    value = place_id or os.environ.get("ROBLOX_PLACE_ID")
    if not value:
        raise ToolError("No place id given and ROBLOX_PLACE_ID is not set.")
    return int(value)


def _guard_write() -> None:
    if read_only():
        raise ToolError("This server is in read-only mode (ROBLOX_MCP_READ_ONLY=1). "
                              "Writes are disabled.")


def _out(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


def _ann(read: bool, destructive: bool = False, idempotent: bool = False):
    if ToolAnnotations is None:
        return None
    return ToolAnnotations(readOnlyHint=read, destructiveHint=destructive, idempotentHint=idempotent,
                           openWorldHint=True)


async def _call(coro) -> str:
    """Run a client call; Roblox errors and bad input go back to the AI as readable tool errors."""
    try:
        return _out(await coro)
    except (OpenCloudError, FileNotFoundError, ValueError) as e:
        raise ToolError(str(e)) from e


# ---------------------------------------------------------------- experience

@mcp.tool(annotations=_ann(True))
async def get_experience(universe_id: Optional[int] = None) -> str:
    """Get an experience's settings (name, visibility, voice/private servers, etc.)."""
    return await _call(_get_client().get_universe(_universe(universe_id)))


@mcp.tool(annotations=_ann(False, destructive=True))
async def restart_servers(close_all_versions: bool = False, place_ids: Optional[List[int]] = None,
                          universe_id: Optional[int] = None) -> str:
    """Restart live servers after an update ("Migrate to latest update").
    By default only servers running an old version restart; close_all_versions=True restarts every server."""
    _guard_write()
    return await _call(_get_client().restart_servers(_universe(universe_id), close_all_versions, place_ids))


@mcp.tool(annotations=_ann(False))
async def publish_message(topic: str, message: str, universe_id: Optional[int] = None) -> str:
    """Send a MessagingService message to every live server (e.g. an announcement or a config refresh).
    Servers receive it with MessagingService:SubscribeAsync(topic). Max 1 KB."""
    _guard_write()
    if len(message.encode()) > 1024:
        raise ToolError("Message is larger than Roblox's 1 KB limit.")
    return await _call(_get_client().publish_message(_universe(universe_id), topic, message))


# ---------------------------------------------------------------- data stores

@mcp.tool(annotations=_ann(True))
async def list_data_stores(prefix: str = "", page_token: Optional[str] = None,
                           universe_id: Optional[int] = None) -> str:
    """List the experience's standard data stores, optionally only names starting with prefix."""
    return await _call(_get_client().list_data_stores(_universe(universe_id), prefix, page_token=page_token))


@mcp.tool(annotations=_ann(True))
async def list_data_store_keys(data_store: str, prefix: str = "", scope: str = "global",
                               page_token: Optional[str] = None, universe_id: Optional[int] = None) -> str:
    """List keys in a data store (e.g. prefix "Player_" to find player saves)."""
    return await _call(_get_client().list_entries(_universe(universe_id), data_store, scope, prefix,
                                                  page_token=page_token))


@mcp.tool(annotations=_ann(True))
async def get_data_store_entry(data_store: str, key: str, scope: str = "global",
                               universe_id: Optional[int] = None) -> str:
    """Read one data store entry (value, revision, attributes, user ids)."""
    return await _call(_get_client().get_entry(_universe(universe_id), data_store, key, scope))


@mcp.tool(annotations=_ann(False, destructive=True, idempotent=True))
async def set_data_store_entry(data_store: str, key: str, value_json: str, scope: str = "global",
                               user_ids: Optional[List[int]] = None, universe_id: Optional[int] = None) -> str:
    """Create or overwrite a data store entry. value_json must be valid JSON, e.g. '{"Coins": 500}'.
    Overwrites the whole value: read it first and change only what the user asked for.
    Don't edit a player's save while they're in game; their server will overwrite it."""
    _guard_write()
    try:
        value = json.loads(value_json)
    except json.JSONDecodeError as e:
        raise ToolError(f"value_json is not valid JSON: {e}") from e
    return await _call(_get_client().set_entry(_universe(universe_id), data_store, key, value, scope, user_ids))


@mcp.tool(annotations=_ann(False))
async def increment_data_store_entry(data_store: str, key: str, amount: float, scope: str = "global",
                                     universe_id: Optional[int] = None) -> str:
    """Add amount to a numeric data store entry (creates it at amount if missing)."""
    _guard_write()
    return await _call(_get_client().increment_entry(_universe(universe_id), data_store, key, amount, scope))


@mcp.tool(annotations=_ann(False, destructive=True))
async def delete_data_store_entry(data_store: str, key: str, scope: str = "global",
                                  universe_id: Optional[int] = None) -> str:
    """Delete a data store entry (Roblox keeps old revisions for 30 days)."""
    _guard_write()
    return await _call(_get_client().delete_entry(_universe(universe_id), data_store, key, scope))


@mcp.tool(annotations=_ann(True))
async def list_data_store_entry_revisions(data_store: str, key: str, scope: str = "global",
                                          universe_id: Optional[int] = None) -> str:
    """List previous revisions of an entry, e.g. to see what a player's save looked like before a bug."""
    return await _call(_get_client().list_entry_revisions(_universe(universe_id), data_store, key, scope))


@mcp.tool(annotations=_ann(True))
async def get_leaderboard(ordered_data_store: str, scope: str = "global", top: int = 25,
                          ascending: bool = False, universe_id: Optional[int] = None) -> str:
    """Read the top entries of an OrderedDataStore (a leaderboard), highest first by default."""
    top = max(1, min(int(top), 100))
    return await _call(_get_client().list_ordered_entries(_universe(universe_id), ordered_data_store, scope,
                                                          descending=not ascending, page_size=top))


# ---------------------------------------------------------------- moderation

@mcp.tool(annotations=_ann(False, destructive=True, idempotent=True))
async def ban_player(user_id: int, display_reason: str, private_reason: str = "",
                     duration_hours: Optional[float] = None, exclude_alt_accounts: bool = False,
                     universe_id: Optional[int] = None) -> str:
    """Ban a player from the whole experience. duration_hours=None means permanent.
    display_reason is shown to the player; private_reason is only for your team.
    Alt accounts are banned too unless exclude_alt_accounts=True."""
    _guard_write()
    seconds = int(duration_hours * 3600) if duration_hours else None
    return await _call(_get_client().set_ban(_universe(universe_id), user_id, True, duration_seconds=seconds,
                                             display_reason=display_reason, private_reason=private_reason,
                                             exclude_alt_accounts=exclude_alt_accounts))


@mcp.tool(annotations=_ann(False, idempotent=True))
async def unban_player(user_id: int, universe_id: Optional[int] = None) -> str:
    """Lift a player's ban."""
    _guard_write()
    return await _call(_get_client().set_ban(_universe(universe_id), user_id, False))


@mcp.tool(annotations=_ann(True))
async def get_ban(user_id: int, universe_id: Optional[int] = None) -> str:
    """Check whether a player is banned, for how long and why."""
    return await _call(_get_client().get_ban(_universe(universe_id), user_id))


@mcp.tool(annotations=_ann(True))
async def list_bans(page_token: Optional[str] = None, universe_id: Optional[int] = None) -> str:
    """List banned players in the experience."""
    return await _call(_get_client().list_bans(_universe(universe_id), page_token=page_token))


# ---------------------------------------------------------------- places / luau

@mcp.tool(annotations=_ann(False, destructive=True))
async def publish_place(file_path: str, place_id: Optional[int] = None, publish: bool = True,
                        universe_id: Optional[int] = None) -> str:
    """Upload a .rbxl/.rbxlx file to a place. publish=True makes it live; False only saves a version."""
    _guard_write()
    return await _call(_get_client().publish_place(_universe(universe_id), _place(place_id), file_path, publish))


@mcp.tool(annotations=_ann(False))
async def run_luau(script: str, place_id: Optional[int] = None, version: Optional[int] = None,
                   timeout_seconds: int = 60, universe_id: Optional[int] = None) -> str:
    """Run a Luau script in a headless copy of the place on Roblox's servers and return its results and prints.
    Great for checking the place (count parts, find scripts, validate config) or running tests.
    The script runs like a server Script; `return` values come back as results.
    It can't affect live servers, but it CAN read and write DataStores, so treat writes with care."""
    _guard_write()
    return await _call(_get_client().run_luau(_universe(universe_id), _place(place_id), script,
                                              timeout_seconds=timeout_seconds, version=version))


# ---------------------------------------------------------------- monetization

@mcp.tool(annotations=_ann(True))
async def list_game_passes(page_token: Optional[str] = None, universe_id: Optional[int] = None) -> str:
    """List the experience's game passes with prices and sale status."""
    return await _call(_get_client().list_game_passes(_universe(universe_id), page_token=page_token))


@mcp.tool(annotations=_ann(True))
async def list_developer_products(page_token: Optional[str] = None, universe_id: Optional[int] = None) -> str:
    """List the experience's developer products with prices and sale status."""
    return await _call(_get_client().list_developer_products(_universe(universe_id), page_token=page_token))


@mcp.tool(annotations=_ann(False))
async def create_game_pass(name: str, price: Optional[int] = None, description: str = "",
                           for_sale: bool = True, universe_id: Optional[int] = None) -> str:
    """Create a game pass (price in Robux). Add the icon afterwards in Creator Hub."""
    _guard_write()
    return await _call(_get_client().create_game_pass(_universe(universe_id), name, description, price, for_sale))


@mcp.tool(annotations=_ann(False, idempotent=True))
async def update_game_pass(game_pass_id: int, name: Optional[str] = None, description: Optional[str] = None,
                           price: Optional[int] = None, for_sale: Optional[bool] = None,
                           universe_id: Optional[int] = None) -> str:
    """Change a game pass's name, description, price or sale status."""
    _guard_write()
    return await _call(_get_client().update_game_pass(_universe(universe_id), game_pass_id, name, description,
                                                      price, for_sale))


@mcp.tool(annotations=_ann(False))
async def create_developer_product(name: str, price: Optional[int] = None, description: str = "",
                                   for_sale: bool = True, universe_id: Optional[int] = None) -> str:
    """Create a developer product (e.g. "500 Coins") priced in Robux."""
    _guard_write()
    return await _call(_get_client().create_developer_product(_universe(universe_id), name, description, price,
                                                              for_sale))


@mcp.tool(annotations=_ann(False, idempotent=True))
async def update_developer_product(product_id: int, name: Optional[str] = None, description: Optional[str] = None,
                                   price: Optional[int] = None, for_sale: Optional[bool] = None,
                                   universe_id: Optional[int] = None) -> str:
    """Change a developer product's name, description, price or sale status."""
    _guard_write()
    return await _call(_get_client().update_developer_product(_universe(universe_id), product_id, name,
                                                              description, price, for_sale))


def main() -> None:
    if not os.environ.get("ROBLOX_API_KEY"):
        raise SystemExit("ROBLOX_API_KEY is not set. Create a key in Creator Hub > Open Cloud > API Keys.")
    mcp.run()


if __name__ == "__main__":
    main()
