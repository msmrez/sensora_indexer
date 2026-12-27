"""PYTHONPATH=src:/path/to/sensora_agent python -m pytest -q tests/v3"""
import io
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

from sensora_indexer.v3 import api, gateway, prober
from sensora_indexer.v3.registry import Registry

NOW = int(time.time())
PUBLIC = "2a01:4f8:1:2::/64"


class Sensor:
    def __init__(self, wallet=None, prefix=PUBLIC, kind="pm2_5", price=2, simulated=False, area="tnke", time=NOW, key=None,
                 port=8291, modifier=None, owners=None):
        self.key, self.wallet = key or Key.new(), wallet or Key.new()
        self.modifier = modifier or address.find_modifier(public_der(self.key.public))
        self.owners = owners or [documents.owner_statement(self.wallet, self.key.public, time - 50)]
        self.id = documents.check_owners(self.owners)["sensor_id"]
        self.advert = documents.advert(self.key, self.owners, prefix,
                                       self.modifier, port, [{"kind": kind, "simulated": simulated, "price_sats_per_reading": price}],
                                       time, area)
        self.store = Store(":memory:")
        self.store.add(proof.reading(NOW - NOW % 3600 - 1800, kind, {kind: "7.0"}))
        self.store.close_hours(self.key, NOW)

    def get(self, url):
        status, body = server.Shop(self.key, self.store, self.advert).get("/v3/" + url.rsplit("/", 1)[1], NOW)
        if status != 200:
            raise urllib.error.HTTPError(url, status, "", {}, None)
        return json.loads(json.dumps(body))


@pytest.fixture()
def registry():
    return Registry(":memory:", open_to_all=True)


def network(*sensors):
    places = {f"http://[{s.advert['address']}]:{s.advert['port']}": s for s in sensors}

    def get(url):
        if url.rsplit("/v3/", 1)[0] not in places:
            raise ConnectionRefusedError
        return places[url.rsplit("/v3/", 1)[0]].get(url)
    return get


def no_chain(txid):
    return None, False


def ids(found):
    return [sensor["sensor_id"] for sensor in found[1]]


def test_list_filter_and_sort(registry):
    cheap, dear, fake = Sensor(price=1), Sensor(price=9, kind="co2", area="u33d"), Sensor(simulated=True)
    free = Sensor(price=None)
    for sensor in (dear, cheap, fake, free):
        assert registry.add_advert(sensor.advert, NOW)
    assert set(ids(registry.find(NOW))) == {s.id for s in (cheap, dear, free)}
    assert ids(registry.find(NOW, sort="price")) == [cheap.id, dear.id, free.id]
    assert ids(registry.find(NOW, kind="co2")) == [dear.id]
    assert ids(registry.find(NOW, area="u3")) == [dear.id]
    assert ids(registry.find(NOW, max_price=5)) == [cheap.id]
    assert fake.id in ids(registry.find(NOW, simulated=True))
    total, page = registry.find(NOW, limit=1, offset=1)
    assert total == 3 and len(page) == 1
    assert ids(registry.find(NOW, kind="' OR 1=1 --")) == []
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
                   {"services": [{"kind": "a", "price_sats_per_reading": -1}]}, {"owners": [{"v": 3, "type": "owner"}]},
                   {"owners": None}):
        with pytest.raises(Refused):
            registry.add_advert(documents._signed(good.key, "advert", {**body, **change}), NOW)
    assert registry.find(NOW)[0] == 0


def test_new_address_keeps_history_and_old_advert_cannot_return(registry):
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)
    registry.add_test(sensor.id, NOW, "good")
    moved = Sensor(sensor.wallet, prefix="2a01:4f8:9:9::/64", time=NOW + 5, key=sensor.key, owners=sensor.owners)
    assert registry.add_advert(moved.advert, NOW + 5) and not registry.add_advert(sensor.advert, NOW + 6)
    found = registry.one(sensor.id, NOW + 6)
    assert moved.advert["address"] in found["url"] and found["tested_here"]["tests_7_days"] == 1 and found["first_seen"] == NOW


