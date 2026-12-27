"""PYTHONPATH=src:/path/to/sensora_agent python -m pytest -q tests/v3"""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest
from sensora_core import address, buyer, documents, proof, server
from sensora_core.documents import Refused
from sensora_core.keys import Key, public_der
from sensora_core.store import Store

from sensora_indexer.v3 import api, prober
from sensora_indexer.v3.registry import Registry

NOW = int(time.time())
PUBLIC = "2a01:4f8:1:2::/64"


class Sensor:
    def __init__(self, wallet=None, prefix=PUBLIC, kind="pm2_5", price=2, simulated=False, area="tnke", time=NOW, key=None,
                 port=8291, modifier=None):
        self.key, self.wallet = key or Key.new(), wallet or Key.new()
        self.modifier = modifier or address.find_modifier(public_der(self.key.public))
        self.advert = documents.advert(self.key, documents.owner_statement(self.wallet, self.key.public, time - 50), prefix,
                                       self.modifier, port, [{"kind": kind, "simulated": simulated, "price_sats_per_reading": price}],
                                       time, area)
        self.store = Store(":memory:")
        self.store.add(proof.reading(NOW - NOW % 3600 - 1800, kind, {kind: "7.0"}))
        self.store.close_hours(self.key, NOW)

    def get(self, url):
        status, body = server.answer("/v3/" + url.rsplit("/", 1)[1], self.advert, self.store)
        if status != 200:
            raise urllib.error.HTTPError(url, status, "", {}, None)
        return body


@pytest.fixture()
def registry():
    return Registry(":memory:")


def network(*sensors):
    places = {f"http://[{s.advert['address']}]:{s.advert['port']}": s for s in sensors}

    def get(url):
        if url.rsplit("/v3/", 1)[0] not in places:
            raise ConnectionRefusedError
        return places[url.rsplit("/v3/", 1)[0]].get(url)
    return get


def keys(found):
    return [sensor["sensor_key"] for sensor in found[1]]


def test_list_filter_and_sort(registry):
    cheap, dear, fake = Sensor(price=1), Sensor(price=9, kind="co2", area="u33d"), Sensor(simulated=True)
    free = Sensor(price=None)
    for sensor in (dear, cheap, fake, free):
        assert registry.add_advert(sensor.advert, NOW)
    assert set(keys(registry.find(NOW))) == {s.key.public for s in (cheap, dear, free)}
    assert keys(registry.find(NOW, sort="price")) == [cheap.key.public, dear.key.public, free.key.public]
    assert keys(registry.find(NOW, kind="co2")) == [dear.key.public]
    assert keys(registry.find(NOW, area="u3")) == [dear.key.public]
    assert keys(registry.find(NOW, max_price=5)) == [cheap.key.public]
    assert fake.key.public in keys(registry.find(NOW, simulated=True))
    total, page = registry.find(NOW, limit=1, offset=1)
    assert total == 3 and len(page) == 1
    assert keys(registry.find(NOW, kind="' OR 1=1 --")) == []
    with pytest.raises(Refused):
        registry.find(NOW, sort="key; DROP TABLE sensors")


def test_buyer_can_check_a_listed_advert(registry):
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)
    documents.check_advert(json.loads(json.dumps(registry.find(NOW)[1][0]["advert"])), NOW)


@pytest.mark.parametrize("prefix", ["fd00:1:2:3::/64", "fe80::/64", "2001:db8:1:2::/64", "2002:7f00:1:2::/64"])
def test_only_public_addresses(registry, prefix):
    with pytest.raises(Refused, match="public"):
        registry.add_advert(Sensor(prefix=prefix).advert, NOW)


