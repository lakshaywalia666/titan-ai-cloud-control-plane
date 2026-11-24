"""Small sample workload with HTML, JSON and a readiness endpoint."""

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            status, content_type = 200, "text/html; charset=utf-8"
            body = b"<!doctype html><title>TITAN sample</title><h1>Your TITAN deployment is running</h1><p><a href=/api>View the JSON API</a></p>"
        elif path in {"/healthz", "/api"}:
            status, content_type, body = 200, "application/json", b'{"status":"ok","service":"titan-sample"}'
        else:
            status, content_type, body = 404, "application/json", b'{"error":"not found"}'
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
