"""Payment links, with a stand-in for the buyer's wallet and made-up transactions. Nothing reaches the network."""
import json
import re
import urllib.error
import urllib.parse

import pytest
from sensora_core import documents, payments, selling, server
from sensora_core.encoding import base58check, sha256
from sensora_core.keys import Key

from sensora_indexer.v3 import api, gateway, paylink
from sensora_indexer.v3.registry import Registry
from test_index import NOW, Sensor

HOUR = NOW - NOW % 3600 - 3600
URL = "https://market.example/api/pay"


def signed(outputs, spends=1):
    """A made-up transaction: one input, and these [(satoshis, script)]."""
    raw = b"\1\0\0\0\1" + bytes([spends]) * 32 + bytes(4) + b"\0" + b"\xff" * 4 + bytes([len(outputs)])
    raw += b"".join(sats.to_bytes(8, "little") + bytes([len(script)]) + script for sats, script in outputs) + bytes(4)
    return raw.hex(), sha256(sha256(raw))[::-1].hex()


class Market:
    def __init__(self, simulated=False):
        self.registry, self.sensor, self.chain, self.sent, self.says = Registry(":memory:", open_to_all=True), Sensor(simulated=simulated), {}, [], "sent"
        self.registry.add_advert(self.sensor.advert, NOW)
        self.seller = selling.Seller(self.sensor.key, self.sensor.store, self.sensor.advert["owners"][0]["pay_to"], 2,
                                     look_up=lambda txid: (self.chain.get(txid), False))
        self.shop, self.up = server.Shop(self.sensor.key, self.sensor.store, self.sensor.advert, self.seller), True
        self.api = api.Api(self.registry, gateway.Gateway(self.registry, self.load), None)
        self.api.links = paylink.PayLinks(self.registry, self.api.gateway, URL, self.pass_on)
        self.buyer = Key.new()
        self.quote = self.shop.post("/v3/quote", selling.order(self.buyer, self.sensor.key.public, HOUR, HOUR + 3600), NOW)[1]["quote"]

    def load(self, url, seconds, body=None):
        if not self.up:
            raise ConnectionRefusedError
        target = "/v3/" + url.split("/v3/", 1)[1]
        status, answer = self.shop.get(target, NOW) if body is None else self.shop.post(target, body, NOW)
        if status != 200:
            raise urllib.error.HTTPError(url, status, "", {}, None)
        return json.loads(json.dumps(answer))

    def pass_on(self, raw, txid):
        self.sent.append(txid)
        if self.says == "sent":
            self.chain[txid] = raw
        return self.says

    def ask(self, path, body=None, now=NOW):
        path = path.replace(URL, "/v3/pay")
        return self.api.post(path, body, now) if body is not None else self.api.get(path, now)


def read_link(link):
    """As a wallet does: the address after r=, which must be https."""
    assert link.startswith(("bitcoin:?", "pay:?"))
    r = dict(part.partition("=")[::2] for part in link.partition("?")[2].split("&"))["r"]
    assert urllib.parse.unquote(r).startswith("https://")
    return urllib.parse.unquote(r)


def pay(market, link, now=NOW, spends=1, change=lambda outputs: outputs):
    """The stand-in wallet: reads the request, signs what it asks for, and hands that over."""
    status, asked = market.ask(read_link(link), now=now)
    assert status == 200 and re.fullmatch(r"bitcoin([-_]?sv)?", asked["network"]) and now <= asked["expirationTimestamp"]
    assert all(type(o["amount"]) is int and re.fullmatch(r"([0-9a-f]{2})+", o["script"]) for o in asked["outputs"]) and len(asked["memo"]) <= 50
    raw, txid = signed(change([(o["amount"], bytes.fromhex(o["script"])) for o in asked["outputs"]] + [(9000, payments.pay_script("1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH"))]), spends)
    status, ack = market.ask(asked["paymentUrl"], {"merchantData": asked["merchantData"], "transaction": raw}, now)
    assert status == 200 and ack["payment"]["transaction"] == raw
    return ack, txid


def test_a_person_pays_by_link_and_gets_the_readings():
    market = Market()
    status, made = market.ask("/v3/pay", market.quote)
    assert status == 200 and selling.memo(market.quote) == "sensora3:" + made["id"]
    assert read_link(made["link"]) == read_link(made["bip270"]) == made["request"]
    assert market.ask(f"/v3/pay/{made['id']}/state") == (200, {"state": "waiting", "txid": None})
    ack, txid = pay(market, made["link"])
    assert ack["error"] == 0 and market.sent == [txid]
    assert market.ask(f"/v3/pay/{made['id']}/state") == (200, {"state": "sent", "txid": txid})
    got = selling.collect_all(lambda path, body: market.load("x" + path, 9, body), market.buyer, market.quote, txid, lambda _: (None, False))
    assert len(got["readings"]) == 1
    assert market.ask(made["request"])[0] == 410  # a second person can't pay the same order


def test_made_up_readings_are_called_so_in_the_wallet():
    market = Market(simulated=True)
    made = market.ask("/v3/pay", market.quote)[1]
    assert market.ask(made["request"])[1]["memo"] == "Sensora: 1 made-up readings"


def test_a_payment_that_is_not_this_order_is_not_passed_on():
    market = Market()
    link = market.ask("/v3/pay", market.quote)[1]["link"]
    other = (0, payments.memo_script("sensora3:" + "ab" * 32))
    for change in (lambda o: o[1:], lambda o: [o[0], o[2]], lambda o: [(o[0][0] - 1, o[0][1])] + o[1:], lambda o: [o[0], other], lambda o: o + [other]):
        assert pay(market, link, change=change)[0]["error"] == 1
    for junk in (None, "", "zz", "abc", "00", 5, ["00"], "00" * 300):
        assert market.ask(read_link(link), {"transaction": junk})[1]["error"] == 1
    assert market.sent == []
    assert pay(market, link)[0]["error"] == 0


