"""Lets buyers without IPv6 reach a listed sensor: /v3/via/{sensor_id}/v3/... is passed on to that sensor.

It is not a way to reach anything else: only listed sensors, only their own seven requests. It cannot change an answer
unseen, because the sensor signs them, and it cannot read what was bought, because that is sealed for the buyer. It does see
who asks which sensor, and it could refuse to pass something on.
"""
import json
import threading
import time
import urllib.error
import urllib.request

from sensora_core import buyer
from sensora_core.documents import Refused

from .registry import Registry

READ = ("/v3/advert", "/v3/live", "/v3/sample", "/v3/hours")
SEND = ("/v3/quote", "/v3/readings")
MOST_A_MINUTE = 600  # from everyone together


class Gateway:
    def __init__(self, registry: Registry, load=buyer._load):
        self.registry, self.load, self.recent, self.lock = registry, load, [], threading.Lock()

    def pass_on(self, target: str, body: dict | None = None) -> tuple[int, dict]:
        """`target` is what follows /v3/via/."""
        key, _, rest = target.partition("/")
        path, _, query = f"/{rest}".partition("?")
        if path not in (READ if body is None else SEND):
            return 404, {"error": "The gateway passes on only what a sensor answers."}
        advert = self.registry.reachable(key)
        if advert is None:
            return 404, {"error": "This sensor is not listed here."}
        with self.lock:
            now = time.monotonic()
            self.recent = [t for t in self.recent if t > now - 60]
            if len(self.recent) >= MOST_A_MINUTE:
                return 429, {"error": "The gateway is busy. Try again in a minute."}
            self.recent.append(now)
        url = f"http://[{advert['address']}]:{advert['port']}{path}{'?' + query if query else ''}"
        try:
            request = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None,
                                             {"Content-Type": "application/json"})
            return 200, self.load(request, 60)
        except urllib.error.HTTPError as error:
            try:
                return error.code if 400 <= error.code < 600 else 502, {"error": str(json.loads(error.read(10_000))["error"])[:500]}
            except (KeyError, TypeError, ValueError):
                return 502, {"error": "The sensor's answer could not be read."}
        except (Refused, ValueError):
            return 502, {"error": "The sensor's answer could not be read."}
        except OSError:
            return 504, {"error": "The sensor does not answer."}
