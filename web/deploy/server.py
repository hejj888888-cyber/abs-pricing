"""发布版服务：监听 PORT 环境变量并绑 0.0.0.0，供公网反代访问。

本地开发请用 web/server.py（只绑 127.0.0.1）。本文件专供部署沙箱。
"""

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import compute  # noqa: E402

HTML = os.path.join(HERE, "index.html")


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _html(self):
        with open(HTML, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._html()
        if self.path == "/api/presets":
            try:
                return self._json(compute.presets())
            except Exception as e:
                return self._json({"error": str(e)}, 500)
        if self.path == "/api/health":
            return self._json({"ok": True})
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path != "/api/compute":
            return self._json({"error": "not found"}, 404)
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
            return self._json(compute.compute(payload))
        except Exception as e:
            return self._json({"error": "{}: {}".format(type(e).__name__, e)}, 400)

    def log_message(self, fmt, *args):
        sys.stderr.write("[web] " + (fmt % args) + "\n")


def main():
    port = int(os.environ.get("PORT", "3000"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("ABS pricing service listening on 0.0.0.0:{}".format(port), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