def test_only_the_owner_withdraws(registry):
    sensor, thief = Sensor(), Key.new()
    registry.add_advert(sensor.advert, NOW)
    for wrong in (documents.withdrawal(thief, sensor.owners, NOW), {"owners": sensor.owners}, None, {},
                  documents.withdrawal(thief, [documents.owner_statement(thief, sensor.key.public, NOW)], NOW)):
        with pytest.raises(Refused):
            registry.add_withdrawal(wrong, NOW)
    registry.add_withdrawal(documents.withdrawal(sensor.wallet, sensor.owners, NOW), NOW)
    assert registry.find(NOW)[0] == 0 and registry.one(sensor.id, NOW)["withdrawn"] and registry.to_test() == []
    registry.add_advert(Sensor(sensor.wallet, key=sensor.key, time=NOW + 100, owners=sensor.owners).advert, NOW + 100)
    assert registry.find(NOW)[0] == 0  # a newer advert alone does not bring it back; the owner's signature does
    owners = documents.change_owner(sensor.wallet, sensor.owners, NOW + 150)
    registry.add_advert(Sensor(sensor.wallet, key=sensor.key, time=NOW + 200, owners=owners).advert, NOW + 200)
    assert registry.find(NOW + 200)[0] == 1


def test_thief_cannot_take_over_a_listing(registry):
    sensor, thief = Sensor(), Key.new()
    registry.add_advert(sensor.advert, NOW)
    stolen = Sensor(thief, key=sensor.key, time=NOW + 60)
    with pytest.raises(Refused, match="another owner's sensor"):
        registry.add_advert(stolen.advert, NOW + 60)
    spare = Key.new()
    owners = documents.change_owner(sensor.wallet, sensor.owners, NOW + 70, new_sensor_public=spare.public)
    assert registry.add_advert(Sensor(sensor.wallet, key=spare, time=NOW + 80, owners=owners).advert, NOW + 80)
    for late in (stolen.advert, Sensor(sensor.wallet, key=sensor.key, time=NOW + 90, owners=sensor.owners).advert):
        with pytest.raises(Refused):
            registry.add_advert(late, NOW + 90)
    total, listed = registry.find(NOW + 90)
    assert total == 1 and listed[0]["sensor_id"] == sensor.id and listed[0]["sensor_key"] == spare.public


def test_invited_sellers_and_trust():
    registry, known, stranger = Registry(":memory:"), Sensor(), Sensor()
    registry.invite(known.wallet.public, "Garden Lab", NOW)
    registry.add_advert(known.advert, NOW)
    with pytest.raises(Refused, match="by invitation"):
        registry.add_advert(stranger.advert, NOW)
    assert (registry.one(known.id, NOW)["trust"], registry.one(known.id, NOW)["owner_name"]) == ("owner known", "Garden Lab")
    registry.open_to_all = True
    registry.add_advert(stranger.advert, NOW)
    assert ids(registry.find(NOW, trust=1)) == [known.id] and registry.one(stranger.id, NOW)["trust"] == "key only"
    registry.mark_checked(stranger.id, "Compared for a week", NOW)
    assert ids(registry.find(NOW, sort="trust")) == [stranger.id, known.id] and ids(registry.find(NOW, trust=2)) == [stranger.id]
    spare = Key.new()
    owners = documents.change_owner(stranger.wallet, stranger.owners, NOW, new_sensor_public=spare.public)
    registry.add_advert(Sensor(stranger.wallet, key=spare, time=NOW + 1, owners=owners).advert, NOW + 1)
    assert registry.one(stranger.id, NOW)["trust"] == "key only"  # another sensor: it has to be checked again
    for bad in (("zz", "x"), (known.wallet.public, "")):
        with pytest.raises(Refused):
            registry.invite(*bad, NOW)
    with pytest.raises(Refused):
        registry.mark_checked("nobody", "x", NOW)


def test_two_versions_of_an_hour_are_caught(registry):
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)
    assert prober.test_all(registry, network(sensor), NOW, look_up=no_chain) == {"good": 1}
    sensor.store = Store(":memory:")
    sensor.store.add(proof.reading(NOW - NOW % 3600 - 1800, "pm2_5", {"pm2_5": "8.0"}))
    sensor.store.close_hours(sensor.key, NOW)
    assert prober.test_all(registry, network(sensor), NOW + 1, look_up=no_chain) == {"bad": 1}
    assert "two versions" in registry.one(sensor.id, NOW)["recent_tests"][0]["reason"]


