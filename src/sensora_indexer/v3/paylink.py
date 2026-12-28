"""Payment links: the buyer opens a link or scans a QR code, sees the price in their own wallet, and confirms there.

They follow BIP270, which several BSV wallets speak. The wallet reads a payment request here, signs a transaction that pays
the sensor's owner and carries the order's memo, and hands it over here. The wallet does not put it on the network itself, so
this page passes it on. It holds no key and no money: it can pass a payment on or not, but it can't change one.

What protects the buyer:
- Nothing is passed on unless it pays exactly this order, and the sensor has just shown that it is there to deliver.
- One order takes one payment. A second one is turned down, so trying again can't pay twice.
- When the network turns a payment down, nothing has moved, and the wallet is told so.
- When no service answers, nobody can know yet. The payment is kept and tried again, and the state says "unsure" until it is seen.
"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from sensora_core import documents, payments, selling, web
from sensora_core.documents import Refused, reads_strangers
from sensora_core.encoding import sha256

from .gateway import Gateway
from .registry import Registry

BITAILS = "https://api.bitails.io/tx/broadcast"
ARC = "https://arc.gorillapool.io/v1/tx"
SEEN = ("SEEN_ON_NETWORK", "ACCEPTED_BY_NETWORK", "MINED", "SEEN_MULTIPLE_NODES")
TURNED_DOWN = ("REJECTED", "DOUBLE_SPEND_ATTEMPTED")
EACH, TOTAL = 60, 600     # requests a minute, from one caller and from everyone together
GRACE = 120               # seconds after the quote's last time to pay, for a wallet that was just confirming
AGAIN = 15                # seconds between two tries to pass one payment on
KEEP = 8 * 86400          # seconds; the sensor delivers for a week

SENT, REFUSED, UNSURE = "sent", "refused", "unsure"


def _post(url: str, body: dict) -> tuple[int, dict]:
    asked = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", "User-Agent": "sensora"})
    try:
        with urllib.request.urlopen(asked, timeout=15) as answer:
            return answer.status, json.loads(answer.read(100_000))
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read(100_000))
        except ValueError:
            return error.code, {}


def _vote(url: str, txid: str, status: int, answer) -> str | None:
    """What one service says about a payment. None when it won't serve us at all."""
    if status in (401, 403):
        return None
    if not isinstance(answer, dict) or status in (404, 408, 429) or status >= 500:
        return UNSURE
    state = str(answer.get("txStatus", ""))
    if answer.get("txid") == txid and status < 300 and (url == BITAILS or state in SEEN):
        return SENT
    if re.search(r"already.{0,5}(known|in )", json.dumps(answer).lower()):
        return UNSURE  # it may be there; looking it up decides
    return REFUSED if status >= 400 or state in TURNED_DOWN or answer.get("error") else UNSURE


def pass_on(raw: bytes, txid: str, post=_post, look_up=payments.look_up) -> str:
    """Hands a signed transaction to the network. "sent" once a service has it, "refused" when every one that serves us turned
    it down and nobody has it, and "unsure" otherwise."""
    votes = []
    for url, name in ((BITAILS, "raw"), (ARC, "rawTx")):
        try:
            votes.append(_vote(url, txid, *post(url, {name: raw.hex()})))
        except (OSError, ValueError):
            votes.append(UNSURE)
        if votes[-1] == SENT:
            return SENT
    try:
        if look_up(txid)[0] is not None:
            return SENT
    except (payments.Unreachable, ValueError):
        return UNSURE
    votes = [vote for vote in votes if vote]
    return REFUSED if votes and all(vote == REFUSED for vote in votes) else UNSURE


