"""Loopback read-only gateway and key management for history-search."""
import argparse
from collections import defaultdict, deque
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
import time

import remote_mcp
import store

TOOLS = {"search_history": store.search, "read_context": store.read_context,
         "read_message": store.read_message, "archive_status": store.stats}
NAME = re.compile(r"[a-zA-Z0-9_-]{1,40}")
DEFAULT_DIR = Path.home() / ".config/history-search/remote"


def check_private(info, mode):
    kind = stat.S_ISDIR if mode == 0o700 else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != mode):
        raise PermissionError(f"Expected private owner and mode {mode:04o}")


def key_path(directory, name):
    if not NAME.fullmatch(name):
        raise ValueError("Key name must be 1–40 letters, digits, underscores or dashes")
    return directory / (name + ".json")


def issue(directory, name, rpm, max_chars):
    if rpm < 1 or max_chars < 1:
        raise ValueError("Limits must be positive")
    token = name + "." + secrets.token_urlsafe(32)
    data = {"sha256": hashlib.sha256(token.encode()).hexdigest(),
            "requests_per_minute": rpm, "max_chars": max_chars}
    fd = os.open(key_path(directory, name), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    return token


def settings(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        check_private(os.fstat(f.fileno()), 0o600)
        data = json.load(f)
    for field in ("requests_per_minute", "max_chars"):
        if type(data[field]) is not int or data[field] <= 0:
            raise ValueError("Invalid limit")
    return data


def authenticate(directory, header):
    scheme, _, token = header.partition(" ")
    name, _, secret = token.partition(".")
    if scheme.lower() != "bearer" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
        return None
    try:
        data = settings(key_path(directory, name))
        digest = hashlib.sha256(token.encode()).hexdigest()
        if secrets.compare_digest(data["sha256"], digest):
            return name, data
    except (OSError, KeyError, TypeError, ValueError):
        pass  # Missing, revoked and misconfigured keys all fail closed.
    return None


class RateLimit:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = defaultdict(deque)

    def admit(self, name, limit):
        with self.lock:
            now = time.monotonic()
            calls = self.calls[name]
            while calls and calls[0] <= now - 60:
                calls.popleft()
            if len(calls) >= limit:
                return False
            calls.append(now)
            return True


def arguments(tool, body):
    # Bind to the public signature only. In particular, store's path is never client input.
    args = json.loads(body.decode("utf-8"))
    if not isinstance(args, dict):
        raise ValueError
    sig = inspect.signature(getattr(remote_mcp, tool))
    bound = sig.bind(**args)
    for key, value in bound.arguments.items():
        if type(value) is not sig.parameters[key].annotation:
            raise ValueError
        if isinstance(value, str):
            value.encode("utf-8")  # Reject lone surrogates.
    bound.apply_defaults()
    return bound.arguments


def encode(data):
    # Count the full JSON text, including citations, escaping and MCP's indentation.
    return json.dumps(data, ensure_ascii=False, indent=2)


def limited(tool, args, result, cap):
    body = encode(result)
    if len(body) <= cap:
        return body
    result["truncated"] = True
    if tool == "search_history":
        hits = result["results"]
        while len(hits) > 1:
            hits.pop()
            result["next_offset"] = max(0, min(args["offset"], 10000)) + len(hits)
            body = encode(result)
            if len(body) <= cap:
                return body
        if not hits:
            return None
        item, field = hits[0], "excerpt"
    elif tool == "read_context":
        rows = result["messages"]
        while len(rows) > 1:
            center = next(i for i, r in enumerate(rows) if r["message_id"] == args["message_id"])
            rows.pop(0 if center > len(rows) - 1 - center else -1)
            body = encode(result)
            if len(body) <= cap:
                return body
        item, field = rows[0], "text"
    elif tool == "read_message":
        item, field = result, "text"
    else:
        return None

    # Keep a valid object with its source, flag and continuation, even for escaped text.
    text = item[field]
    item["truncated"] = True
    low, high, best = 1, len(text), None
    while low <= high:
        n = (low + high) // 2
        item[field] = text[:n]
        if tool == "read_message":
            item["next_start"] = item["start"] + n
        body = encode(result)
        if len(body) <= cap:
            best = body
            low = n + 1
        else:
            high = n - 1
    return best  # Too small for even one character with metadata: explicit 413.


class Gateway(ThreadingHTTPServer):
    def __init__(self, directory, db, port):
        self.directory = directory
        self.db = db
        self.rate = RateLimit()
        self.queries = threading.BoundedSemaphore(2)
        super().__init__(("127.0.0.1", port), Handler)

    def audit(self, event):
        path = self.directory / "audit.jsonl"
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags, 0o600), "w") as f:
            check_private(os.fstat(f.fileno()), 0o600)
            f.write(json.dumps(event) + "\n")


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def version_string(self):
        return "history-search/1"

    def log_message(self, *args):
        pass  # Never copy request lines, parameters or credentials to access logs.

    def query(self, event):
        server = self.server
        auth = authenticate(server.directory, self.headers.get("Authorization", ""))
        if not auth:
            return 401, ""
        event["key_id"], policy = auth
        if not server.rate.admit(event["key_id"], policy["requests_per_minute"]):
            return 429, ""
        tool = event["tool"]
        if not tool:
            return 404, ""
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 16384:
            return 413, ""
        if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
            return 400, ""
        raw = self.rfile.read(size)
        if len(raw) != size:
            return 400, ""
        args = arguments(tool, raw)
        event["params"] = {k: {"chars": len(v)} if isinstance(v, str) else v
                           for k, v in args.items()}
        if not server.queries.acquire(blocking=False):
            return 503, ""
        try:
            result = TOOLS[tool](path=server.db, **args)
            body = limited(tool, args, result, policy["max_chars"])
            return (200, body) if body else (413, "")
        finally:
            server.queries.release()

    def do_POST(self):
        tool = self.path[1:] if self.path.startswith("/") else None
        event = {"time": datetime.now(timezone.utc).isoformat(), "key_id": None,
                 "tool": tool if tool in TOOLS else None, "params": {}}
        try:
            status, body = self.query(event)
        except (TypeError, ValueError, RecursionError):
            status, body = 400, ""
        except Exception:
            status, body = 503, ""
        try:
            self.server.audit(dict(event, status=status, chars=len(body)))
        except OSError:
            print("Cannot append private audit log. Withholding response.", file=sys.stderr)
            status, body = 503, ""
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("issue")
    create.add_argument("name")
    create.add_argument("--rpm", type=int, default=10)
    create.add_argument("--max-chars", type=int, default=8000)
    commands.add_parser("list")
    commands.add_parser("revoke").add_argument("name")
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8789)
    serve.add_argument("--db", type=Path, default=store.DB)
    args = parser.parse_args()
    directory = args.dir
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_private(directory.lstat(), 0o700)
    if args.command == "issue":
        print(issue(directory, args.name, args.rpm, args.max_chars))
    elif args.command == "list":
        for path in sorted(directory.glob("*.json")):
            data = settings(path)
            print(path.stem, data["requests_per_minute"], "rpm,", data["max_chars"], "chars")
    elif args.command == "revoke":
        key_path(directory, args.name).unlink()
    else:
        with Gateway(directory, args.db, args.port) as server:
            print(f"Listening on 127.0.0.1:{server.server_port}", file=sys.stderr, flush=True)
            server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        sys.exit(str(error))
