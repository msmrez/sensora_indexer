"""The indexer's web side. JSON only, no account, readable by any site, so a marketplace page or an AI agent can use it."""
import json
import socket
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sensora_core.documents import Refused

from .registry import SORTS, Registry

LARGEST_REQUEST = 20_000  # bytes
NEW_A_MINUTE = 60         # adverts and withdrawals, from everyone together

ABOUT = {
    "name": "Sensora indexer",
    "what": "A list of sensors that sell signed readings directly, each at an IPv6 address made from its own key.",
    "find": {
        "GET /v3/sensors": {
            "kind": "what it measures, such as pm2_5", "area": "the start of a geohash, 1 to 4 characters",
            "max_price": "satoshis per reading", "online": "1 for sensors that passed our last test",
            "simulated": "1 to include sensors with made-up readings", "sort": list(SORTS), "limit": "1 to 200",
            "offset": "for the next page"},
        "GET /v3/sensors/{sensor_key}": "one sensor, with our recent tests of it"},
    "list_yours": {"POST /v3/adverts": "a sensor's signed advert", "POST /v3/withdrawals": "an owner's signed withdrawal"},
    "buy": "Buy from the sensor itself, at its url: POST /v3/quote, pay its owner, POST /v3/readings.",
    "trust": "Check each advert's signature and address yourself; this list cannot change them. Uptime comes from our own "
             "tests. We do not test whether a sensor measures correctly or where it stands.",
}


class Api:
    def __init__(self, registry: Registry):
        self.registry, self.recent = registry, []

    def get(self, target: str, now: int) -> tuple[int, dict]:
        parts = urllib.parse.urlsplit(target)
        asked = {name: values[-1] for name, values in urllib.parse.parse_qs(parts.query).items()}
        if parts.path == "/":
            return 200, ABOUT
        if parts.path == "/v3/sensors":
            try:
                numbers = {name: int(asked[name]) for name in ("max_price", "limit", "offset") if name in asked}
                if any(not 0 <= n < 2 ** 50 for n in numbers.values()):
                    raise ValueError
            except ValueError:
                return 400, {"error": "max_price, limit and offset are whole numbers."}
            try:
                total, sensors = self.registry.find(
                    now, asked.get("kind"), asked.get("area"), simulated=asked.get("simulated") == "1",
                    online=asked.get("online") == "1", sort=asked.get("sort", "uptime"), **numbers)
            except Refused as reason:
                return 400, {"error": str(reason)}
            return 200, {"total": total, "sensors": sensors}
        if parts.path.startswith("/v3/sensors/"):
            found = self.registry.one(parts.path.removeprefix("/v3/sensors/"), now)
            return (200, found) if found else (404, {"error": "This sensor is not listed here."})
        return 404, {"error": "Not found."}

    def post(self, path: str, body: dict, now: int) -> tuple[int, dict]:
        if path not in ("/v3/adverts", "/v3/withdrawals"):
            return 404, {"error": "Not found."}
        self.recent = [t for t in self.recent if t > now - 60]
        if len(self.recent) >= NEW_A_MINUTE:
            return 429, {"error": "Too many just now. Try again in a minute."}
        self.recent.append(now)
        try:
            if path == "/v3/adverts":
                return 200, {"listed": True, "new": self.registry.add_advert(body, now)}
            self.registry.add_withdrawal(body, now)
            return 200, {"withdrawn": True}
        except Refused as reason:
            return 400, {"error": str(reason)}


def make_server(host: str, port: int, api: Api) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self):
            self._send(*api.get(self.path, int(time.time())))

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= LARGEST_REQUEST:
                    raise ValueError
                body = json.loads(self.rfile.read(size))
            except (ValueError, RecursionError):
                return self._send(400, {"error": "Send one JSON object of 20,000 bytes at most."})
            self._send(*api.post(self.path, body, int(time.time())))

        def _send(self, status: int, body: dict):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

    return Server((host, port), Handler)