def test_our_own_tests_give_the_uptime(registry):
    up, down, liar, stranger = Sensor(), Sensor(), Sensor(), Sensor(port=8292)
    for sensor in (up, down, liar, stranger):
        registry.add_advert(sensor.advert, NOW)
    honest = liar.get
    liar.get = lambda url: {**honest(url), **({"readings": 5} if "sample" in url else {})}
    other = Sensor()
    stranger.get = other.get
    counts = prober.test_all(registry, network(up, liar, stranger), NOW, look_up=no_chain)
    assert counts == {"bad": 2, "good": 1, "offline": 1}
    prober.test_all(registry, network(up, down), NOW + 600, look_up=no_chain)
    assert ids(registry.find(NOW + 600))[0] == up.id
    assert registry.one(up.id, NOW)["tested_here"]["uptime_7_days"] == 1
    assert registry.one(down.id, NOW)["tested_here"]["uptime_7_days"] == 0.5
    assert registry.one(up.id, NOW)["last_hour"] and registry.one(up.id, NOW)["sample"][0]["values"] == {"pm2_5": "7.0"}
    assert set(ids(registry.find(NOW + 600, online=True))) == {up.id, down.id}


def test_new_sensor_and_new_price_are_noticed(registry):
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)
    sensor.store = Store(":memory:")
    assert prober.test_all(registry, network(sensor), NOW, look_up=no_chain) == {"new": 1}
    sensor.advert = Sensor(sensor.wallet, price=7, key=sensor.key, time=NOW + 5, modifier=sensor.modifier, owners=sensor.owners).advert
    prober.test_all(registry, network(sensor), NOW + 10, look_up=no_chain)
    assert registry.find(NOW)[1][0]["price_sats_per_reading"] == 7


def test_one_owner_cannot_fill_the_list(registry, monkeypatch):
    monkeypatch.setattr("sensora_indexer.v3.registry.MOST_PER_OWNER", 2)
    wallet = Key.new()
    registry.add_advert(Sensor(wallet).advert, NOW)
    registry.add_advert(Sensor(wallet).advert, NOW)
    with pytest.raises(Refused, match="one owner"):
        registry.add_advert(Sensor(wallet).advert, NOW)


def test_over_the_web(registry):
    side = api.Api(registry)
    web = api.make_server("127.0.0.1", 0, side)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    base, sensor = f"http://127.0.0.1:{web.server_port}", Sensor()
    assert buyer.post(base, "/v3/adverts", sensor.advert) == {"listed": True, "new": True}
    found = buyer._get(f"{base}/v3/sensors?kind=pm2_5&sort=price")
    assert found["total"] == 1 and found["sensors"][0]["sensor_id"] == sensor.id
    assert buyer._get(f"{base}/v3/sensors/{sensor.id}")["recent_tests"] == []
    assert "find" in buyer._get(base + "/")
    for bad in ("/v3/sensors?limit=x", "/v3/sensors?sort=x", "/v3/sensors?max_price=-1", "/v3/sensors/zz", "/x"):
        with pytest.raises(urllib.error.HTTPError):
            buyer._get(base + bad)
    with pytest.raises(Refused, match="400"):
        buyer.post(base, "/v3/adverts", {"a": 1})
    with urllib.request.urlopen(base + "/v3/sensors") as answer:
        assert answer.headers["Access-Control-Allow-Origin"] == "*"
    side.limit.total = 0
    with pytest.raises(Refused, match="429"):
        buyer.post(base, "/v3/adverts", sensor.advert)
    buyer.post(base, "/v3/withdrawals", documents.withdrawal(sensor.wallet, sensor.owners, NOW))  # always gets through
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
    registry.invite(wallet.public, "Garden Lab", NOW)
    sensor.step(NOW)

    listed = buyer._get(index_url + "/v3/sensors?simulated=1")["sensors"]
    assert [item["sensor_key"] for item in listed] == [key.public] and buyer._get(index_url + "/v3/sensors")["total"] == 0  # made-up data: hidden
    here = f"http://127.0.0.1:{made['web'].server_port}"  # stands in for the IPv6 address
    reach = lambda url: buyer._get(url.replace(listed[0]["url"], here))  # noqa: E731
    assert prober.test_all(registry, reach, NOW, look_up=no_chain) == {"good": 1}

    person = Key.new()
    advert = documents.check_advert(listed[0]["advert"], NOW)
    order = selling.order(person, key.public, hour, hour + 3600)
    quote = buyer.post(here, "/v3/quote", order)["quote"]
    pay = selling.check_quote(quote, advert, order, 100, NOW)
    # Finding a payment is tested in sensora_agent; here every payment counts as found.
    monkeypatch.setattr(selling.Seller, "_find_payment", lambda self, terms, txid, memo: None)
    readings = selling.collect_all(lambda path, body: buyer.post(here, path, body), person, quote, "ab" * 32, no_chain)
    assert len(readings["readings"]) == 12 and "not recorded" in readings["warnings"][0]
    index.shutdown()
    made["web"].shutdown()


