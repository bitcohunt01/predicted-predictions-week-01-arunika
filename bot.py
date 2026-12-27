"""Arunika Predictions Quality - live bot for predicted-predictions-week-01.

Runs on the entrant's machine against https://api.predicted.gg (paper).
Seven-day prediction-market race scored by MPPM(gamma=10) over UTC daily
splits, so consistency beats one big swing: small diversified positions
in liquid favourite contracts, drift-following entries, a daily stop and
profit lock, and a full flatten two hours before the deadline so no
binary resolution jump lands inside the window.

Venue rules baked in: one order may open/add at most 25% of equity, so
every notional here is hard-capped at 8% of live equity in place().
Every race order is tagged mf1.<commit8>.<n> with the counter persisted
before the order is sent, so restarts never reuse a tag. Prices come
from Polymarket's public gamma/clob APIs (predicted.gg serves none).
Only asset_class="prediction" orders are ever placed.
"""

import hashlib
import json
import math
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = "https://api.predicted.gg"
GAMMA = "https://gamma-api.polymarket.com/markets"
CLOB = "https://clob.polymarket.com/books"
UA = "Mozilla/5.0 arunika-predictions-bot/1.0"
SIZE_CAP = 0.08          # of live equity per order; venue hard cap 25%
POSITION_FRAC = 0.06     # target size per contract
MAX_POSITIONS = 4
MIN_NOTIONAL = 500.0     # fill-insurance round trip
DAY_STOP = -0.0040       # flatten + minimum size for the rest of the day
DAY_LOCK = 0.0035        # flatten + minimum size for the rest of the day
POLL_SEC = 120
PICK_MIN_PRICE = 0.55    # favourites drift; longshots are variance
PICK_MAX_PRICE = 0.90
PICK_MAX_SPREAD = 0.03
PICKS = 8
RACE_END = "2027-01-02T23:47:00+00:00"
FLAT_AT = "2027-01-02T21:47:00+00:00"   # two hours before the deadline


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("%s %s" % (stamp, message), flush=True)


