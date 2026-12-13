"""零依赖 Web 服务：把 ABS 定价引擎暴露成本地网页。

启动：
    python web/server.py            # 默认 http://127.0.0.1:8765
    python web/server.py --port 9000

浏览器打开提示的地址即可。Ctrl+C 退出。
只监听 127.0.0.1，不对外暴露；发布到公网是另一个显式动作。
"""

import argparse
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
            out = compute.compute(payload)
            return self._json(out)
        except Exception as e:
            # 把异常原样回给前端，方便用户看到哪一步炸了；不写到磁盘。
            return self._json({"error": "{}: {}".format(type(e).__name__, e)}, 400)

    def log_message(self, fmt, *args):
        sys.stderr.write("[web] " + (fmt % args) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print("ABS 定价器已启动：http://127.0.0.1:{}".format(a.port))
    print("Ctrl+C 退出。只监听本机，不对外暴露。")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
        srv.server_close()


if __name__ == "__main__":
    main()
