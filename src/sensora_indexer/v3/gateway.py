"""Lets buyers without IPv6 reach a listed sensor: /v3/via/{sensor_id}/v3/... is passed on to that sensor.

It is not a way to reach anything else: only listed sensors, only their own seven requests. It cannot change an answer
unseen, because the sensor signs them, and it cannot read what was bought, because that is sealed for the buyer. It does see
who asks which sensor, and it could refuse to pass something on.
"""
import urllib.error

from sensora_core import buyer, web
from sensora_core.documents import Refused

from .registry import Registry

READ = ("/v3/advert", "/v3/live", "/v3/sample", "/v3/hours")
SEND = ("/v3/quote", "/v3/readings")
EACH, TOTAL = 120, 1200  # requests a minute, from one caller and from everyone together


class Gateway:
    def __init__(self, registry: Registry, load=buyer._load):
        self.registry, self.load, self.limit = registry, load, web.Limit(EACH, TOTAL)

    def pass_on(self, target: str, body: dict | None = None, caller: str = "") -> tuple[int, dict]:
        """`target` is what follows /v3/via/."""
        key, _, rest = target.partition("/")
        path, _, query = f"/{rest}".partition("?")
        if path not in (READ if body is None else SEND):
            return 404, {"error": "The gateway passes on only what a sensor answers."}
        advert = self.registry.reachable(key)
        if advert is None:
            return 404, {"error": "This sensor is not listed here."}
        if not self.limit.allows(caller):
            return 429, {"error": "The gateway is busy. Try again in a minute."}
        url = f"http://[{advert['address']}]:{advert['port']}{path}{'?' + query if query else ''}"
        try:
            return 200, self.load(url, 60, body)
        except urllib.error.HTTPError as error:
            return error.code if 400 <= error.code < 600 else 502, {"error": buyer.reason_of(error)}
        except (Refused, ValueError):
            return 502, {"error": "The sensor's answer could not be read."}
        except OSError:
            return 504, {"error": "The sensor does not answer."}
