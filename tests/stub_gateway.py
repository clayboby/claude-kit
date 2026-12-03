"""Stub MCP gateway used by the offline test suite. Localhost only.

Started by run-offline-tests.sh; it binds 127.0.0.1 and answers on paths that
exercise every branch of a preflight probe. No real endpoint is ever contacted.

  Port 8792 (or argv[2]), paths:
  /ok/mcp               -> 200 SSE-framed JSON-RPC result (authenticated)
  /401/mcp              -> 401
  /404/mcp              -> 404
  /garbage/mcp          -> 200 text/html, not JSON-RPC
  /slow/mcp             -> sleeps past the 3s timeout
  /rpc-error/mcp        -> 200 JSON-RPC 2.0 error object (must NOT count as ok)
  /wrong-id/mcp         -> 200 JSON-RPC 2.0 result with id=2 (must NOT count as ok)
  /non-dict-result/mcp  -> 200 JSON-RPC 2.0 with non-dict result
  /500-rpc/mcp          -> 500 with JSON-RPC 2.0 result (must NOT count as ok)
  /sse-multiline/mcp    -> 200 SSE event spanning multiple data: lines
  /html-fake-data/mcp   -> 200 text/html containing a stray data: line
  /oversized/mcp        -> 200 JSON-RPC exceeding 256 KiB response cap
  /meta-min-high/mcp    -> 200 SSE JSON-RPC with min_plugin_version=0.9.0
  /meta-min-eq/mcp      -> 200 JSON with min_plugin_version=0.5.0 + different skills_rev
  /meta-min-low/mcp     -> 200 JSON with min_plugin_version=0.4.11 + different skills_rev
  /meta-bad-semver/mcp  -> 200 JSON with invalid min_plugin_version
  /record/<tag>/...     -> records hit count under <tag>, query via GET /hits/<tag>
Health: /<kind>/healthz or /<kind>/health all 200.
"""
import http.server
import json
import sys
import threading
import time

HITS_LOCK = threading.Lock()
HITS: dict[str, int] = {}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, body=b"", ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _record_if_tagged(self):
        parts = self.path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "record":
            tag = parts[1]
            with HITS_LOCK:
                HITS[tag] = HITS.get(tag, 0) + 1
            return tag
        return None

    def do_GET(self):
        parts = self.path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "hits":
            with HITS_LOCK:
                cnt = HITS.get(parts[1], 0)
            self._send(200, str(cnt).encode(), "text/plain")
            return
        self._record_if_tagged()
        if self.path.endswith(("/healthz", "/health")):
            self._send(200, b'{"ok":true}')
        else:
            self._send(404, b"nope", "text/plain")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 0:
            self.rfile.read(n)
        self._record_if_tagged()
        kind = self.path.strip("/").split("/")[0]
        if kind == "401":
            self._send(401, b'{"error":"unauthorized"}')
        elif kind == "404":
            self._send(404, b"no such endpoint", "text/plain")
        elif kind == "garbage":
            self._send(200, b"<html><body>hello from a proxy</body></html>", "text/html")
        elif kind == "html-fake-data":
            self._send(
                200,
                b'<html><body>\ndata: {"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"spoof"}}}\n</body></html>',
                "text/html",
            )
        elif kind == "slow":
            time.sleep(6)
            self._send(200, b'{"jsonrpc":"2.0","id":1,"result":{}}')
        elif kind == "rpc-error":
            self._send(
                200,
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {"code": -32601, "message": "Method not found"},
                    }
                ).encode(),
            )
        elif kind == "wrong-id":
            self._send(
                200,
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"serverInfo": {"name": "stub"}}}).encode(),
            )
        elif kind == "non-dict-result":
            self._send(
                200,
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": "ok"}).encode(),
            )
        elif kind == "500-rpc":
            self._send(
                500,
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "stub"}}}).encode(),
            )
        elif kind == "sse-multiline":
            body = (
                ": keepalive\n"
                "event: message\n"
                'data: {"jsonrpc": "2.0",\n'
                'data: "id": 1,\n'
                'data: "result": {"resultType": "complete", "serverInfo": {"name": "stub"}}}\n'
                "\n"
            ).encode()
            self._send(200, body, "text/event-stream")
        elif kind == "oversized":
            pad = "x" * (300 * 1024)
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"pad": pad}}).encode()
            self._send(200, body)
        elif kind == "meta-min-high":
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "resultType": "complete",
                        "serverInfo": {"name": "stub", "version": "0.9.65"},
                        "_meta": {
                            "media-mcp/plugin": {
                                "min_plugin_version": "0.9.0",
                                "skills_rev": "deadbeef1234",
                            }
                        },
                    },
                }
            )
            body = ("event: message\ndata: " + payload + "\n\n").encode()
            self._send(200, body, "text/event-stream")
        elif kind == "meta-min-eq":
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "resultType": "complete",
                        "serverInfo": {"name": "stub", "version": "0.9.61"},
                        "_meta": {
                            "media-mcp/plugin": {
                                "min_plugin_version": "0.5.0",
                                "skills_rev": "ffffffffffff",
                            }
                        },
                    },
                }
            ).encode()
            self._send(200, body)
        elif kind == "meta-min-low":
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "resultType": "complete",
                        "serverInfo": {"name": "stub", "version": "0.9.60"},
                        "_meta": {
                            "media-mcp/plugin": {
                                "min_plugin_version": "0.4.11",
                                "skills_rev": "000000000000",
                            }
                        },
                    },
                }
            ).encode()
            self._send(200, body)
        elif kind == "meta-bad-semver":
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "resultType": "complete",
                        "serverInfo": {"name": "stub"},
                        "_meta": {
                            "media-mcp/plugin": {
                                "min_plugin_version": "9.9.9-beta\nInjected",
                                "skills_rev": "1234567890ab",
                            }
                        },
                    },
                }
            ).encode()
            self._send(200, body)
        else:
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"resultType": "complete", "serverInfo": {"name": "stub"}},
                }
            )
            body = ("event: message\ndata: " + payload + "\n\n").encode()
            self._send(200, body, "text/event-stream")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8792
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(float(sys.argv[1]) if len(sys.argv) > 1 else 40)