def fetch_json(url, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={"Accept": "application/json",
                 "Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


class Venue:
    """predicted.gg client; browser-like UA (edge rejects urllib default)."""

    def __init__(self, api_key):
        self.api_key = api_key

    def call(self, method, path, payload=None, tries=4):
        body = None if payload is None else json.dumps(payload).encode()
        last = None
        for attempt in range(tries):
            req = urllib.request.Request(
                API + path, data=body, method=method,
                headers={"Authorization": "Bearer " + self.api_key,
                         "Content-Type": "application/json",
                         "Accept": "application/json", "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return resp.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                last = "HTTP %s %s: %s" % (exc.code, path, detail)
                if exc.code in (400, 403, 404, 409, 422):
                    raise RuntimeError(last)
            except Exception as exc:
                last = "%s %s: %s" % (type(exc).__name__, path, exc)
                # Large chunked GETs (the instruments list) truncate
                # under urllib on this edge; curl reads them whole.
                if method == "GET" and "IncompleteRead" in last:
                    try:
                        return 200, self.curl_get(path)
                    except Exception as curl_exc:
                        last = "curl %s: %s" % (path, curl_exc)
            time.sleep(3 * (attempt + 1))
        raise RuntimeError(last or ("call failed: " + path))

    def curl_get(self, path):
        result = subprocess.run(
            ["curl", "-s", "--http1.1", "--max-time", "60",
             "-H", "Authorization: Bearer " + self.api_key,
             "-H", "User-Agent: " + UA, API + path],
            capture_output=True, text=True, timeout=70)
        if result.returncode != 0 or not result.stdout:
            raise RuntimeError("curl exit %s" % result.returncode)
        return json.loads(result.stdout)

    def account(self):
        return self.call("GET", "/v1/account")[1]

    def positions(self):
        data = self.call("GET", "/v1/positions")[1]
        return [p for p in data.get("items", []) if float(p.get("qty", 0)) != 0]

    def fills(self):
        data = self.call("GET", "/v1/fills?limit=500")[1]
        return [f for f in data.get("items", [])
                if f.get("asset_class") == "prediction"]

    def order_by_tag(self, tag):
        data = self.call("GET", "/v1/orders?client_order_id=" + tag)[1]
        items = data.get("items", [])
        return items[0] if items else None

    def instruments(self):
        out, cursor = [], ""
        while True:
            path = ("/v1/instruments?asset_class=prediction"
                    "&resolution_status=open&limit=500")
            if cursor:
                path += "&cursor=" + urllib.request.quote(cursor, safe="")
            page = self.call("GET", path)[1]
            out += [i["symbol"] for i in page.get("items", [])
                    if i.get("tradable") and not i.get("close_only")
                    and i["symbol"].endswith("_YES.POLYMARKET")]
            cursor = page.get("next_cursor") if page.get("has_more") else ""
            if not cursor:
                return out


class State:
    def __init__(self, path):
        self.path = path
        self.data = {"counter": 0, "day": None, "day_start_equity": None,
                     "mode": "main", "picks": [], "pick_day": None,
                     "entries": {}, "history": {}}
        if os.path.exists(path):
            with open(path) as fh:
                self.data.update(json.load(fh))

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh, indent=1)
        os.replace(tmp, self.path)

    def next_tag(self, commit8):
        self.data["counter"] += 1
        self.save()  # persist before sending: never reuse a tag
        return "mf1.%s.%d" % (commit8, self.data["counter"])


def contract_symbol(slug, side, token):
    suffix = "_%s.POLYMARKET" % side
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(
            ("%s:%s" % (name, token)).encode()).hexdigest()[:8].upper()
        name = "%s_%s" % (name[:room - 9].rstrip("_"), digest)
    return name + suffix


def find_contracts(symbols):
    """Map predicted.gg symbols to Polymarket tokens, most traded first."""
    wanted, found = set(symbols), {}
    for offset in range(0, 500, 100):
        markets = fetch_json(
            "%s?active=true&closed=false&order=volume24hr"
            "&ascending=false&limit=100&offset=%d" % (GAMMA, offset))
        for market in markets:
            tokens = market.get("clobTokenIds") or []
            if isinstance(tokens, str):
                tokens = json.loads(tokens)
            if not market.get("slug") or len(tokens) != 2:
                continue
            for side, token in zip(("YES", "NO"), tokens):
                symbol = contract_symbol(market["slug"], side, token)
                if symbol in wanted:
                    ends = 0.0
                    if market.get("endDate"):
                        ends = datetime.fromisoformat(
                            market["endDate"].replace("Z", "+00:00")
                        ).timestamp()
                    # Gamma carries the book top; the clob books endpoint
                    # times out on multi-token calls from this machine.
                    bid = market.get("bestBid")
                    ask = market.get("bestAsk")
                    if side == "NO" and bid is not None and ask is not None:
                        bid, ask = 1.0 - float(ask), 1.0 - float(bid)
                    found[symbol] = {
                        "token": token, "ends_at": ends,
                        "bid": float(bid) if bid is not None else None,
                        "ask": float(ask) if ask is not None else None,
                        "volume": float(market.get("volume24hr") or 0.0)}
        if len(markets) < 100 or len(found) == len(wanted):
            break
    return found


def fetch_books(tokens):
    """Best bid/ask per token, batched: one 50-token books call times out."""
    books = {}
    for start in range(0, len(tokens), 10):
        batch = tokens[start:start + 10]
        try:
            docs = fetch_json(CLOB, [{"token_id": t} for t in batch])
        except Exception as exc:
            log("books batch failed: %s" % exc)
            continue
        for doc in docs:
            bids = [float(x["price"]) for x in doc.get("bids") or []]
            asks = [float(x["price"]) for x in doc.get("asks") or []]
            if bids and asks:
                books[doc["asset_id"]] = (max(bids), min(asks))
    return books


def drift_signal(prices):
    """Fast/slow mean drift; None until the history is thick enough."""
    if len(prices) < 12:
        return None
    fast = sum(prices[-4:]) / 4.0
    slow = sum(prices[-12:]) / 12.0
    if slow <= 0:
        return 0.0
    return (fast - slow) / slow


class Bot:
    def __init__(self):
        with open(os.environ["PREDICTED_SECRET_FILE"]) as fh:
            secret = json.load(fh)
        self.handle = secret["handle"]
        self.venue = Venue(secret["api_key"])
        self.commit8 = os.environ["RACE_COMMIT8"]
        self.live = os.environ.get("BOT_LIVE") == "1"
        self.state = State(os.environ["BOT_STATE_FILE"])
        self.tokens = {}
        log("start handle=%s commit8=%s live=%s counter=%d day=%s mode=%s"
            % (self.handle, self.commit8, self.live,
               self.state.data["counter"], self.state.data["day"],
               self.state.data["mode"]))

    def equity(self):
        return float(self.venue.account()["equity"])

    def place(self, side, symbol, notional=None, qty=None):
        if notional is not None:
            cap = SIZE_CAP * self.equity()
            if notional > cap:
                log("size cap: %.2f -> %.2f" % (notional, cap))
                notional = cap
        tag = self.state.next_tag(self.commit8)
        payload = {"client_order_id": tag, "symbol": symbol,
                   "asset_class": "prediction", "side": side,
                   "type": "market", "time_in_force": "gtc"}
        if notional is not None:
            payload["notional"] = "%.2f" % notional
        else:
            payload["qty"] = ("%.9f" % qty).rstrip("0").rstrip(".")
        if not self.live:
            log("DRY-RUN %s" % json.dumps(payload))
            return {"status": "dry-run", "client_order_id": tag}
        status, data = self.venue.call("POST", "/v1/orders", payload)
        order = data.get("order", {})
        log("order %s %s %s tag=%s http=%s status=%s"
            % (side, symbol, payload.get("notional") or payload.get("qty"),
               tag, status, order.get("status")))
        return self.wait_fill(tag)

    def wait_fill(self, tag, timeout=120):
        deadline = time.time() + timeout
        while time.time() < deadline:
            order = self.venue.order_by_tag(tag)
            if order and order.get("status") in (
                    "filled", "cancelled", "rejected", "expired"):
                log("order %s %s filled_qty=%s avg=%s"
                    % (tag, order.get("status"), order.get("filled_qty"),
                       order.get("avg_fill_price")))
                return order
            time.sleep(5)
        log("order %s still open after %ss" % (tag, timeout))
        return self.venue.order_by_tag(tag) or {}

    def flatten(self, reason):
        for pos in self.venue.positions():
            qty = float(pos["qty"])
            if pos.get("asset_class") not in (None, "prediction"):
                continue
            log("flatten %s qty=%s (%s)" % (pos["symbol"], qty, reason))
            self.place("sell" if qty > 0 else "buy", pos["symbol"],
                       qty=abs(qty))
            self.state.data["entries"].pop(pos["symbol"], None)
        self.state.save()

    def day_return(self):
        start = self.state.data["day_start_equity"]
        if not start:
            return 0.0
        return self.equity() / float(start) - 1.0

    def risk_check(self):
        if self.state.data["mode"] != "main":
            return
        ret = self.day_return()
        if ret <= DAY_STOP or ret >= DAY_LOCK:
            kind = "stopped" if ret <= DAY_STOP else "locked"
            log("day %s ret=%+.4f; flatten, minimum size rest of day"
                % (kind, ret))
            self.flatten("day " + kind)
            self.state.data["mode"] = kind
            self.state.save()

    def pick_contracts(self):
        """Liquid favourite YES contracts ending after the race window."""
        listed = self.venue.instruments()
        if not listed:
            return []
        race_end = datetime.fromisoformat(RACE_END).timestamp()
        contracts = {s: c for s, c in find_contracts(listed).items()
                     if c["ends_at"] > race_end + 86400}
        ordered = sorted(contracts.items(),
                         key=lambda kv: -kv[1]["volume"])
        picks = []
        for symbol, contract in ordered:
            bid, ask = contract.get("bid"), contract.get("ask")
            if bid is None or ask is None:
                continue
            mid = (bid + ask) / 2.0
            if PICK_MIN_PRICE <= mid <= PICK_MAX_PRICE \
                    and ask - bid <= PICK_MAX_SPREAD:
                picks.append(symbol)
                self.tokens[symbol] = contract["token"]
            if len(picks) >= PICKS:
                break
        log("picked %d contracts: %s" % (len(picks), ", ".join(picks)))
        return picks

    def prices(self, symbols):
        """Mid prices from gamma's book top, refreshed every cycle."""
        out = {}
        for symbol, contract in find_contracts(symbols).items():
            self.tokens[symbol] = contract["token"]
            bid, ask = contract.get("bid"), contract.get("ask")
            if bid is not None and ask is not None and ask > bid > 0:
                out[symbol] = (bid + ask) / 2.0
        return out

    def ensure_fills(self, picks, price_map):
        """Minimum-size round trips until tagged fills clear the gate.

        Gate is >=10 window fills; target 14 across the week so one
        rejected order cannot sink the entry.
        """
        fills = self.venue.fills()
        tagged = [f for f in fills
                  if str(f.get("client_order_id", "")).startswith(
                      "mf1." + self.commit8 + ".")]
        log("fills prediction=%d tagged=%d" % (len(fills), len(tagged)))
        if len(tagged) >= 14 or self.venue.positions():
            return
        liquid = [s for s in picks if s in price_map]
        if not liquid:
            return
        self.place("buy", liquid[0], notional=MIN_NOTIONAL)
        self.flatten("fill insurance round trip")

    def cycle(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state.data["day"] != today:
            self.state.data.update(day=today,
                                   day_start_equity=self.equity(),
                                   mode="main")
            self.state.save()
            log("new day %s start_equity=%.2f"
                % (today, self.state.data["day_start_equity"]))
        if self.state.data["pick_day"] != today \
                or not self.state.data["picks"]:
            picks = self.pick_contracts()
            if picks:
                self.state.data.update(picks=picks, pick_day=today)
                self.state.save()
        picks = self.state.data["picks"]
        held = {p["symbol"]: float(p["qty"])
                for p in self.venue.positions()}
        symbols = list(dict.fromkeys([*held, *picks]))
        price_map = self.prices(symbols)
        self.risk_check()
        if self.state.data["mode"] != "main":
            self.ensure_fills(picks, price_map)
            return
        history = self.state.data["history"]
        for symbol in symbols:
            price = price_map.get(symbol)
            if not price or not math.isfinite(price):
                continue
            buf = history.setdefault(symbol, [])
            buf.append(price)
            del buf[:-24]
        self.state.save()
        # Exits first: drift gone, stop, or take-profit.
        for symbol, qty in list(held.items()):
            price = price_map.get(symbol)
            entry = self.state.data["entries"].get(symbol)
            signal = drift_signal(history.get(symbol, []))
            reason = None
            if entry and price:
                if price <= entry * 0.96:
                    reason = "stop -4%"
                elif price >= entry * 1.06:
                    reason = "take-profit +6%"
            if reason is None and signal is not None and signal < 0:
                reason = "drift faded"
            if reason:
                log("exit %s qty=%s price=%s (%s)"
                    % (symbol, qty, price, reason))
                self.place("sell", symbol, qty=abs(qty))
                self.state.data["entries"].pop(symbol, None)
                self.state.save()
                held.pop(symbol, None)
        # Entries: strongest upward drift, diversified, small.
        if len(held) < MAX_POSITIONS:
            scored = []
            for symbol in picks:
                if symbol in held or symbol not in price_map:
                    continue
                signal = drift_signal(history.get(symbol, []))
                if signal is not None and signal > 0.006:
                    scored.append((signal, symbol))
            scored.sort(reverse=True)
            for signal, symbol in scored[:MAX_POSITIONS - len(held)]:
                log("enter %s drift=%+.4f price=%.4f"
                    % (symbol, signal, price_map[symbol]))
                order = self.place("buy", symbol,
                                   notional=POSITION_FRAC * self.equity())
                if order.get("status") == "filled":
                    avg = order.get("avg_fill_price")
                    self.state.data["entries"][symbol] = float(
                        avg) if avg else price_map[symbol]
                    self.state.save()
        if not self.venue.positions():
            self.ensure_fills(picks, price_map)

    def run(self):
        flat_at = datetime.fromisoformat(FLAT_AT)
        race_end = datetime.fromisoformat(RACE_END)
        while datetime.now(timezone.utc) < race_end:
            if datetime.now(timezone.utc) >= flat_at:
                if self.venue.positions():
                    self.flatten("pre-deadline flat")
                log("flat window; sleeping 30m")
                time.sleep(1800)
                continue
            try:
                self.cycle()
            except Exception as exc:
                log("cycle error: %s %s" % (type(exc).__name__, exc))
            time.sleep(POLL_SEC)
        if self.venue.positions():
            self.flatten("race end")
        log("race window over; bot exiting")
        return 0


if __name__ == "__main__":
    raise SystemExit(Bot().run())
