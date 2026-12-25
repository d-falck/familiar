"""Run on Iris with /accounts, /acc_ID/chats or /acc_ID/chats/CHAT_ID/messages."""
import sys
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
from reader import NoRedirect, upstream_path

if len(sys.argv) != 2 or not upstream_path(sys.argv[1]):
    raise SystemExit(__doc__)
token = Path("/data/unipile_reader_token").read_text().strip()
request = Request("http://iris-unipile-reader.internal:8080" + sys.argv[1],
                  headers={"Authorization": "Bearer " + token})
with build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=25) as response:
    sys.stdout.buffer.write(response.read())
