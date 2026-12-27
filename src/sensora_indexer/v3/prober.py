"""Tests every listed sensor as a buyer would, at the address made from its key."""
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor

from sensora_core import buyer
from sensora_core.documents import Refused

from .registry import Registry


def test_sensor(registry: Registry, advert: dict, get=buyer._get, now: int | None = None) -> str:
    now, key = int(now or time.time()), advert["sensor_key"]
    base, seen = f"http://[{advert['address']}]:{advert['port']}", {}

    def fetch(url: str) -> dict:
        seen[url.rsplit("/", 1)[1]] = found = get(url)
        return found

    def done(result: str, reason: str | None = None, sample: int | None = None) -> str:
        registry.add_test(key, now, result, reason, sample)
        return result

    try:
        found = buyer.check_sensor(base, fetch, now)
        if found["sensor_key"] != key:
            return done("bad", "another sensor answers at this address")
        result = done("good", sample=max(item["time"] for item in found["sample"]))
    except urllib.error.HTTPError as error:
        return done("bad", f"the sensor answered {error.code}")
    except Refused as reason:
        if "no signed sample yet" not in str(reason):
            return done("bad", str(reason)[:200])
        if seen["advert"]["sensor_key"] != key:
            return done("bad", "another sensor answers at this address")
        result = done("new")
    except OSError:
        return done("offline")
    except Exception as error:  # whatever a sensor sends must not stop the tests of the others
        return done("bad", f"the answer could not be read ({type(error).__name__})")
    try:
        registry.add_advert(seen["advert"], now)  # a newer advert, such as a new price, is picked up here
    except Refused:
        pass
    return result


def test_all(registry: Registry, get=buyer._get, now: int | None = None, at_once: int = 16) -> dict[str, int]:
    with ThreadPoolExecutor(at_once) as pool:
        results = list(pool.map(lambda advert: test_sensor(registry, advert, get, now), registry.to_test()))
    return {result: results.count(result) for result in sorted(set(results))}
