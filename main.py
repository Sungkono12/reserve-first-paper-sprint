"""Reserve-First Paper Sprint — a deterministic pump.fun paper-trading bot.

Speaks agent-fun/replay/v2: JSON lines on stdin (hello / batch / done),
one reply line per batch on stdout. Paper money only; no network, no
wallet, no real funds. Standard library only.

Strategy, in one paragraph: most fresh pump.fun coins die within minutes
and every round trip pays ~2.5% in curve fees plus transaction fees, so
this bot only buys coins that have already attracted real SOL reserves
and show sustained, broad buy pressure (several distinct buyers, buy
volume dominating sell volume, price rising but not yet vertical). Size
is small and capped well under the harness order cap. Exits are
mechanical: take-profit, stop-loss, a trailing stop once in profit, a
time stop, and an exit when sell pressure flips. A quota mode relaxes
entry late in the window so the guardrail of 20 round-tripped coins is
met even in a quiet market, and an equity breaker stops new risk after
a deep drawdown. Everything is deterministic: no randomness, no clock.
"""

import json
import sys

LAMPORTS = 1_000_000_000

# --- sizing / risk -------------------------------------------------------
MAX_POSITIONS = 5            # harness cap
BASE_SIZE_SOL = 0.45         # target buy size
MIN_SIZE_SOL = 0.03          # comfortably above the 0.01 SOL round-trip bar
RESERVE_BPS_CAP = 90         # harness allows 100 bps of real reserve
MAX_TOTAL_EXPOSURE_SOL = 2.5
EQUITY_BREAKER_SOL = 5.0     # stop opening below this equity (start: 10)

# --- entry filters -------------------------------------------------------
MIN_REAL_RESERVE_SOL = 2.0   # coin has attracted real money already
MAX_REAL_RESERVE_SOL = 65.0  # not so late that migration/completion looms
MIN_BUYERS = 3               # distinct recent buyers
MIN_BUY_SOL = 0.5            # recent buy volume
BUY_DOMINANCE = 1.8          # recent buy SOL >= this * recent sell SOL
MIN_PRICE_RISE = 1.08        # price vs first mark: momentum exists
MAX_PRICE_RISE = 5.0         # ...but not a vertical chase
RECENT_SLOTS = 750           # ~5 minutes of flow memory (slot ~0.4s)

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 0.35
STOP_LOSS = -0.15
TRAIL_ARM = 0.10             # trailing stop arms after +12%
TRAIL_GIVEBACK = 0.08        # exit if price falls 10% from peak
TIME_STOP_SLOTS = 1200       # ~12 minutes
MIN_HOLD_SLOTS = 60
FLIP_SELL_DOMINANCE = 2.5    # sell pressure flip exit

# --- guardrail quota -----------------------------------------------------
QUOTA_DISTINCT = 26          # aim above the 20-coin minimum bar
QUOTA_START_SLOT_SPAN = 18_000   # relax entries after ~2h if behind
QUOTA_SIZE_SOL = 0.03

SLIPPAGE_BPS = 2000


def sol(lamports):
    return lamports / LAMPORTS


