"""Private Beeper reader. Only allowlisted commands are available to Iris."""
import hmac
import json
import os
import re
import socket
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def command(path):
    if path == "/accounts":
        return ["accounts", "list"]
    if path == "/chats":
        return ["chats", "list", "--limit=100"]
    match = re.fullmatch(r"/chats/([1-9][0-9]{0,17})/messages", path)
    if match:
        return ["messages", "list", "--chat=" + match.group(1), "--limit=20"]
    return None


def organise(path):
    match = re.fullmatch(r"/chats/([1-9][0-9]{0,17})/(archive|unarchive|low|inbox)", path)
    if not match:
        return None
    chat, action = match.groups()
    args = ["priority", "--level=" + action] if action in ("low", "inbox") else [action]
    return ["chats", *args, "--chat=" + chat]


class Reader(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        token = os.getenv("ORGANISE_TOKEN")
        if not token or not hmac.compare_digest(self.headers.get("Authorization","").encode(), ("Bearer "+token).encode()):
            return self.send_error(401)
        args = organise(self.path)
        if not args:
            return self.send_error(404)
        self.close_connection = True
        try:
            subprocess.run(["beeper", *args, "--target=server", "--yes", "--json"],
                           capture_output=True, timeout=25, check=True)
        except (OSError, subprocess.SubprocessError):
            return self.send_error(503)
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        expected = "Bearer " + os.environ["READER_TOKEN"]
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected.encode()):
            return self.send_error(401)
        args = command(self.path)
        if not args:
            return self.send_error(404)
        try:
            result = subprocess.run(["beeper", *args, "--target=server", "--read-only", "--json"],
                                    capture_output=True, timeout=25, check=True)
            body = json.dumps(json.loads(result.stdout)).encode()
        except (OSError, ValueError, subprocess.SubprocessError):
            return self.send_error(503)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class PrivateServer(HTTPServer):
    address_family = socket.AF_INET6

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(30)
        return connection, address


if __name__ == "__main__":
    config = Path("/root/.beeper")
    import shutil
    durable = Path("/root/.config/iris-cli")
    if not config.is_symlink():
        if not durable.exists():
            durable.mkdir(mode=0o700)
            shutil.copy2(config / "config.json", durable)
            shutil.copytree(config / "targets", durable / "targets")
        shutil.move(str(config), "/root/.beeper-image")
        for name in ("apps", "bin", "installations.json"):
            if not (durable / name).is_symlink():
                (durable / name).symlink_to(Path("/root/.beeper-image") / name)
        config.symlink_to(durable)
    profile = Path("/root/.config/iris-beeper")
    profile.mkdir(mode=0o700, exist_ok=True)
    (config / "profiles").mkdir(exist_ok=True)
    link = config / "profiles/server"
    if not link.is_symlink():
        link.symlink_to(profile)
    runtime = subprocess.Popen([
        str(config / "bin/beeper-server"), "--host=127.0.0.1", "--port=23374",
        "--data-dir=" + str(link / "server"),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with PrivateServer((os.environ["FLY_PRIVATE_IP"], 8080), Reader) as server:
        server.timeout = 5
        while runtime.poll() is None:
            server.handle_request()
    raise SystemExit("Beeper Server exited")
