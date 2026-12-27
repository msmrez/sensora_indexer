"""Tests every listed sensor as a buyer would, at the address made from its key."""
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor

from sensora_core import buyer, payments
from sensora_core.documents import Refused

from .registry import Registry


def test_sensor(registry: Registry, key: str, advert: dict, get=buyer._get, now: int | None = None,
                look_up=payments.look_up) -> str:
    now, base, seen = int(now or time.time()), f"http://[{advert['address']}]:{advert['port']}", {}

    def fetch(url: str) -> dict:
        seen[url.rsplit("/", 1)[1].split("?")[0]] = found = get(url)
        return found

    def done(result: str, reason: str | None = None, last_hour: int | None = None, recorded: dict | None = None,
             sample: list[dict] | None = None) -> str:
        registry.add_test(key, now, result, reason, last_hour, recorded, sample)
        return result

    try:
        try:
            found = buyer.check_sensor(base, fetch, now, known=advert["owners"], look_up=look_up)
        except Refused as reason:
            if "no signed sample yet" not in str(reason):
                return done("bad", str(reason)[:200])
            result = done("new")
        else:
            twice = registry.add_hours(key, found["blockchain"].pop("fingerprints"))
            if twice is not None:
                return done("bad", f"it signed two versions of the hour that starts at {twice}")
            result = done("good", None, found["last_hour"]["start"], found["blockchain"], found["sample"])
    except urllib.error.HTTPError as error:
        return done("bad", f"the sensor answered {error.code}")
    except OSError:
        return done("offline")
    except Exception as error:  # whatever a sensor sends must not stop the tests of the others
        return done("bad", f"the answer could not be read ({type(error).__name__})")
    try:
        registry.add_advert(seen["advert"], now)  # a newer advert, such as a new price, is picked up here
    except Refused:
        pass
    return result


def test_all(registry: Registry, get=buyer._get, now: int | None = None, at_once: int = 16, look_up=payments.look_up) -> dict[str, int]:
    with ThreadPoolExecutor(at_once) as pool:
        results = list(pool.map(lambda pair: test_sensor(registry, *pair, get, now, look_up), registry.to_test()))
    return {result: results.count(result) for result in sorted(set(results))}
