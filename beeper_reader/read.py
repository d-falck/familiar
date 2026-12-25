"""Run on Iris with /accounts, /chats or /chats/NUMERIC_ID/messages."""
import sys
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from reader import command


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


if len(sys.argv) != 2 or not command(sys.argv[1]):
    raise SystemExit(__doc__)
token = Path("/data/beeper_reader_token").read_text().strip()
request = Request("http://iris-beeper.internal:8080" + sys.argv[1],
                  headers={"Authorization": "Bearer " + token})
with build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=35) as response:
    sys.stdout.buffer.write(response.read())