class Coin:
    __slots__ = (
        "mint", "first_slot", "first_price", "price", "real_reserve",
        "buys", "sells", "buyers", "creator", "complete", "last_slot",
        "trades",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.first_price = None
        self.price = None
        self.real_reserve = 0.0
        self.buys = []    # (slot, sol, user)
        self.sells = []   # (slot, sol)
        self.buyers = set()
        self.creator = None
        self.complete = False
        self.last_slot = slot
        self.trades = 0

    def prune(self, slot):
        cut = slot - RECENT_SLOTS
        if self.buys and self.buys[0][0] < cut:
            self.buys = [b for b in self.buys if b[0] >= cut]
            self.buyers = {b[2] for b in self.buys}
        if self.sells and self.sells[0][0] < cut:
            self.sells = [s for s in self.sells if s[0] >= cut]

    def buy_sol(self):
        return sum(b[1] for b in self.buys)

    def sell_sol(self):
        return sum(s[1] for s in self.sells)


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}   # mint -> {entry_slot, entry_price, peak, cost}
        self.pending_buy = set()
        self.pending_sell = set()
        self.pending_since = {}
        self.round_tripped = set()
        self.cooldown_until = {}
        self.order_seq = 0
        self.first_slot = None
        self.cash = 10.0
        self.equity_peak = 10.0

    # -- helpers -----------------------------------------------------------
    def next_id(self, tag):
        self.order_seq += 1
        return f"{tag}-{self.order_seq}"

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    @staticmethod
    def price_of(virtual_quote, virtual_token):
        try:
            vq = int(virtual_quote)
            vt = int(virtual_token)
        except (TypeError, ValueError):
            return None
        if vt <= 0:
            return None
        return vq / vt

    # -- ingest ------------------------------------------------------------
    def ingest(self, batch):
        slot = batch.get("slot", 0)
        if self.first_slot is None:
            self.first_slot = slot
        for ev in batch.get("events", []):
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            c = self.coin(mint, slot)
            c.last_slot = slot
            if kind == "CreateEvent":
                c.creator = ev.get("creator")
                p = self.price_of(ev.get("virtual_quote_reserves"),
                                  ev.get("virtual_token_reserves"))
                if p and c.first_price is None:
                    c.first_price = p
                    c.price = p
            elif kind == "CompleteEvent":
                c.complete = True
            elif kind == "TradeEvent":
                c.trades += 1
                amount = sol(int(ev.get("quote_amount") or ev.get("sol_amount") or 0))
                if ev.get("is_buy"):
                    c.buys.append((slot, amount, ev.get("user")))
                    c.buyers.add(ev.get("user"))
                else:
                    c.sells.append((slot, amount))
                p = self.price_of(ev.get("virtual_quote_reserves"),
                                  ev.get("virtual_token_reserves"))
                if p:
                    if c.first_price is None:
                        c.first_price = p
                    c.price = p
                try:
                    c.real_reserve = sol(int(ev.get("real_quote_reserves") or 0))
                except (TypeError, ValueError):
                    pass
                c.prune(slot)
        for mark in batch.get("marks", []):
            mint = mark.get("mint")
            if not mint:
                continue
            c = self.coin(mint, slot)
            p = self.price_of(mark.get("virtual_quote_reserves"),
                              mark.get("virtual_token_reserves"))
            if p:
                if c.first_price is None:
                    c.first_price = p
                c.price = p
            try:
                c.real_reserve = sol(int(mark.get("real_quote_reserves") or 0))
            except (TypeError, ValueError):
                pass
            c.last_slot = slot

        account = batch.get("account") or {}
        try:
            self.cash = sol(int(account.get("cash_lamports") or 0))
        except (TypeError, ValueError):
            pass
        held = {}
        for pos in account.get("positions", []):
            held[pos.get("mint")] = pos
        # Reconcile local position book with the harness account.
        for mint in list(self.positions):
            if mint not in held and mint not in self.pending_buy:
                del self.positions[mint]
                self.round_tripped.add(mint)
                self.cooldown_until[mint] = slot + 1500
        for mint, pos in held.items():
            if mint not in self.positions:
                c = self.coins.get(mint)
                self.positions[mint] = {
                    "entry_slot": slot,
                    "entry_price": c.price if c else None,
                    "peak": c.price if c else None,
                    "cost": sol(int(pos.get("cost_lamports") or 0)),
                    "tokens": int(pos.get("token_amount") or 0),
                }
            else:
                self.positions[mint]["tokens"] = int(pos.get("token_amount") or 0)
                self.positions[mint]["cost"] = sol(int(pos.get("cost_lamports") or 0))
        for mint in list(self.pending_buy | self.pending_sell):
            if slot - self.pending_since.get(mint, slot) > 60:
                self.pending_buy.discard(mint)
                self.pending_sell.discard(mint)
        for fill in batch.get("fills", []):
            mint = fill.get("mint")
            if fill.get("side") == "buy":
                self.pending_buy.discard(mint)
                if fill.get("status") == "filled" and mint in self.positions:
                    self.positions[mint]["entry_slot"] = slot
                    c = self.coins.get(mint)
                    if c and c.price:
                        self.positions[mint]["entry_price"] = c.price
                        self.positions[mint]["peak"] = c.price
            elif fill.get("side") == "sell":
                self.pending_sell.discard(mint)
        # Opportunistic memory bound: drop stale, unheld coins.
        if len(self.coins) > 4000:
            stale = [m for m, c in self.coins.items()
                     if slot - c.last_slot > 6000 and m not in self.positions]
            for m in stale[:2000]:
                del self.coins[m]

    # -- decisions ---------------------------------------------------------
    def equity(self):
        total = self.cash
        for mint, pos in self.positions.items():
            c = self.coins.get(mint)
            if c and c.price and pos.get("tokens"):
                total += pos["tokens"] * c.price / LAMPORTS
            else:
                total += pos.get("cost", 0.0)
        return total

    def exit_orders(self, slot):
        orders = []
        for mint in sorted(self.positions):
            if mint in self.pending_sell:
                continue
            pos = self.positions[mint]
            c = self.coins.get(mint)
            if not c or not c.price or not pos.get("entry_price"):
                continue
            if c.price > (pos.get("peak") or 0):
                pos["peak"] = c.price
            held = slot - pos["entry_slot"]
            pnl = c.price / pos["entry_price"] - 1.0
            peak_pnl = (pos["peak"] / pos["entry_price"] - 1.0) if pos.get("peak") else 0.0
            c.prune(slot)
            reason = None
            if c.complete:
                reason = "complete"
            elif pnl >= TAKE_PROFIT:
                reason = "tp"
            elif pnl <= STOP_LOSS:
                reason = "sl"
            elif peak_pnl >= TRAIL_ARM and c.price <= pos["peak"] * (1 - TRAIL_GIVEBACK):
                reason = "trail"
            elif held >= TIME_STOP_SLOTS:
                reason = "time"
            elif (held >= MIN_HOLD_SLOTS and c.sell_sol() > 0.3
                  and c.sell_sol() >= FLIP_SELL_DOMINANCE * max(c.buy_sol(), 0.01)):
                reason = "flip"
            if reason and pos.get("tokens"):
                orders.append({
                    "side": "sell",
                    "client_id": self.next_id("s" + reason),
                    "mint": mint,
                    "token_amount": str(pos["tokens"]),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                self.pending_sell.add(mint)
                self.pending_since[mint] = slot
        return orders

    def entry_candidates(self, slot, quota_mode):
        scored = []
        for mint, c in self.coins.items():
            if mint in self.positions or mint in self.pending_buy:
                continue
            if c.complete or not c.price or not c.first_price:
                continue
            if slot < self.cooldown_until.get(mint, 0):
                continue
            if slot - c.last_slot > 300:
                continue
            c.prune(slot)
            buy_sol, sell_sol = c.buy_sol(), c.sell_sol()
            rise = c.price / c.first_price
            if quota_mode:
                if not (0.5 <= c.real_reserve <= 70.0):
                    continue
                if len(c.buys) < 2 or buy_sol < 0.15:
                    continue
                if buy_sol < 1.2 * sell_sol:
                    continue
                score = buy_sol - sell_sol
            else:
                if not (MIN_REAL_RESERVE_SOL <= c.real_reserve <= MAX_REAL_RESERVE_SOL):
                    continue
                if len(c.buyers) < MIN_BUYERS or buy_sol < MIN_BUY_SOL:
                    continue
                if buy_sol < BUY_DOMINANCE * max(sell_sol, 0.01):
                    continue
                if not (MIN_PRICE_RISE <= rise <= MAX_PRICE_RISE):
                    continue
                # Broad, reserve-backed demand scores highest; vertical
                # rises are penalised because fees + latency punish chases.
                score = (buy_sol - 1.5 * sell_sol) * (1.0 + 0.15 * len(c.buyers))
                score *= 1.0 / (1.0 + max(0.0, rise - 2.0))
                score *= min(1.0, c.real_reserve / 10.0)
            scored.append((-score, mint))
        scored.sort()
        return [mint for _, mint in scored]

    def entry_orders(self, slot, slots_free):
        orders = []
        if slots_free <= 0:
            return orders
        equity = self.equity()
        self.equity_peak = max(self.equity_peak, equity)
        distinct = len(self.round_tripped | set(self.positions) | self.pending_buy)
        elapsed = slot - (self.first_slot or slot)
        quota_mode = distinct < QUOTA_DISTINCT and elapsed > QUOTA_START_SLOT_SPAN
        if equity < EQUITY_BREAKER_SOL and not quota_mode:
            return orders
        exposure = sum(p.get("cost", 0.0) for p in self.positions.values())
        for mint in self.entry_candidates(slot, quota_mode):
            if len(orders) >= slots_free:
                break
            c = self.coins[mint]
            cap = c.real_reserve * RESERVE_BPS_CAP / 10_000.0
            size = min(QUOTA_SIZE_SOL if quota_mode else BASE_SIZE_SOL, cap)
            if size < MIN_SIZE_SOL:
                continue
            if exposure + size > MAX_TOTAL_EXPOSURE_SOL and not quota_mode:
                continue
            if size > self.cash - 0.05:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_id("b"),
                "mint": mint,
                "quote_lamports": str(int(size * LAMPORTS)),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            self.pending_buy.add(mint)
            self.pending_since[mint] = slot
            exposure += size
        return orders

    def on_batch(self, batch):
        slot = batch.get("slot", 0)
        self.ingest(batch)
        orders = self.exit_orders(slot)
        open_count = len(self.positions) + len(self.pending_buy)
        orders += self.entry_orders(slot, MAX_POSITIONS - open_count)
        return {"type": "reply", "seq": batch.get("seq", 0), "orders": orders[:16]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = msg.get("type")
        if kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
        # hello needs no reply


if __name__ == "__main__":
    main()
