"""What the indexer knows: each sensor's newest signed advert, its owner's withdrawal, and our own tests of it.

A sensor is known by its key. When it moves to another address, its history stays with it.
Nothing a seller says about its own reliability is stored; the figures come from our tests only.
"""
import ipaddress
import json
import sqlite3
import threading

from sensora_core import documents
from sensora_core.documents import Refused

KEEP_TESTS = 30 * 86400
WINDOW = 7 * 86400          # the days that uptime covers
MOST_PER_OWNER = 200
SORTS = {
    "uptime": "uptime IS NULL, uptime DESC, tests DESC, first_seen",
    "price": "price IS NULL, price, uptime DESC, first_seen",
    "freshest": "last_sample IS NULL, last_sample DESC, first_seen",
    "newest": "first_seen DESC",
    "oldest": "first_seen",
}


class Registry:
    def __init__(self, file: str = "sensora_index_v3.db", allow_private: bool = False):
        """allow_private is for tests: normally only public IPv6 addresses are listed, since we connect to them."""
        self.allow_private, self.lock = allow_private, threading.RLock()
        self.db = sqlite3.connect(file, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS sensors (
                key TEXT PRIMARY KEY, owner TEXT NOT NULL, time INTEGER NOT NULL, first_seen INTEGER NOT NULL,
                kinds TEXT NOT NULL, area TEXT, price INTEGER, simulated INTEGER NOT NULL, withdrawn INTEGER NOT NULL,
                last_sample INTEGER, advert TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS withdrawals (key TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY (key, document));
            CREATE TABLE IF NOT EXISTS tests (key TEXT NOT NULL, time INTEGER NOT NULL, result TEXT NOT NULL, reason TEXT);
            CREATE INDEX IF NOT EXISTS tests_by_key ON tests (key, time);
        """)

    def add_advert(self, advert: dict, now: int) -> bool:
        """True when it is news. Raises Refused when it is not a good advert."""
        try:
            body = documents.check_advert(advert, now)
            key, owner, services = body["sensor_key"], body["owner"]["wallet_key"], body["services"]
            place = ipaddress.IPv6Address(body["address"])
            if type(body["port"]) is not int or not 1024 <= body["port"] <= 65535:
                raise Refused("the port must be from 1024 to 65535")
            if not services or len(services) > 20 or not all(isinstance(s["kind"], str) and 0 < len(s["kind"]) <= 40
                                                             and "," not in s["kind"] for s in services):
                raise Refused("the advert must name 1 to 20 services")
            prices = [s["price_sats_per_reading"] for s in services if s.get("price_sats_per_reading") is not None]
            if not all(type(p) is int and 0 < p < 2 ** 50 for p in prices):
                raise Refused("a price must be a whole number of satoshis")
            area = body["area"]
            if area is not None and not (isinstance(area, str) and area.isascii() and area.isalnum() and len(area) <= 4):
                raise Refused("the area must be a geohash of 4 characters at most")
        except (AttributeError, KeyError, TypeError, ipaddress.AddressValueError):
            raise Refused("the advert is not in the right form") from None
        if not self.allow_private and (not place.is_global or place.is_multicast or place.ipv4_mapped or place.sixtofour):
            raise Refused("the sensor's address is not a public IPv6 address")
        with self.lock, self.db:
            known = self.db.execute("SELECT time, owner FROM sensors WHERE key = ?", (key,)).fetchone()
            if known and body["time"] <= known["time"]:
                return False
            if not known or known["owner"] != owner:
                count = self.db.execute("SELECT COUNT(*) FROM sensors WHERE owner = ?", (owner,)).fetchone()[0]
                if count >= MOST_PER_OWNER:
                    raise Refused(f"one owner can list {MOST_PER_OWNER} sensors here")
            self.db.execute("""
                INSERT INTO sensors VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?) ON CONFLICT (key) DO UPDATE SET
                    owner = excluded.owner, time = excluded.time, kinds = excluded.kinds, area = excluded.area,
                    price = excluded.price, simulated = excluded.simulated, advert = excluded.advert""",
                (key, owner, body["time"], now, "," + ",".join(s["kind"] for s in services) + ",",
                 area.lower() if area else None, min(prices, default=None),
                 int(any(s.get("simulated") is not False for s in services)), json.dumps(advert)))
            self._refresh_withdrawn(key, now)
        return True

    def add_withdrawal(self, item: dict, now: int) -> None:
        key = item.get("sensor_key") if isinstance(item, dict) else None
        with self.lock:
            row = self.db.execute("SELECT advert FROM sensors WHERE key = ?", (str(key),)).fetchone()
            if row is None:
                raise Refused("this sensor is not listed here")
            try:
                documents.check_advert(json.loads(row["advert"]), now, [item])
            except Refused as reason:
                if "withdrawn" not in str(reason):
                    raise
            except (KeyError, TypeError):
                raise Refused("the withdrawal is not in the right form") from None
            else:
                raise Refused("this is not a withdrawal signed by the sensor's owner")
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO withdrawals VALUES (?, ?)", (key, json.dumps(item, sort_keys=True)))
                self._refresh_withdrawn(key, now)

    def _refresh_withdrawn(self, key: str, now: int) -> None:
        advert = json.loads(self.db.execute("SELECT advert FROM sensors WHERE key = ?", (key,)).fetchone()["advert"])
        try:
            documents.check_advert(advert, now, self.withdrawals(key))
            gone = 0
        except Refused:
            gone = 1
        self.db.execute("UPDATE sensors SET withdrawn = ? WHERE key = ?", (gone, key))

    def withdrawals(self, key: str) -> list[dict]:
        return [json.loads(row["document"]) for row in self.db.execute("SELECT document FROM withdrawals WHERE key = ?", (key,))]

    def to_test(self) -> list[dict]:
        return [json.loads(row["advert"]) for row in self.db.execute("SELECT advert FROM sensors WHERE withdrawn = 0")]

    def add_test(self, key: str, now: int, result: str, reason: str | None = None, last_sample: int | None = None) -> None:
        """result: good, new (no signed hour yet), bad (answers, but wrongly) or offline"""
        with self.lock, self.db:
            self.db.execute("INSERT INTO tests VALUES (?, ?, ?, ?)", (key, now, result, reason))
            self.db.execute("DELETE FROM tests WHERE time < ?", (now - KEEP_TESTS,))
            if last_sample is not None:
                self.db.execute("UPDATE sensors SET last_sample = ? WHERE key = ?", (last_sample, key))

    _LIST = """
        SELECT * FROM (SELECT s.*, t.tests, t.uptime,
                (SELECT result FROM tests WHERE key = s.key ORDER BY time DESC, rowid DESC LIMIT 1) AS last_result
            FROM sensors s LEFT JOIN (SELECT key, COUNT(*) AS tests, AVG(result IN ('good', 'new')) AS uptime
                FROM tests WHERE time > :since GROUP BY key) t ON t.key = s.key) """

    def find(self, now: int, kind: str | None = None, area: str | None = None, max_price: int | None = None,
             simulated: bool = False, online: bool = False, sort: str = "uptime", limit: int = 50,
             offset: int = 0) -> tuple[int, list[dict]]:
        """(how many match, one page of them). Simulated sensors are left out unless asked for."""
        if sort not in SORTS:
            raise Refused(f"sort is one of: {', '.join(SORTS)}")
        where, values = ["withdrawn = 0"], {"since": now - WINDOW, "limit": max(1, min(limit, 200)), "offset": max(0, offset)}
        if not simulated:
            where.append("simulated = 0")
        if online:
            where.append("last_result IN ('good', 'new')")
        if kind:
            where.append("instr(kinds, :kind) > 0")
            values["kind"] = f",{kind},"
        if area:
            where.append("substr(area, 1, length(:area)) = :area")
            values["area"] = area.lower()[:4]
        if max_price is not None:
            where.append("price <= :max_price")
            values["max_price"] = max_price
        rest = f"WHERE {' AND '.join(where)}"
        with self.lock:
            total = self.db.execute(f"SELECT COUNT(*) FROM ({self._LIST}{rest})", values).fetchone()[0]
            rows = self.db.execute(f"{self._LIST}{rest} ORDER BY {SORTS[sort]}, key LIMIT :limit OFFSET :offset", values).fetchall()
        return total, [self._show(row) for row in rows]

    def one(self, key: str, now: int) -> dict | None:
        with self.lock:
            row = self.db.execute(f"{self._LIST}WHERE key = :key", {"since": now - WINDOW, "key": key}).fetchone()
            if row is None:
                return None
            tests = self.db.execute("SELECT time, result, reason FROM tests WHERE key = ? ORDER BY time DESC, rowid DESC LIMIT 50",
                                    (key,)).fetchall()
            return {**self._show(row), "withdrawn": bool(row["withdrawn"]), "withdrawals": self.withdrawals(key),
                    "recent_tests": [dict(test) for test in tests]}

    @staticmethod
    def _show(row: sqlite3.Row) -> dict:
        advert = json.loads(row["advert"])
        return {"sensor_key": row["key"], "url": f"http://[{advert['address']}]:{advert['port']}", "area": row["area"],
                "services": advert["services"], "price_sats_per_reading": row["price"], "simulated": bool(row["simulated"]),
                "first_seen": row["first_seen"], "last_sample": row["last_sample"],
                "tested_here": {"last_result": row["last_result"], "tests_7_days": row["tests"] or 0,
                                "uptime_7_days": None if row["uptime"] is None else round(row["uptime"], 4)},
                "advert": advert}
