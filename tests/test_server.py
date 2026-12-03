import asyncio
import json
import os
import sys
import tempfile
import unittest

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from roblox_opencloud_mcp import server  # noqa: E402
from roblox_opencloud_mcp.client import OpenCloudClient, OpenCloudError  # noqa: E402
from roblox_opencloud_mcp.server import ToolError  # noqa: E402


class Recorder:
    """Fake Roblox: records every request and answers from a routing function."""

    def __init__(self, router):
        self.requests = []
        self.router = router

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.router(request)


def ok(data=None, status=200):
    return lambda request: httpx.Response(status, json=data if data is not None else {})


def make(router, **kw):
    rec = Recorder(router)
    client = OpenCloudClient("test-key", transport=httpx.MockTransport(rec), poll_interval=0, **kw)
    return client, rec


def run(coro):
    return asyncio.run(coro)


class ClientPathTests(unittest.TestCase):
    def test_api_key_header_and_universe(self):
        c, rec = make(ok({"path": "universes/1"}))
        run(c.get_universe(1))
        r = rec.requests[0]
        self.assertEqual(r.headers["x-api-key"], "test-key")
        self.assertEqual(r.method, "GET")
        self.assertEqual(r.url.path, "/cloud/v2/universes/1")

    def test_entry_paths_encode_names_and_scopes(self):
        c, rec = make(ok({}))
        run(c.get_entry(1, "Player Data", "Player_1/x"))
        run(c.get_entry(1, "PlayerData", "k", scope="season2"))
        self.assertEqual(rec.requests[0].url.raw_path.decode(),
                         "/cloud/v2/universes/1/data-stores/Player%20Data/entries/Player_1%2Fx")
        self.assertEqual(rec.requests[1].url.path, "/cloud/v2/universes/1/data-stores/PlayerData/scopes/season2/entries/k")

    def test_set_entry_patch_allow_missing(self):
        c, rec = make(ok({}))
        run(c.set_entry(5, "DS", "key", {"Coins": 10}, user_ids=[42]))
        r = rec.requests[0]
        self.assertEqual(r.method, "PATCH")
        self.assertEqual(r.url.params["allowMissing"], "true")
        self.assertEqual(json.loads(r.content), {"value": {"Coins": 10}, "users": ["users/42"]})

    def test_list_with_prefix_filter(self):
        c, rec = make(ok({"dataStoreEntries": []}))
        run(c.list_entries(5, "DS", prefix="Player_"))
        self.assertEqual(rec.requests[0].url.params["filter"], 'id.startsWith("Player_")')
        self.assertNotIn("pageToken", rec.requests[0].url.params)

    def test_increment_and_delete(self):
        c, rec = make(ok({}))
        run(c.increment_entry(5, "DS", "k", 3))
        run(c.delete_entry(5, "DS", "k"))
        self.assertTrue(rec.requests[0].url.path.endswith("/entries/k:increment"))
        self.assertEqual(json.loads(rec.requests[0].content), {"amount": 3})
        self.assertEqual(rec.requests[1].method, "DELETE")

    def test_leaderboard_order(self):
        c, rec = make(ok({}))
        run(c.list_ordered_entries(5, "Wins", descending=True, page_size=10))
        r = rec.requests[0]
        self.assertEqual(r.url.path, "/cloud/v2/universes/5/ordered-data-stores/Wins/scopes/global/entries")
        self.assertEqual(r.url.params["orderBy"], "value desc")

    def test_ban_and_unban_bodies(self):
        c, rec = make(ok({}))
        run(c.set_ban(5, 99, True, duration_seconds=3600, display_reason="Exploiting"))
        run(c.set_ban(5, 99, False))
        ban = json.loads(rec.requests[0].content)["gameJoinRestriction"]
        self.assertEqual(rec.requests[0].url.path, "/cloud/v2/universes/5/user-restrictions/99")
        self.assertEqual(ban["active"], True)
        self.assertEqual(ban["duration"], "3600s")
        self.assertEqual(ban["displayReason"], "Exploiting")
        self.assertEqual(json.loads(rec.requests[1].content), {"gameJoinRestriction": {"active": False}})

    def test_message_and_restart(self):
        c, rec = make(ok({}))
        run(c.publish_message(5, "news", "hi"))
        run(c.restart_servers(5, close_all_versions=True, place_ids=[7]))
        self.assertEqual(rec.requests[0].url.path, "/cloud/v2/universes/5:publishMessage")
        self.assertEqual(json.loads(rec.requests[0].content), {"topic": "news", "message": "hi"})
        self.assertEqual(json.loads(rec.requests[1].content), {"closeAllVersions": True, "placeIds": [7]})

    def test_publish_place_content_types(self):
        c, rec = make(ok({"versionNumber": 12}))
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "game.rbxlx")
            with open(p, "wb") as fh:
                fh.write(b"<roblox/>")
            out = run(c.publish_place(5, 7, p, publish=False))
            self.assertEqual(out["versionNumber"], 12)
            r = rec.requests[0]
            self.assertEqual(r.url.path, "/universes/v1/5/places/7/versions")
            self.assertEqual(r.url.params["versionType"], "Saved")
            self.assertEqual(r.headers["content-type"], "application/xml")
            self.assertEqual(r.content, b"<roblox/>")
            txt = os.path.join(d, "notes.txt")
            with open(txt, "w") as fh:
                fh.write("x")
            with self.assertRaises(ValueError):
                run(c.publish_place(5, 7, txt))
            with self.assertRaises(FileNotFoundError):
                run(c.publish_place(5, 7, os.path.join(d, "missing.rbxl")))

    def test_game_pass_multipart(self):
        c, rec = make(ok({"gamePassId": 1}))
        run(c.create_game_pass(5, "VIP", "Double coins", price=199))
        r = rec.requests[0]
        self.assertEqual(r.url.path, "/game-passes/v1/universes/5/game-passes")
        self.assertTrue(r.headers["content-type"].startswith("multipart/form-data"))
        body = r.content.decode()
        self.assertIn('name="name"', body)
        self.assertIn("VIP", body)
        self.assertIn('name="price"', body)
        self.assertIn("199", body)
        with self.assertRaises(ValueError):
            run(c.update_developer_product(5, 3))

    def test_luau_polls_until_complete_and_reads_logs(self):
        states = iter(["QUEUED", "PROCESSING", "COMPLETE"])
        task_path = "universes/5/places/7/versions/3/luau-execution-sessions/s/tasks/t"

        def router(request):
            if request.url.path.endswith("/logs"):
                return httpx.Response(200, json={"luauExecutionSessionTaskLogs": [{"messages": ["hello"]}]})
            state = next(states)
            body = {"path": task_path, "state": state}
            if state == "COMPLETE":
                body["output"] = {"results": [42]}
            return httpx.Response(200, json=body)

        c, rec = make(router)
        out = run(c.run_luau(5, 7, "print('hello') return 42"))
        self.assertEqual(out["state"], "COMPLETE")
        self.assertEqual(out["results"], [42])
        self.assertEqual(out["logs"], ["hello"])
        first = rec.requests[0]
        self.assertEqual(first.url.path, "/cloud/v2/universes/5/places/7/luau-execution-session-tasks")
        self.assertEqual(json.loads(first.content)["timeout"], "60s")
        self.assertEqual(rec.requests[1].url.path, "/cloud/v2/" + task_path)

    def test_errors_have_hints_and_429_retries(self):
        calls = {"n": 0}

        def router(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, headers={"retry-after": "0"})
            return httpx.Response(403, json={"message": "Insufficient scope"})

        c, _ = make(router)
        with self.assertRaises(OpenCloudError) as cm:
            run(c.get_universe(1))
        self.assertIn("403", str(cm.exception))
        self.assertIn("Insufficient scope", str(cm.exception))
        self.assertIn("permission", str(cm.exception))
        self.assertEqual(calls["n"], 2)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        os.environ["ROBLOX_UNIVERSE_ID"] = "5"
        os.environ.pop("ROBLOX_MCP_READ_ONLY", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        server.set_client(None)

    def test_all_tools_registered_with_annotations(self):
        tools = run(server.mcp.list_tools())
        names = {t.name for t in tools}
        self.assertGreaterEqual(len(names), 23)
        by_name = {t.name: t for t in tools}
        self.assertTrue(by_name["get_data_store_entry"].annotations.read_only_hint)
        self.assertTrue(by_name["ban_player"].annotations.destructive_hint)

    def test_tool_uses_default_universe(self):
        c, rec = make(ok({"value": 1}))
        server.set_client(c)
        out = run(server.get_data_store_entry("DS", "k"))
        self.assertEqual(json.loads(out), {"value": 1})
        self.assertEqual(rec.requests[0].url.path, "/cloud/v2/universes/5/data-stores/DS/entries/k")

    def test_read_only_blocks_writes_but_not_reads(self):
        os.environ["ROBLOX_MCP_READ_ONLY"] = "1"
        c, rec = make(ok({}))
        server.set_client(c)
        with self.assertRaisesRegex(ToolError, "read-only"):
            run(server.ban_player(1, "x"))
        with self.assertRaisesRegex(ToolError, "read-only"):
            run(server.set_data_store_entry("DS", "k", "1"))
        run(server.list_bans())
        self.assertEqual(len(rec.requests), 1)

    def test_bad_json_and_big_message(self):
        c, rec = make(ok({}))
        server.set_client(c)
        with self.assertRaisesRegex(ToolError, "not valid JSON"):
            run(server.set_data_store_entry("DS", "k", "{oops"))
        with self.assertRaisesRegex(ToolError, "1 KB"):
            run(server.publish_message("t", "x" * 2000))
        self.assertEqual(rec.requests, [])

    def test_api_error_is_returned_as_text(self):
        c, _ = make(ok({"message": "NOT_FOUND"}, status=404))
        server.set_client(c)
        with self.assertRaises(ToolError) as cm:
            run(server.get_ban(1))
        self.assertIn("404", str(cm.exception))
        self.assertIn("universe id", str(cm.exception))

    def test_missing_universe_is_explained(self):
        os.environ.pop("ROBLOX_UNIVERSE_ID")
        server.set_client(make(ok({}))[0])
        with self.assertRaises(ToolError) as cm:
            run(server.list_game_passes())
        self.assertIn("ROBLOX_UNIVERSE_ID", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
