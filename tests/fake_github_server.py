"""FakeGitHub over HTTP with CORS, for driving the app in a real browser:
    python -m tests.fake_github_server PORT
serves the API at http://127.0.0.1:PORT/api and the branch (the "Pages
site") at http://127.0.0.1:PORT/site/."""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.fake_github import FakeGitHub

GH = FakeGitHub()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, X-GitHub-Api-Version")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")

    def _send(self, status, body: bytes, ctype="application/json"):
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, b"")

    def _api(self, method):
        if self.path.startswith("/site/"):
            data = GH.files().get(self.path[6:].split("?")[0])
            return self._send(200, data, "application/octet-stream") if data is not None else self._send(404, b"")
        if self.path == "/files":
            return self._send(200, json.dumps(sorted(GH.files())).encode())
        path = self.path[len("/api"):]
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        raw = "raw" in (self.headers.get("Accept") or "")
        status, out = GH(method, ("raw:" if raw else "") + path, body)
        if isinstance(out, bytes):
            return self._send(status, out, "application/octet-stream")
        return self._send(status, json.dumps(out).encode())

    def do_GET(self):
        self._api("GET")

    def do_POST(self):
        self._api("POST")

    def do_PATCH(self):
        self._api("PATCH")


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
