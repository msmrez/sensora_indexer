"""The indexer's web side. JSON only, no account, readable by any site, so a marketplace page or an AI agent can use it."""
import time
import urllib.parse

from sensora_core import web
from sensora_core.documents import Refused

from .gateway import Gateway
from .registry import SORTS, TRUST, Registry

NEW_A_MINUTE = 60         # adverts and withdrawals, from everyone together

ABOUT = {
    "name": "Sensora indexer",
    "what": "A list of sensors that sell signed readings directly, each at an IPv6 address made from its own key.",
    "find": {
        "GET /v3/sensors": {
            "kind": "what it measures, such as pm2_5", "area": "the start of a geohash",
            "trust": "0 for all, 1 for owners we know, 2 for sensors checked against a reference",
            "max_price": "satoshis per reading", "online": "1 for sensors that passed our last test",
            "simulated": "1 to include sensors with made-up readings", "sort": list(SORTS), "limit": "1 to 200",
            "offset": "for the next page"},
        "GET /v3/sensors/{sensor_id}": "one sensor, with our recent tests of it"},
    "list_yours": {"POST /v3/adverts": "a sensor's signed advert", "POST /v3/withdrawals": "an owner's signed withdrawal"},
    "buy": "Buy from the sensor itself, at its url: POST /v3/quote, pay its owner, POST /v3/readings.",
    "trust_levels": list(TRUST),
    "ranking": "Only the sort you ask for. Nobody can pay for a place.",
    "trust": "Check each advert's signature and address yourself; this list cannot change them. Uptime comes from our own "
             "tests. We do not test whether a sensor measures correctly or where it stands.",
}


class Api:
    def __init__(self, registry: Registry, gateway: Gateway | None = None):
        self.registry, self.gateway, self.recent = registry, gateway, []

    def get(self, target: str, now: int) -> tuple[int, dict]:
        if self.gateway and target.startswith("/v3/via/"):
            return self.gateway.pass_on(target.removeprefix("/v3/via/"))
        parts = urllib.parse.urlsplit(target)
        asked = {name: values[-1] for name, values in urllib.parse.parse_qs(parts.query).items()}
        if parts.path == "/":
            return 200, {**ABOUT, "gateway": "GET or POST /v3/via/{sensor_id}/v3/... reaches a sensor for you if you have no IPv6. "
                         "Check that the sensor_id is the one you asked for." if self.gateway else None}
        if parts.path == "/v3/sensors":
            try:
                numbers = {name: int(asked[name]) for name in ("max_price", "trust", "limit", "offset") if name in asked}
                if any(not 0 <= n < 2 ** 50 for n in numbers.values()):
                    raise ValueError
            except ValueError:
                return 400, {"error": "max_price, trust, limit and offset are whole numbers."}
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
        if self.gateway and path.startswith("/v3/via/"):
            return self.gateway.pass_on(path.removeprefix("/v3/via/"), body)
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


def make_server(host: str, port: int, api: Api):
    return web.serve(host, port, lambda target: api.get(target, int(time.time())),
                     lambda target, body: api.post(target, body, int(time.time())))
