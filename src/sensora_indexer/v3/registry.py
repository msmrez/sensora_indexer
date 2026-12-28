"""What the indexer knows: each sensor's newest signed advert, its owner's withdrawal, and our own tests of it.

A sensor is known by its identity (first key and first owner together), so its history stays when its address, key or
owner changes, and a thief cannot take it over. Nothing a seller says about its own reliability is stored; the figures
come from our tests only.

Trust is what we know beyond the signatures: "key only", "owner known" (we invited the owner by name) or "checked" (someone
compared the sensor with a reference sensor). It is set here, by hand, never by a seller.
"""
import ipaddress
import hashlib
import json
import re
import sqlite3
import threading

from sensora_core import documents
from sensora_core.documents import Refused

KEEP_TESTS = 30 * 86400
WINDOW = 7 * 86400          # the days that uptime covers
MOST_PER_OWNER = 200
TRUST = ("key only", "owner known", "checked")
SORTS = {
    "trust": "trust DESC, uptime IS NULL, uptime DESC, first_seen",
    "uptime": "uptime IS NULL, uptime DESC, tests DESC, first_seen",
    "price": "price IS NULL, price, uptime DESC, first_seen",
    "freshest": "last_hour IS NULL, last_hour DESC, first_seen",
    "newest": "first_seen DESC",
    "oldest": "first_seen",
}


