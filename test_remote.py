"""Exercise the real HTTP and stdio transports with an isolated SQLite archive."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import inspect
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import remote_mcp
import remote_server as gateway
import server
import store


class RemoteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "fake.sqlite3"
        with closing(store.connect(self.db, write=True)) as db:
            store.init(db)
            cid = store.put_conversation(db, "demo", "c", "Synthetic")
            self.ids = [store.put_message(db, cid, i, i, "user", "dialogue", i+1,
                                          "keyword " + '字"\n' * 3000, "demo.md", str(i))
                        for i in range(4)]
            db.commit()
        self.key = gateway.issue(self.root, "test", 20, 2400)
        self.key_file = self.root / "client.key"
        with os.fdopen(os.open(self.key_file, os.O_CREAT | os.O_WRONLY, 0o600), "w") as f:
            f.write(self.key + "\n")
        self.http = gateway.Gateway(self.root, self.db, 0)
        self.port = self.http.server_port
        self.addCleanup(self.http.server_close)
        thread = threading.Thread(target=self.http.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)
        self.env = {"HISTORY_SEARCH_URL": f"http://127.0.0.1:{self.port}",
                    "HISTORY_SEARCH_KEY_FILE": str(self.key_file)}

    def post(self, tool, args=None, *, key=None, status=200):
        headers = {"Content-Type": "application/json"}
        if key != "":
            headers["Authorization"] = "Bearer " + (self.key if key is None else key)
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.request("POST", "/" + tool, json.dumps(args or {}), headers)
            res = client.getresponse()
            self.assertEqual(res.status, status)
            body = res.read().decode()
            if status != 200:
                self.assertFalse(body)
                return
            self.assertLessEqual(len(body), 2400)
            return json.loads(body)

    def log(self):
        return [json.loads(line) for line in (self.root / "audit.jsonl").read_text().splitlines()]

    def test_auth_cli_and_revocation(self):
        def cli(*args):
            return subprocess.check_output([sys.executable, str(gateway.__file__),
                                            "--dir", str(self.root), *args], text=True)
        token = cli("issue", "new").strip()
        self.assertTrue(bool(token))
        self.assertFalse(token in cli("list") or token in (self.root / "new.json").read_text())
        self.assertEqual(stat.S_IMODE((self.root / "new.json").stat().st_mode), 0o600)
        self.post("archive_status", key="", status=401)
        self.post("archive_status", key="new." + "x"*43, status=401)
        self.post("archive_status", key=token)
        cli("revoke", "new")
        self.post("archive_status", key=token, status=401)
        self.post("archive_status")
        self.assertEqual([e["status"] for e in self.log()], [401, 401, 200, 401, 200])
        self.assertFalse(token in str(self.log()))

    def test_rate_per_key_and_expiry(self):
        other = gateway.issue(self.root, "other", 1, 2400)
        self.post("archive_status", key=other)
        self.post("archive_status", key=other, status=429)
        self.post("archive_status")
        rate = gateway.RateLimit()
        with patch.object(gateway.time, "monotonic", side_effect=[0, 59.9, 60]):
            self.assertTrue(rate.admit("a", 1))
            self.assertFalse(rate.admit("a", 1))
            self.assertTrue(rate.admit("a", 1))

    def test_live_limits_and_simultaneous_requests(self):
        path = self.root / "test.json"
        self.post("archive_status")
        policy = gateway.settings(path)
        policy.update(max_chars=32, requests_per_minute=2)
        path.write_text(json.dumps(policy))
        self.post("archive_status", status=413)
        self.post("archive_status", status=429)

        token = gateway.issue(self.root, "concurrent", 1, 2400)
        barrier = threading.Barrier(4)

        def attempt(_):
            with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
                barrier.wait(timeout=5)
                client.request("POST", "/archive_status", "{}",
                               {"Content-Type": "application/json", "Authorization": "Bearer " + token})
                response = client.getresponse()
                response.read()
                return response.status

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sorted(pool.map(attempt, range(4))), [200, 429, 429, 429])
        self.assertEqual(len(self.log()), 7)

    def test_limits_and_continuations(self):
        first = self.post("search_history", {"query": "keyword"})
        self.assertTrue(first["truncated"])
        self.assertEqual(first["next_offset"], len(first["results"]))
        page = self.post("search_history", {"query": "keyword", "offset": first["next_offset"]})
        self.assertNotEqual(page["results"][0]["message_id"], first["results"][0]["message_id"])
        target = self.ids[2]
        context = self.post("read_context", {"message_id": target})
        self.assertEqual(context["messages"][0]["message_id"], target)
        self.assertTrue(context["messages"][0]["truncated"])
        record = self.post("read_message", {"message_id": target})
        self.assertEqual(record["next_start"], len(record["text"]))
        rest = self.post("read_message", {"message_id": target, "start": record["next_start"]})
        self.assertEqual(record["text"] + rest["text"], store.read_message(
            target, max_chars=rest["next_start"], path=self.db)["text"])
        tiny = gateway.issue(self.root, "tiny", 10, 32)
        for name, args in self.calls().items():
            self.post(name, args, key=tiny, status=413)

    def test_log_privacy_and_fail_closed(self):
        data = self.post("search_history", {"query": "keyword"})
        log = self.root / "audit.jsonl"
        event, = self.log()
        self.assertEqual(event["key_id"], "test")
        self.assertEqual(event["tool"], "search_history")
        self.assertTrue(event["time"])
        self.assertEqual(event["params"]["query"], {"chars": 7})
        self.assertEqual(event["chars"], len(gateway.encode(data)))
        self.assertFalse(self.key in log.read_text() or "keyword" in log.read_text())
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        log.chmod(0o644)
        self.post("archive_status", status=503)

    def test_strict_read_only_interface(self):
        for tool in gateway.TOOLS:
            self.assertEqual(inspect.signature(getattr(server, tool)),
                             inspect.signature(getattr(remote_mcp, tool)))
        for name in ("get_source", "refresh_history", "anything"):
            self.post(name, status=404)
        self.post("archive_status", {"path": str(self.db)}, status=400)
        self.post("read_context", {"message_id": self.ids[0], "before": True}, status=400)
        self.post("search_history", {"query": "q" * 17000}, status=413)
        self.post("read_message", status=400)
        (self.root / "test.json").chmod(0o644)
        self.post("archive_status", status=401)

    def test_client_protects_secret(self):
        with patch.dict(os.environ, self.env):
            self.key_file.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "0600"):
                remote_mcp.archive_status()
            self.key_file.chmod(0o600)
            os.environ["HISTORY_SEARCH_URL"] = "http://example.org"
            with self.assertRaisesRegex(RuntimeError, "HTTPS"):
                remote_mcp.archive_status()

    def calls(self):
        return {"search_history": {"query": "keyword"}, "archive_status": {},
                "read_message": {"message_id": self.ids[1]},
                "read_context": {"message_id": self.ids[1]}}

    def test_stdio_tools_and_offline(self):
        async def exercise():
            params = StdioServerParameters(command=sys.executable, args=[remote_mcp.__file__], env=self.env)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    self.assertEqual({t.name for t in tools}, set(self.calls()))
                    for name, args in self.calls().items():
                        result = await session.call_tool(name, args)
                        self.assertFalse(result.isError)
                        self.assertLessEqual(len(result.content[0].text), 2400)
                        self.assertTrue(json.loads(result.content[0].text))
                    (self.root / "test.json").unlink()
                    denied = await session.call_tool("archive_status", {})
                    self.assertTrue(denied.isError)
                    self.assertIn("revoked", denied.content[0].text)
                    self.http.shutdown()
                    self.http.server_close()
                    for name, args in self.calls().items():
                        result = await session.call_tool(name, args)
                        self.assertTrue(result.isError)
                        self.assertIn(remote_mcp.OFFLINE, result.content[0].text)
        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
