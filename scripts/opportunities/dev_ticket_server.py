#!/usr/bin/env python3
#
# Copyright (C) 2023 Intel Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""A stand-in ticket system for local runs and tests. Not for production.

It answers the four Jira REST calls the ticket workflow makes, keeps tickets in memory, and
listens on 127.0.0.1 only. Point the backend at it to try the workflow without a real Jira:

    python3 scripts/opportunities/dev_ticket_server.py --port 8089
    export OPPORTUNITY_JIRA_BASE_URL=http://127.0.0.1:8089 OPPORTUNITY_JIRA_TOKEN=dev

    curl -X POST 'http://127.0.0.1:8089/dev/close/RANK-1?resolution=Done'    # close a ticket
    curl http://127.0.0.1:8089/browse/RANK-1                                  # read it
"""

import argparse
import json
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

ISSUE = re.compile(r"^/rest/api/2/issue/([A-Z][A-Z0-9_]*-\d+)(/comment)?$")
DEV_CLOSE = re.compile(r"^/dev/(close|reopen)/([A-Z][A-Z0-9_]*-\d+)$")
BROWSE = re.compile(r"^/browse/([A-Z][A-Z0-9_]*-\d+)$")
LABEL_QUERY = re.compile(r'^labels = "([^"]*)"$')


class TicketStore:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.issues: Dict[str, Dict[str, Any]] = {}
        self.requests: List[Dict[str, Any]] = []  # what was asked, for tests
        self.fail_with: Optional[int] = None  # answer every REST call with this status while set

    def create(self, fields: Dict[str, Any]) -> str:
        with self.lock:
            project = str((fields.get("project") or {}).get("key"))
            key = f"{project}-{sum(1 for k in self.issues if k.startswith(project + '-')) + 1}"
            self.issues[key] = {"fields": fields, "comments": [], "resolution": None, "resolved_at": None}
            return key

    def close(self, key: str, resolution: str) -> None:
        with self.lock:
            self.issues[key]["resolution"] = resolution
            self.issues[key]["resolved_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    def reopen(self, key: str) -> None:
        with self.lock:
            self.issues[key]["resolution"] = None
            self.issues[key]["resolved_at"] = None


def _handler(store: TicketStore) -> type:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # quiet
            pass

        def _send(self, status: int, body: Any, content_type: str = "application/json") -> None:
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> Dict[str, Any]:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                parsed = json.loads(raw or b"{}")
            except ValueError:
                return {}
            return parsed if isinstance(parsed, dict) else {}

        def _route(self, method: str) -> Tuple[int, Any]:
            url = urlparse(self.path)
            query = parse_qs(url.query)
            body = self._body() if method == "POST" else {}
            if url.path.startswith("/rest/"):
                store.requests.append(
                    {"method": method, "path": url.path, "query": query, "body": body, "headers": dict(self.headers)}
                )
                if store.fail_with:
                    return store.fail_with, {"errorMessages": ["the stand-in was told to fail"]}

            if method == "GET" and url.path == "/rest/api/2/search":
                wanted = LABEL_QUERY.match((query.get("jql") or [""])[0])
                if not wanted:
                    return 400, {"errorMessages": ['only labels = "<label>" is understood']}
                keys = [k for k, i in store.issues.items() if wanted.group(1) in (i["fields"].get("labels") or [])]
                return 200, {"issues": [{"key": key} for key in keys]}
            if method == "POST" and url.path == "/rest/api/2/issue":
                fields = body.get("fields")
                if not isinstance(fields, dict) or not re.match(
                    r"^[A-Z][A-Z0-9_]*$", str((fields.get("project") or {}).get("key"))
                ):
                    return 400, {"errorMessages": ["fields.project.key is required"]}
                return 201, {"key": store.create(fields)}

            issue = ISSUE.match(url.path)
            if issue and issue.group(1) in store.issues:
                found = store.issues[issue.group(1)]
                if method == "POST" and issue.group(2):
                    found["comments"].append(str(body.get("body")))
                    return 201, {}
                if method == "GET" and not issue.group(2):
                    closed = found["resolution"] is not None
                    return 200, {
                        "key": issue.group(1),
                        "fields": {
                            "status": {
                                "name": "Closed" if closed else "Open",
                                "statusCategory": {"key": "done" if closed else "new"},
                            },
                            "resolution": {"name": found["resolution"]} if closed else None,
                            "resolutiondate": found["resolved_at"],
                        },
                    }

            dev = DEV_CLOSE.match(url.path)
            if method == "POST" and dev and dev.group(2) in store.issues:
                if dev.group(1) == "close":
                    store.close(dev.group(2), (query.get("resolution") or ["Done"])[0][:100])
                else:
                    store.reopen(dev.group(2))
                return 200, {"ok": True}
            return 404, {"errorMessages": ["not found"]}

        def do_GET(self) -> None:
            browse = BROWSE.match(urlparse(self.path).path)
            if browse and browse.group(1) in store.issues:
                found = store.issues[browse.group(1)]
                fields = found["fields"]
                text = "\n".join(
                    [
                        f"{browse.group(1)}  [{found['resolution'] or 'Open'}]",
                        str(fields.get("summary")),
                        f"labels: {', '.join(fields.get('labels') or [])}",
                        "",
                        str(fields.get("description")),
                        "",
                        *[f"--- comment ---\n{comment}" for comment in found["comments"]],
                    ]
                )
                # Plain text on purpose: ticket text is never rendered as a page.
                return self._send(200, text, "text/plain; charset=utf-8")
            self._send(*self._route("GET"))

        def do_POST(self) -> None:
            self._send(*self._route("POST"))

    return Handler


def serve(port: int = 0) -> Tuple[ThreadingHTTPServer, TicketStore]:
    """Start the stand-in on 127.0.0.1 in a background thread. Port 0 picks a free one."""
    store = TicketStore()
    server = ThreadingHTTPServer(("127.0.0.1", port), _handler(store))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, store


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8089)
    args = parser.parse_args()
    started, _ = serve(args.port)
    print(f"stand-in ticket system on http://127.0.0.1:{started.server_address[1]} (tickets are kept in memory)")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        started.shutdown()