class Registry:
    def __init__(self, file: str = "sensora_index_v3.db", allow_private: bool = False, open_to_all: bool = False):
        """open_to_all: list sensors of owners who were not invited too. allow_private is for tests: normally only public
        IPv6 addresses are listed, since we connect to them."""
        self.allow_private, self.open_to_all, self.lock = allow_private, open_to_all, threading.RLock()
        self.db = sqlite3.connect(file, check_same_thread=False)  # shared, so every use holds the lock until its rows are read
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS sensors (
                key TEXT PRIMARY KEY, sensor_key TEXT NOT NULL UNIQUE, owner TEXT NOT NULL, time INTEGER NOT NULL, first_seen INTEGER NOT NULL,
                kinds TEXT NOT NULL, area TEXT, price INTEGER, simulated INTEGER NOT NULL, withdrawn INTEGER NOT NULL,
                last_hour INTEGER, recorded TEXT, sample TEXT, advert TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS used_keys (sensor_key TEXT PRIMARY KEY, key TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS invited (owner TEXT PRIMARY KEY, name TEXT NOT NULL, time INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS checked (key TEXT PRIMARY KEY, sensor_key TEXT NOT NULL, note TEXT NOT NULL, time INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS hours (key TEXT NOT NULL, start INTEGER NOT NULL, fingerprint TEXT NOT NULL,
                PRIMARY KEY (key, start));
            CREATE TABLE IF NOT EXISTS withdrawals (key TEXT NOT NULL, says TEXT NOT NULL, document TEXT NOT NULL,
                                                    PRIMARY KEY (key, says));
            CREATE TABLE IF NOT EXISTS tests (key TEXT NOT NULL, time INTEGER NOT NULL, result TEXT NOT NULL, reason TEXT);
            CREATE INDEX IF NOT EXISTS tests_by_key ON tests (key, time);
        """)

    def add_advert(self, advert: dict, now: int) -> bool:
        """True when it is news. Raises Refused when it is not a good advert."""
        try:
            body = documents.check_advert(advert, now)
            key, owner, services = body["sensor_id"], body["owner"]["wallet_key"], body["services"]
            place = ipaddress.IPv6Address(body["address"])
            if type(body["port"]) is not int or not 1024 <= body["port"] <= 65535:
                raise Refused("the port must be from 1024 to 65535")
            prices = [s["price_sats_per_reading"] for s in services if s.get("price_sats_per_reading") is not None]
            area = body["area"]
            if area is not None and not (isinstance(area, str) and area.isascii() and area.isalnum() and len(area) <= 9):
                raise Refused("the area must be a geohash of 9 characters at most")
        except (AttributeError, KeyError, TypeError, ipaddress.AddressValueError):
            raise Refused("the advert is not in the right form") from None
        if not self.allow_private and (not place.is_global or place.is_multicast or place.ipv4_mapped or place.sixtofour):
            raise Refused("the sensor's address is not a public IPv6 address")
        with self.lock, self.db:
            if not self.open_to_all and not self.db.execute("SELECT 1 FROM invited WHERE owner = ?", (owner,)).fetchone():
                raise Refused("this list is by invitation for now, and this owner is not on it")
            user = self.db.execute("SELECT key FROM used_keys WHERE sensor_key = ?", (body["sensor_key"],)).fetchone()
            if user and user["key"] != key:
                raise Refused("this sensor key belongs to another owner's sensor")
            known = self.db.execute("SELECT time, owner, advert FROM sensors WHERE key = ?", (key,)).fetchone()
            if known:
                before = json.loads(known["advert"])["owners"]
                if not documents.continues(body["owners"], before):
                    raise Refused("the owner is not the one known here, and the known owner did not sign the change")
                if len(body["owners"]) == len(before) and body["time"] <= known["time"]:
                    return False
            if not known or known["owner"] != owner:
                count = self.db.execute("SELECT COUNT(*) FROM sensors WHERE owner = ?", (owner,)).fetchone()[0]
                if count >= MOST_PER_OWNER:
                    raise Refused(f"one owner can list {MOST_PER_OWNER} sensors here")
            self.db.execute("""
                INSERT INTO sensors VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL, ?) ON CONFLICT (key) DO UPDATE SET
                    sensor_key = excluded.sensor_key, owner = excluded.owner, time = excluded.time, kinds = excluded.kinds, area = excluded.area,
                    price = excluded.price, simulated = excluded.simulated, advert = excluded.advert""",
                (key, body["sensor_key"], owner, body["time"], now, "," + ",".join(s["kind"] for s in services) + ",",
                 area.lower() if area else None, min(prices, default=None),
                 int(any(s.get("simulated") is not False for s in services)), json.dumps(advert)))
            self.db.execute("INSERT OR IGNORE INTO used_keys VALUES (?, ?)", (body["sensor_key"], key))
            self._refresh_withdrawn(key)
        return True

    def invite(self, owner: str, name: str, now: int) -> None:
        """`owner` is the public key of a wallet. `name` is shown to buyers."""
        if not re.fullmatch(r"0[23][0-9a-f]{64}", owner) or not 0 < len(name) <= 80:
            raise Refused("give the owner's public wallet key (66 hex digits) and a name")
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO invited VALUES (?, ?, ?)", (owner, name, now))

    def mark_checked(self, key: str, note: str, now: int) -> None:
        """Counts for the sensor's present key only: a replaced sensor has to be checked again."""
        with self.lock, self.db:
            done = self.db.execute("INSERT OR REPLACE INTO checked SELECT key, sensor_key, ?, ? FROM sensors WHERE key = ?",
                                   (note[:200], now, key)).rowcount
        if not done:
            raise Refused("this sensor is not listed here")

    def add_withdrawal(self, item: dict, now: int) -> None:
        try:
            key = documents.check_owners(item["owners"])["sensor_id"]
        except (KeyError, TypeError):
            raise Refused("the withdrawal is not in the right form") from None
        with self.lock, self.db:
            row = self.db.execute("SELECT advert FROM sensors WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise Refused("this sensor is not listed here")
            if not documents.withdrawn(json.loads(row["advert"])["owners"], [item]):
                raise Refused("this is not a withdrawal signed by the sensor's present owner")
            # Kept by what it says and not by its signature, which others can write in a second way.
            says = json.dumps({name: value for name, value in item.items() if name != "signature"}, sort_keys=True)
            self.db.execute("INSERT OR IGNORE INTO withdrawals VALUES (?, ?, ?)",
                            (key, hashlib.sha256(says.encode()).hexdigest(), json.dumps(item, sort_keys=True)))
            self._refresh_withdrawn(key)

    def _refresh_withdrawn(self, key: str) -> None:
        advert = json.loads(self.db.execute("SELECT advert FROM sensors WHERE key = ?", (key,)).fetchone()["advert"])
        gone = documents.withdrawn(advert["owners"], self.withdrawals(key))
        self.db.execute("UPDATE sensors SET withdrawn = ? WHERE key = ?", (int(gone), key))

    def add_hours(self, key: str, fingerprints: dict[int, str]) -> int | None:
        """Remembers the signed hours we were shown. Returns the start of an hour that was signed in two versions."""
        with self.lock, self.db:
            for start, fingerprint in sorted(fingerprints.items()):
                seen = self.db.execute("SELECT fingerprint FROM hours WHERE key = ? AND start = ?", (key, start)).fetchone()
                if seen and seen["fingerprint"] != fingerprint:
                    return start
                self.db.execute("INSERT OR IGNORE INTO hours VALUES (?, ?, ?)", (key, start, fingerprint))
        return None

    def withdrawals(self, key: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT document FROM withdrawals WHERE key = ?", (key,)).fetchall()
        return [json.loads(row["document"]) for row in rows]

    def to_test(self) -> list[tuple[str, dict]]:
        with self.lock:
            rows = self.db.execute("SELECT key, advert FROM sensors WHERE withdrawn = 0").fetchall()
        return [(row["key"], json.loads(row["advert"])) for row in rows]

    def reachable(self, key: str) -> dict | None:
        """The advert of a listed sensor, for the gateway."""
        with self.lock:
            row = self.db.execute("SELECT advert FROM sensors WHERE key = ? AND withdrawn = 0", (key,)).fetchone()
        return json.loads(row["advert"]) if row else None

    def by_sensor_key(self, sensor_key: str) -> tuple[str, dict] | None:
        """(the sensor's identity, its advert), for a payment link."""
        with self.lock:
            row = self.db.execute("SELECT key, advert FROM sensors WHERE sensor_key = ? AND withdrawn = 0", (sensor_key,)).fetchone()
        return (row["key"], json.loads(row["advert"])) if row else None

    def add_test(self, key: str, now: int, result: str, reason: str | None = None, last_hour: int | None = None,
                 recorded: dict | None = None, sample: list[dict] | None = None) -> None:
        """result: good, new (no signed hour yet), bad (answers, but wrongly) or offline"""
        with self.lock, self.db:
            self.db.execute("INSERT INTO tests VALUES (?, ?, ?, ?)", (key, now, result, reason))
            self.db.execute("DELETE FROM tests WHERE time < ?", (now - KEEP_TESTS,))
            if last_hour is not None:
                self.db.execute("UPDATE sensors SET last_hour = ?, recorded = ?, sample = ? WHERE key = ?",
                                (last_hour, json.dumps(recorded), json.dumps(sample), key))

    _LIST = """
        SELECT * FROM (SELECT s.*, t.tests, t.uptime, i.name AS owner_name, c.note AS check_note, c.time AS check_time,
                CASE WHEN c.key IS NOT NULL THEN 2 WHEN i.owner IS NOT NULL THEN 1 ELSE 0 END AS trust,
                (SELECT result FROM tests WHERE key = s.key ORDER BY time DESC, rowid DESC LIMIT 1) AS last_result
            FROM sensors s LEFT JOIN invited i ON i.owner = s.owner
            LEFT JOIN checked c ON c.key = s.key AND c.sensor_key = s.sensor_key LEFT JOIN (SELECT key, COUNT(*) AS tests, AVG(result IN ('good', 'new')) AS uptime
                FROM tests WHERE time > :since GROUP BY key) t ON t.key = s.key) """

    def find(self, now: int, kind: str | None = None, area: str | None = None, max_price: int | None = None,
             simulated: bool = False, online: bool = False, trust: int = 0, sort: str = "uptime", limit: int = 50,
             offset: int = 0) -> tuple[int, list[dict]]:
        """(how many match, one page of them). Simulated sensors are left out unless asked for."""
        if sort not in SORTS:
            raise Refused(f"sort is one of: {', '.join(SORTS)}")
        where, values = ["withdrawn = 0"], {"since": now - WINDOW, "limit": max(1, min(limit, 200)), "offset": max(0, offset)}
        if not simulated:
            where.append("simulated = 0")
        if trust:
            where.append("trust >= :trust")
            values["trust"] = trust
        if online:
            where.append("last_result IN ('good', 'new')")
        if kind:
            where.append("instr(kinds, :kind) > 0")
            values["kind"] = f",{kind},"
        if area:
            where.append("substr(area, 1, length(:area)) = :area")
            values["area"] = area.lower()[:9]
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
                    "sample": json.loads(row["sample"]) if row["sample"] else None,
                    "recent_tests": [dict(test) for test in tests]}

    @staticmethod
    def _show(row: sqlite3.Row) -> dict:
        advert = json.loads(row["advert"])
        return {"sensor_id": row["key"], "sensor_key": row["sensor_key"], "trust": TRUST[row["trust"]], "owner_name": row["owner_name"],
                "checked": {"note": row["check_note"], "time": row["check_time"]} if row["trust"] == 2 else None, "url": f"http://[{advert['address']}]:{advert['port']}", "area": row["area"],
                "services": advert["services"], "price_sats_per_reading": row["price"], "simulated": bool(row["simulated"]),
                "first_seen": row["first_seen"], "last_hour": row["last_hour"],
                "blockchain": json.loads(row["recorded"]) if row["recorded"] else None,
                "tested_here": {"last_result": row["last_result"], "tests_7_days": row["tests"] or 0,
                                "uptime_7_days": None if row["uptime"] is None else round(row["uptime"], 4)},
                "advert": advert}
