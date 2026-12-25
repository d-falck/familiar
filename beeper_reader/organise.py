"""Run with /chats/NUMERIC_ID/{archive,unarchive,low,inbox}."""
import sys
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from reader import organise as command


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


if len(sys.argv) != 2 or not command(sys.argv[1]):
    raise SystemExit(__doc__)
token = Path("/data/beeper_organise_token").read_text().strip()
request = Request("http://iris-beeper.internal:8080" + sys.argv[1],
                  method="POST", headers={"Authorization": "Bearer " + token})
with build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=35) as response:
    sys.stdout.buffer.write(response.read())