def test_bad_adverts_are_refused(registry):
    good, key = Sensor(), Key.new()
    for junk in (None, [], {}, {**good.advert, "port": 9999}, {"v": 3, "type": "advert"}):
        with pytest.raises(Refused):
            registry.add_advert(junk, NOW)
    body = {k: v for k, v in good.advert.items() if k != "signature"}
    for change in ({"port": 22}, {"services": []}, {"services": "x"}, {"services": [{"kind": 5}]}, {"area": "%_"}, {"area": 5},
                   {"services": [{"kind": "a", "price_sats_per_reading": -1}]}, {"owner": {"v": 3, "type": "owner"}},
                   {"owner": None}):
        with pytest.raises(Refused):
            registry.add_advert(documents._signed(good.key, "advert", {**body, **change}), NOW)
    assert registry.find(NOW)[0] == 0


def test_new_address_keeps_history_and_old_advert_cannot_return(registry):
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)
    registry.add_test(sensor.key.public, NOW, "good")
    moved = Sensor(sensor.wallet, prefix="2a01:4f8:9:9::/64", time=NOW + 5, key=sensor.key)
    assert registry.add_advert(moved.advert, NOW + 5) and not registry.add_advert(sensor.advert, NOW + 6)
    found = registry.one(sensor.key.public, NOW + 6)
    assert moved.advert["address"] in found["url"] and found["tested_here"]["tests_7_days"] == 1 and found["first_seen"] == NOW


def test_only_the_owner_withdraws(registry):
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)
    for wrong in (documents.withdrawal(Key.new(), sensor.key.public, NOW), {"sensor_key": sensor.key.public}, None, {}):
        with pytest.raises(Refused):
            registry.add_withdrawal(wrong, NOW)
    registry.add_withdrawal(documents.withdrawal(sensor.wallet, sensor.key.public, NOW), NOW)
    assert registry.find(NOW)[0] == 0 and registry.one(sensor.key.public, NOW)["withdrawn"] and registry.to_test() == []
    again = Sensor(sensor.wallet, key=sensor.key, time=NOW + 100)  # its owner statement is newer than the withdrawal
    registry.add_advert(again.advert, NOW + 100)
    assert registry.find(NOW + 100)[0] == 1


def test_our_own_tests_give_the_uptime(registry):
    up, down, liar, stranger = Sensor(), Sensor(), Sensor(), Sensor(port=8292)
    for sensor in (up, down, liar, stranger):
        registry.add_advert(sensor.advert, NOW)
    liar.get = lambda url: {**server.answer("/v3/" + url.rsplit("/", 1)[1], liar.advert, liar.store)[1], "readings": 5}
    other = Sensor()
    stranger.get = other.get
    counts = prober.test_all(registry, network(up, liar, stranger), NOW)
    assert counts == {"bad": 2, "good": 1, "offline": 1}
    prober.test_all(registry, network(up, down), NOW + 600)
    assert keys(registry.find(NOW + 600))[0] == up.key.public
    assert registry.one(up.key.public, NOW)["tested_here"]["uptime_7_days"] == 1
    assert registry.one(down.key.public, NOW)["tested_here"]["uptime_7_days"] == 0.5
    assert registry.one(up.key.public, NOW)["last_sample"]
    assert set(keys(registry.find(NOW + 600, online=True))) == {up.key.public, down.key.public}


def test_new_sensor_and_new_price_are_noticed(registry):
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)
    sensor.store = Store(":memory:")
    assert prober.test_all(registry, network(sensor), NOW) == {"new": 1}
    sensor.advert = Sensor(sensor.wallet, price=7, key=sensor.key, time=NOW + 5, modifier=sensor.modifier).advert
    prober.test_all(registry, network(sensor), NOW + 10)
    assert registry.find(NOW)[1][0]["price_sats_per_reading"] == 7


def test_one_owner_cannot_fill_the_list(registry, monkeypatch):
    monkeypatch.setattr("sensora_indexer.v3.registry.MOST_PER_OWNER", 2)
    wallet = Key.new()
    registry.add_advert(Sensor(wallet).advert, NOW)
    registry.add_advert(Sensor(wallet).advert, NOW)
    with pytest.raises(Refused, match="one owner"):
        registry.add_advert(Sensor(wallet).advert, NOW)


