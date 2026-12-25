"""Private, GET-only Unipile v2 reader. Never log chat data or credentials."""
import hmac
import json
import os
import re
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.error import HTTPError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def upstream_path(path):
    if path == "/accounts":
        return path
    if re.fullmatch(r"/acc_[a-zA-Z0-9_-]+/chats(?:/[a-zA-Z0-9_-]+/messages)?", path):
        return path + "?limit=20"
    return None


class Reader(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        expected = "Bearer " + os.environ["READER_TOKEN"]
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected.encode()):
            return self.respond(401, b"{}")
        path = upstream_path(self.path)
        if not path:
            return self.respond(404, b"{}")
        key = os.getenv("UNIPILE_API_KEY")
        if not key:
            return self.respond(503, b'{"error":"key missing"}')
        request = Request("https://api.unipile.com/v2" + path, headers={"X-API-KEY": key})
        try:
            with build_opener(NoRedirect).open(request, timeout=15) as response:
                data = json.loads(response.read(4000001))
        except HTTPError as error:
            return self.respond(502, json.dumps({"upstream_status": error.code}).encode())
        except (OSError, ValueError):
            return self.respond(502, b"{}")
        self.respond(200, json.dumps(data).encode())


class PrivateServer(HTTPServer):
    address_family = socket.AF_INET6

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(20)
        return connection, address


if __name__ == "__main__":
    PrivateServer((os.environ["FLY_PRIVATE_IP"], 8080), Reader).serve_forever()