# --- the gateway ----------------------------------------------------------------

def gateway_to(registry, sensor, seen=None):
    """A gateway whose network leads to this sensor only."""
    from sensora_indexer.v3 import gateway as gate

    def load(url, seconds, sent=None):
        if seen is not None:
            seen.append(url)
        if f"[{sensor.advert['address']}]" not in url:
            raise ConnectionRefusedError
        shop, target = sensor.shop, url[url.index("/v3/"):]
        status, body = shop.get(target, NOW) if sent is None else shop.post(target, json.loads(json.dumps(sent)), NOW)
        if status != 200:
            raise urllib.error.HTTPError(url, status, "", {}, io.BytesIO(json.dumps(body).encode()))
        return json.loads(json.dumps(body))
    return gate.Gateway(registry, load)


def test_buyer_without_ipv6_buys_through_the_gateway(registry):
    from sensora_core import selling
    sensor, person, seen = Sensor(), Key.new(), []
    seller = selling.Seller(sensor.key, sensor.store, sensor.advert["owners"][0]["pay_to"], 2)
    seller._find_payment = lambda terms, txid, memo: None  # every payment counts as found here
    sensor.shop = server.Shop(sensor.key, sensor.store, sensor.advert, seller)
    registry.add_advert(sensor.advert, NOW)
    web = api.make_server("127.0.0.1", 0, api.Api(registry, gateway_to(registry, sensor, seen)))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{web.server_port}/v3/via/{sensor.id}"
    found = buyer.check_sensor(base, now=NOW, look_up=no_chain, expect=sensor.id)
    assert found["direct"] is False and any("gateway" in warning for warning in found["warnings"])
    with pytest.raises(Refused, match="another sensor answered"):
        buyer.check_sensor(base, now=NOW, look_up=no_chain, expect="00" * 32)
    hour = NOW - NOW % 3600 - 3600
    order = selling.order(person, sensor.key.public, hour, hour + 3600)
    quote = buyer.post(base, "/v3/quote", order)["quote"]
    done = selling.collect_all(lambda path, body: buyer.post(base, path, body), person, quote, "ab" * 32, no_chain)
    assert len(done["readings"]) == 1
    with pytest.raises(Refused, match="400.*not signed by the buyer"):  # the sensor's own reason comes through
        buyer.post(base, "/v3/readings", {"quote": quote, "claim": selling.claim(Key.new(), quote, "ab" * 32)})
    web.shutdown()