def test_over_the_web(registry, monkeypatch):
    side = api.Api(registry)
    web = api.make_server("127.0.0.1", 0, side)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    base, sensor = f"http://127.0.0.1:{web.server_port}", Sensor()
    assert buyer.post(base, "/v3/adverts", sensor.advert) == {"listed": True, "new": True}
    found = buyer._get(f"{base}/v3/sensors?kind=pm2_5&sort=price")
    assert found["total"] == 1 and found["sensors"][0]["sensor_key"] == sensor.key.public
    assert buyer._get(f"{base}/v3/sensors/{sensor.key.public}")["recent_tests"] == []
    assert "find" in buyer._get(base + "/")
    for bad in ("/v3/sensors?limit=x", "/v3/sensors?sort=x", "/v3/sensors?max_price=-1", "/v3/sensors/zz", "/x"):
        with pytest.raises(urllib.error.HTTPError):
            buyer._get(base + bad)
    with pytest.raises(Refused, match="400"):
        buyer.post(base, "/v3/adverts", {"a": 1})
    with urllib.request.urlopen(base + "/v3/sensors") as answer:
        assert answer.headers["Access-Control-Allow-Origin"] == "*"
    monkeypatch.setattr(api, "NEW_A_MINUTE", 0)
    with pytest.raises(Refused, match="429"):
        buyer.post(base, "/v3/adverts", sensor.advert)
    web.shutdown()


def test_from_listing_to_delivery(tmp_path, monkeypatch):
    """A sensor announces itself, the indexer tests it, a buyer finds it there, checks it, orders and collects."""
    from sensora_core import selling
    from sensora_core import __main__ as program

    registry = Registry(":memory:")
    index = api.make_server("127.0.0.1", 0, api.Api(registry))
    threading.Thread(target=index.serve_forever, daemon=True).start()
    index_url, wallet = f"http://127.0.0.1:{index.server_port}", Key.new()
    key = Key.load_or_create(tmp_path / "sensor.key")
    (tmp_path / "owner.json").write_text(json.dumps(documents.owner_statement(wallet, key.public, NOW - 9)))
    (tmp_path / "config.json").write_text(json.dumps({
        "owner_statement": str(tmp_path / "owner.json"), "prefix": PUBLIC, "port": 8291, "every_seconds": 300, "area": "tnke",
        "price_sats_per_reading": 2, "indexers": [index_url], "source": {"simulated": True}}))
    made = {}
    real = server.make_server
    monkeypatch.setattr(server, "make_server", lambda host, port, *rest: made.setdefault("web", real("127.0.0.1", 0, *rest)))
    sensor = program.Sensor(tmp_path / "config.json", tmp_path)
    threading.Thread(target=made["web"].serve_forever, daemon=True).start()
    hour = NOW - NOW % 3600 - 3600
    for at in range(hour, hour + 3600, 300):
        sensor.store.add(proof.reading(at, "temperature_humidity", {"temperature_c": "21.3", "humidity_pct": "55.0"}))
    sensor.step(NOW)

    listed = buyer._get(index_url + "/v3/sensors?simulated=1")["sensors"]
    assert keys((1, listed)) == [key.public] and buyer._get(index_url + "/v3/sensors")["total"] == 0  # made-up data: hidden
    here = f"http://127.0.0.1:{made['web'].server_port}"  # stands in for the IPv6 address
    reach = lambda url: buyer._get(url.replace(listed[0]["url"], here))  # noqa: E731
    assert prober.test_all(registry, reach, NOW) == {"good": 1}

    person = Key.new()
    advert = documents.check_advert(listed[0]["advert"], NOW)
    order = selling.order(person, key.public, hour, hour + 3600)
    quote = buyer.post(here, "/v3/quote", order)["quote"]
    pay = selling.check_quote(quote, advert, order, 100, NOW)
    # Finding a payment is tested in sensora_agent; here every payment counts as found.
    monkeypatch.setattr(selling.Seller, "_find_payment", lambda self, terms, txid, memo: None)
    readings = selling.collect_all(lambda path, body: buyer.post(here, path, body), quote, selling.claim(person, quote, "ab" * 32))
    assert len(readings) == 12
    index.shutdown()
    made["web"].shutdown()