def test_nothing_is_sent_when_the_sensor_is_away_or_the_price_has_run_out():
    market = Market()
    link = market.ask("/v3/pay", market.quote)[1]["link"]
    asked = market.ask(read_link(link))[1]
    raw, _ = signed([(o["amount"], bytes.fromhex(o["script"])) for o in asked["outputs"]])
    market.up = False
    assert "nothing was sent" in market.ask(asked["paymentUrl"], {"transaction": raw})[1]["memo"]
    market.up = True
    late = asked["expirationTimestamp"] + 121
    assert market.ask(read_link(link), now=late)[0] == 410
    assert market.ask(asked["paymentUrl"], {"transaction": raw}, late)[1]["error"] == 1 and market.sent == []


def test_a_second_payment_for_one_order_is_turned_down():
    market = Market()
    link = market.ask("/v3/pay", market.quote)[1]["link"]
    asked = market.ask(read_link(link))[1]
    outputs = [(o["amount"], bytes.fromhex(o["script"])) for o in asked["outputs"]]
    first, second = signed(outputs, 1), signed(outputs, 2)
    assert market.ask(asked["paymentUrl"], {"transaction": first[0]})[1]["error"] == 0
    assert market.ask(asked["paymentUrl"], {"transaction": second[0]})[1]["error"] == 1
    assert market.ask(asked["paymentUrl"], {"transaction": first[0]})[1]["error"] == 0  # the same one again is fine
    assert market.sent == [first[1]]


def test_refused_by_the_network_leaves_the_order_open():
    market = Market()
    made, market.says = market.ask("/v3/pay", market.quote)[1], "refused"
    ack, _ = pay(market, made["link"])
    assert ack["error"] == 1 and "Nothing was paid" in ack["memo"]
    assert market.ask(f"/v3/pay/{made['id']}/state")[1] == {"state": "waiting", "txid": None}
    market.says = "sent"
    assert pay(market, made["link"], spends=2)[0]["error"] == 0


def test_unsure_is_kept_and_tried_again():
    market = Market()
    made, market.says = market.ask("/v3/pay", market.quote)[1], "unsure"
    ack, txid = pay(market, made["link"])
    assert ack["error"] == 0 and "Don't pay again" in ack["memo"]
    state = f"/v3/pay/{made['id']}/state"
    assert market.ask(state)[1] == {"state": "unsure", "txid": txid} and len(market.sent) == 1  # not at every call
    market.says = "sent"
    assert market.ask(state, now=NOW + 20)[1] == {"state": "sent", "txid": txid} and market.sent == [txid, txid]


def test_only_a_quote_of_a_listed_sensor_that_pays_its_owner():
    market, stranger = Market(), Market()
    thief = base58check(b"\0" + bytes(20))
    changed = {k: v for k, v in market.quote.items() if k != "signature"}
    for bad in (stranger.quote, {**market.quote, "price_sats": 1}, {}, [], "x",
                documents._signed(market.sensor.key, "quote", {**changed, "pay_to": thief}),
                documents._signed(market.sensor.key, "quote", {**changed, "price_sats": 3}),
                documents._signed(market.sensor.key, "quote", {**changed, "price_sats": -2, "readings": -1}),
                documents._signed(market.sensor.key, "quote", {**changed, "pay_before": NOW})):
        assert market.ask("/v3/pay", bad)[0] == 400
    for path in ("/v3/pay/x", "/v3/pay/" + "0" * 64, "/v3/pay/" + "0" * 64 + "/state"):
        assert market.ask(path)[0] == 404 and market.ask(path, {})[0] == 404
    assert api.Api(market.registry, None).post("/v3/pay", market.quote, NOW)[0] == 404  # off unless it is switched on


@pytest.mark.parametrize("bitails, arc, found, result", [
    ((200, {"txid": "T"}), None, None, "sent"),
    ((200, {"txid": "other"}), (200, {"txid": "T", "txStatus": "SEEN_ON_NETWORK"}), None, "sent"),
    ((200, {"error": {"code": 64}}), (465, {"title": "fee too low"}), None, "refused"),
    ((400, {"error": "missing inputs, already spent"}), (401, {}), None, "refused"),
    ((400, {"error": "x"}), (200, {"txid": "T", "txStatus": "REJECTED"}), b"raw", "sent"),
    ((400, {"error": "txn-already-known"}), (401, {}), None, "unsure"),
    ((400, {"error": "x"}), (503, {}), None, "unsure"),
    ((401, {}), (403, {}), None, "unsure"),
    (OSError(), OSError(), None, "unsure"),
    ((400, {"error": "x"}), (400, {}), payments.Unreachable(), "unsure"),
    ((200, {"txid": "T"}), (200, {"txid": "T", "txStatus": "RECEIVED"}), None, "sent"),
    (OSError(), (200, {"txid": "T", "txStatus": "RECEIVED"}), None, "unsure"),
])
def test_what_the_network_services_say(bitails, arc, found, result):
    asked = []

    def post(url, body):
        asked.append(url)
        answer = bitails if url == paylink.BITAILS else arc
        if isinstance(answer, Exception):
            raise answer
        return answer

    def look_up(txid):
        if isinstance(found, Exception):
            raise found
        return found, False
    assert paylink.pass_on(b"\1", "T", post, look_up) == result and len(asked) <= 2