def test_gateway_reaches_nothing_else(registry):
    sensor, seen = Sensor(), []
    sensor.shop = server.Shop(sensor.key, sensor.store, sensor.advert)
    registry.add_advert(sensor.advert, NOW)
    way = api.Api(registry, gateway_to(registry, sensor, seen))
    for target in (f"{sensor.id}/", f"{sensor.id}/admin", f"{sensor.id}/v3/quote", f"{sensor.id}/v3/../x", f"{sensor.id}//evil/v3/advert",
                   f"{sensor.id}@evil/v3/advert", "zz/v3/advert", "", "http://127.0.0.1/v3/advert"):
        assert way.get("/v3/via/" + target, NOW)[0] == 404
    assert way.post(f"/v3/via/{sensor.id}/v3/advert", {}, NOW)[0] == 404 and seen == []
    assert way.get(f"/v3/via/{sensor.id}/v3/advert", NOW)[0] == 200
    assert api.Api(registry).get(f"/v3/via/{sensor.id}/v3/advert", NOW)[0] == 404  # off unless asked for
    registry.add_withdrawal(documents.withdrawal(sensor.wallet, sensor.owners, NOW), NOW)
    assert way.get(f"/v3/via/{sensor.id}/v3/advert", NOW)[0] == 404


def test_gateway_says_when_a_sensor_is_away(registry):
    away, other = Sensor(), Sensor()
    other.shop = None
    registry.add_advert(away.advert, NOW)
    assert api.Api(registry, gateway_to(registry, other)).get(f"/v3/via/{away.id}/v3/advert", NOW) == (
        504, {"error": "The sensor does not answer."})


# --- attacks that an independent check found -----------------------------------------

def test_a_name_cannot_be_borrowed():
    """An owner who was not invited signs a sensor over to one who was, to be listed under that name."""
    registry, known, stranger = Registry(":memory:"), Key.new(), Sensor()
    registry.invite(known.public, "Garden Lab", NOW)
    spare = Key.new()
    offer = documents.change_owner(stranger.wallet, stranger.owners, NOW, known.public, spare.public)
    with pytest.raises(Refused, match="not accepted"):
        registry.add_advert(documents.advert(spare, offer, PUBLIC, address.find_modifier(public_der(spare.public)), 8291,
                                             [{"kind": "co2", "simulated": False}], NOW), NOW)


def test_one_slow_sensor_does_not_hold_the_others(registry):
    fine, slow = Sensor(), Sensor()
    registry.add_advert(fine.advert, NOW)
    registry.add_advert(slow.advert, NOW)

    def late(url):
        raise TimeoutError("the answer took too long")
    slow.get = late
    assert prober.test_all(registry, network(fine, slow), NOW, look_up=no_chain) == {"good": 1, "offline": 1}


def test_many_at_once_get_their_own_answers(registry):
    sensors = [Sensor() for _ in range(6)]
    for sensor in sensors:
        registry.add_advert(sensor.advert, NOW)
    wrong = []

    def ask(sensor):
        for _ in range(100):
            if registry.one(sensor.id, NOW)["sensor_id"] != sensor.id or registry.reachable(sensor.id)["sensor_key"] != sensor.key.public:
                wrong.append(sensor)

    threads = [threading.Thread(target=ask, args=(sensor,)) for sensor in sensors]
    [t.start() for t in threads], [t.join() for t in threads]
    assert wrong == []


def test_copies_of_a_withdrawal_are_kept_once(registry):
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)
    item = documents.withdrawal(sensor.wallet, sensor.owners, NOW)
    registry.add_withdrawal(item, NOW)
    for n in range(1, 6):
        try:
            registry.add_withdrawal({**item, "signature": item["signature"][:n * 2] + " " + item["signature"][n * 2:]}, NOW)
        except Refused:
            pass
    assert len(registry.withdrawals(sensor.id)) == 1


def test_one_buyer_cannot_use_up_a_sensors_patience(registry):
    """Claims that aren't paid count for the one who sends them, not for everyone behind the gateway."""
    sensor = Sensor()
    registry.add_advert(sensor.advert, NOW)

    def unpaid(url, seconds, body=None):
        raise urllib.error.HTTPError(url, 402, "", {}, None)

    way = gateway.Gateway(registry, unpaid)
    answers = [way.pass_on(f"{sensor.id}/v3/readings", {"a": 1}, "198.51.100.7")[0] for _ in range(30)]
    assert answers.count(402) == 10 and answers.count(429) == 20
    assert way.pass_on(f"{sensor.id}/v3/readings", {"a": 1}, "198.51.100.8")[0] == 402