class PayLinks:
    def __init__(self, registry: Registry, gateway: Gateway, url: str, pass_on=pass_on):
        """url: where wallets reach `get` and `post` of this class, https and without a / at the end."""
        self.registry, self.gateway, self.url, self.pass_on = registry, gateway, url.rstrip("/"), pass_on
        self.limit = web.Limit(EACH, TOTAL)
        with registry.lock, registry.db:
            registry.db.execute("""CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, key TEXT NOT NULL, quote TEXT NOT NULL,
                made INTEGER NOT NULL, state TEXT NOT NULL, txid TEXT, raw TEXT, tried INTEGER NOT NULL DEFAULT 0)""")

    # --- the marketplace page, or a buyer's program ---------------------------

    @reads_strangers
    def make(self, quote: dict, now: int) -> dict:
        """A payment link for a quote that a listed sensor signed."""
        terms = documents._open(quote, "quote", "sensor_key")
        found = self.registry.by_sensor_key(terms["sensor_key"])
        if found is None:
            raise Refused("this sensor is not listed here")
        key, advert = found
        if terms["pay_to"] != documents.check_owners(advert["owners"])["pay_to"]:
            raise Refused("the quote asks to pay someone other than the sensor's owner")
        if any(type(terms[name]) is not int or terms[name] < 1 for name in ("price_sats", "readings", "pay_before")):
            raise Refused("the quote is not in the right form")
        if terms["price_sats"] not in [terms["readings"] * service["price_sats_per_reading"] for service in advert["services"]
                                       if service.get("price_sats_per_reading")]:
            raise Refused("the price is not the one in the sensor's advert")
        if terms["pay_before"] <= now:
            raise Refused("the quote has run out")
        order = selling.memo(quote).removeprefix(payments.MEMO)
        with self.registry.lock, self.registry.db:
            self.registry.db.execute("DELETE FROM orders WHERE made < ? OR state = 'waiting' AND made < ?", (now - KEEP, now - 86400))
            self.registry.db.execute("INSERT OR IGNORE INTO orders (id, key, quote, made, state) VALUES (?, ?, ?, ?, 'waiting')",
                                     (order, key, json.dumps(quote), now))
        request = f"{self.url}/{order}"
        asked = urllib.parse.quote(request, safe="")
        # iPhones open "bitcoin:" links with a wallet app; "pay:" is the form in BIP270, for wallets that read QR codes.
        return {"id": order, "request": request, "link": f"bitcoin:?sv&r={asked}", "bip270": f"pay:?r={asked}"}

    def _order(self, order: str):
        if not re.fullmatch(r"[0-9a-f]{64}", order):
            return None
        with self.registry.lock:
            return self.registry.db.execute("SELECT * FROM orders WHERE id = ?", (order,)).fetchone()

    def _set(self, order: str, state: str, txid: str | None, raw: str | None, tried: int) -> None:
        with self.registry.lock, self.registry.db:
            self.registry.db.execute("UPDATE orders SET state = ?, txid = ?, raw = ?, tried = ? WHERE id = ?", (state, txid, raw, tried, order))

    def state(self, row, now: int) -> dict:
        """Asked by the page until it can collect. An unsure payment is tried again on the way."""
        state = self._try(row, now) if row["state"] == UNSURE else row["state"]
        return {"state": state, "txid": row["txid"] if state in (SENT, UNSURE) else None}

    # --- the wallet -----------------------------------------------------------

    def request(self, row, now: int) -> tuple[int, dict]:
        terms = json.loads(row["quote"])
        if row["state"] != "waiting":
            return 410, {"error": "This order has a payment already."}
        if terms["pay_before"] <= now:
            return 410, {"error": "This price has run out. Ask for a new one."}
        advert = self.registry.reachable(row["key"])
        made_up = advert is not None and any(service.get("simulated") is not False for service in advert["services"])
        return 200, {
            "network": "bitcoin-sv",
            "outputs": [{"amount": terms["price_sats"], "script": payments.pay_script(terms["pay_to"]).hex(), "description": "The sensor's owner"},
                        {"amount": 0, "script": payments.memo_script(payments.MEMO + row["id"]).hex(), "description": "The order's code"}],
            "creationTimestamp": now, "expirationTimestamp": terms["pay_before"],
            "memo": f"Sensora: {terms['readings']} {'made-up ' if made_up else ''}readings"[:50],
            "paymentUrl": f"{self.url}/{row['id']}", "merchantData": row["id"]}

    def take(self, row, payment: dict, now: int) -> dict:
        """The wallet's signed transaction. Answers with BIP270's PaymentACK, where error 1 tells the wallet that nothing was paid."""
        def answer(memo: str, error: int = 0) -> dict:
            return {"payment": {"merchantData": payment.get("merchantData"), "transaction": payment.get("transaction")}, "memo": memo, "error": error}

        terms, sent = json.loads(row["quote"]), payment.get("transaction")
        if not isinstance(sent, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2})+", sent):
            return answer("This is not a signed transaction.", 1)
        raw = bytes.fromhex(sent)
        txid = sha256(sha256(raw))[::-1].hex()
        if row["txid"] and row["txid"] != txid:
            return answer("This order has a payment already. Nothing more was sent.", 1)
        if not row["txid"]:
            if terms["pay_before"] + GRACE <= now:
                return answer("This price has run out. Nothing was sent.", 1)
            if not payments.pays(raw, terms["pay_to"], terms["price_sats"], payments.MEMO + row["id"]):
                return answer("This transaction does not pay this order. Nothing was sent.", 1)
            if not self._answers(row["key"], now):
                return answer("The sensor does not answer just now, so nothing was sent.", 1)
            # Kept before it is sent, so a crash can't hide it. Only one of two at the same moment gets to be the payment.
            with self.registry.lock, self.registry.db:
                if not self.registry.db.execute("UPDATE orders SET state = ?, txid = ?, raw = ? WHERE id = ? AND txid IS NULL",
                                                (UNSURE, txid, raw.hex(), row["id"])).rowcount:
                    return answer("This order has a payment already. Nothing more was sent.", 1)
            row = self._order(row["id"])
        state = self._try(row, now) if row["state"] == UNSURE else row["state"]
        if state == "waiting":
            return answer("The network turned this payment down. Nothing was paid.", 1)
        return answer("Paid. Go back to the page for your readings." if state == SENT else
                      "Received, but the network has not confirmed it yet. Don't pay again; the page shows when it is there.")

    def _answers(self, key: str, now: int) -> bool:
        nonce = os.urandom(16).hex()
        status, live = self.gateway.pass_on(f"{key}/v3/live?nonce={nonce}")
        advert = self.registry.reachable(key)
        try:
            return status == 200 and advert is not None and bool(documents.check_live(live, advert, nonce, now))
        except Refused:
            return False

    def _try(self, row, now: int) -> str:
        """Passes a kept payment on, and returns the order's state after it."""
        with self.registry.lock, self.registry.db:
            if not self.registry.db.execute("UPDATE orders SET tried = ? WHERE id = ? AND state = ? AND tried <= ?",
                                            (now, row["id"], UNSURE, now - AGAIN)).rowcount:
                return self._order(row["id"])["state"]
        found = self.pass_on(bytes.fromhex(row["raw"]), row["txid"])
        if found == SENT:
            self._set(row["id"], SENT, row["txid"], None, now)
        elif found == REFUSED:
            self._set(row["id"], "waiting", None, None, 0)
        return self._order(row["id"])["state"]

    # --- the web side ---------------------------------------------------------

    def get(self, target: str, now: int, caller: str = "") -> tuple[int, dict]:
        """`target` is what follows /v3/pay/."""
        order, _, rest = target.partition("?")[0].partition("/")
        row = self._order(order)
        if row is None or rest not in ("", "state"):
            return 404, {"error": "There is no such order."}
        if not self.limit.allows(caller):
            return 429, {"error": "Too many just now. Try again in a minute."}
        return (200, self.state(row, now)) if rest else self.request(row, now)

    def post(self, target: str, body: dict, now: int, caller: str = "") -> tuple[int, dict]:
        if not self.limit.allows(caller):
            return 429, {"error": "Too many just now. Try again in a minute."}
        if not target:
            return 200, self.make(body, now)
        row = self._order(target)
        if row is None or not isinstance(body, dict):
            return 404, {"error": "There is no such order."}
        return 200, self.take(row, body, now)
