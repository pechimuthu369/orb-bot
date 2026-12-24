"""
ORB bot for Alpaca — 15-min Opening Range Breakout, one trade a day.

DEFAULT = PAPER (fake $100k account Alpaca gives you). Add --live only after weeks of paper.

Setup (once, ~10 min):
  1. Sign up at alpaca.markets. You get a Paper account straight away.
  2. Dashboard -> make sure "Paper" is selected -> API Keys -> Generate. Copy Key + Secret.
  3. On your computer:
        pip install alpaca-py pandas
        export ALPACA_KEY="..."  ALPACA_SECRET="..."              (Mac/Linux)
        setx ALPACA_KEY "..." & setx ALPACA_SECRET "..."            (Windows, then reopen terminal)
  4. Every trading day at ~14:25 UK time:
        python orb_bot_alpaca.py                    # paper, QQQ (Nasdaq-100)
        python orb_bot_alpaca.py --symbol SPY       # paper, S&P 500
        python orb_bot_alpaca.py --live --symbol QQQM --max-spend 400   # REAL money, small

What it does:
  9:30–9:45 NY -> records the high/low ("the box")
  from 9:45    -> waits for a 5-min candle to CLOSE above the box (buy)
                  or below it (sell, only with --allow-short)
  then         -> one order with stop (box middle) + target (2x risk) held at Alpaca
  15:55 NY     -> cancels anything left and closes the position
  Every day is logged to orb_log_alpaca.csv
"""
import argparse, csv, datetime as dt, math, os, sys, time
from zoneinfo import ZoneInfo
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (MarketOrderRequest, StopOrderRequest,
                                     TakeProfitRequest, StopLossRequest, GetOrdersRequest)
from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass, QueryOrderStatus
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed

NY = ZoneInfo("America/New_York")

ap = argparse.ArgumentParser()
ap.add_argument("--live", action="store_true")
ap.add_argument("--symbol", default="QQQ")
ap.add_argument("--risk", type=float, default=5.0, help="max $ lost if the stop hits")
ap.add_argument("--max-spend", type=float, default=1000.0, help="max $ put into one trade")
ap.add_argument("--rr", type=float, default=2.0)
ap.add_argument("--allow-short", action="store_true", help="also take sell signals (needs margin, whole shares)")
ap.add_argument("--max-runtime", type=float, default=0,
                help="minutes; stop this run cleanly after this long (for GitHub Actions' 6h limit)")
ap.add_argument("--continuation", action="store_true", help="this run continues an earlier one")
a = ap.parse_args()
START = time.time()

# Load keys from a .env file in the same folder (ALPACA_KEY=... / ALPACA_SECRET=...)
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass
KEY, SECRET = os.environ.get("ALPACA_KEY"), os.environ.get("ALPACA_SECRET")
if not KEY or not SECRET:
    sys.exit("Keys not found. Put them in a .env file next to this script and run: pip install python-dotenv")
if a.live and input("REAL MONEY. Type YES to continue: ") != "YES":
    sys.exit("Aborted.")

import requests
from alpaca.common.exceptions import APIError

NET_ERRORS = (requests.exceptions.ConnectionError, requests.exceptions.Timeout)

class Resilient:
    """Wraps an Alpaca client: if the internet/wifi drops, wait and retry instead of crashing."""
    def __init__(self, client): self._c = client
    def __getattr__(self, name):
        fn = getattr(self._c, name)
        if not callable(fn): return fn
        def call(*args, **kw):
            tries, wait = 0, 10
            while True:
                try:
                    return fn(*args, **kw)
                except NET_ERRORS:
                    tries += 1
                    say(f"📡 Can't reach Alpaca (internet/wifi dropped?). Retry #{tries} in {wait}s... "
                        "Any stop/target already at Alpaca is still protecting you.")
                except APIError as e:
                    if e.status_code in (429, 500, 502, 503, 504):
                        tries += 1
                        say(f"📡 Alpaca is busy (error {e.status_code}). Retry #{tries} in {wait}s...")
                    else:
                        raise
                time.sleep(wait)
                wait = min(wait * 2, 60)
        return call

trade = Resilient(TradingClient(KEY, SECRET, paper=not a.live))
data = Resilient(StockHistoricalDataClient(KEY, SECRET))

def submit(req, tag):
    """Send an order exactly once, even if the internet drops mid-send (unique id per day)."""
    req.client_order_id = f"orb-{S}-{dt.date.today():%Y%m%d}-{tag}"
    try:
        return trade.submit_order(req)
    except APIError as e:
        if e.status_code == 422 and "client_order_id" in str(e).lower():
            say("   (That order had already gone through - not sending it twice.)")
            return trade.get_order_by_client_id(req.client_order_id)
        raise
S = a.symbol


UK = ZoneInfo("Europe/London")
try: sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # emojis on Windows
except Exception: pass
def now(): return dt.datetime.now(NY)

_live = {"on": False}

def say(msg):
    """Print with UK + New York time so you always know what's happening."""
    if _live["on"]:                                   # wipe the countdown line first
        print("\r" + " " * 110 + "\r", end="", flush=True); _live["on"] = False
    t = dt.datetime.now(UK)
    print(f"[UK {t:%H:%M:%S} | NY {now():%H:%M:%S}] {msg}", flush=True)

def _fmt(td):
    secs = max(0, int(td.total_seconds()))
    h, r = divmod(secs, 3600); m, s_ = divmod(r, 60)
    return f"{h}h {m:02d}m {s_:02d}s" if h else f"{m:02d}m {s_:02d}s"

def ny_at(h, m):
    return now().replace(hour=h, minute=m, second=0, microsecond=0)

def nap(seconds, label, until, also=None):
    """Sleep, but show a live one-line countdown with moving dots instead of a blank screen."""
    if a.max_runtime and time.time() - START > a.max_runtime * 60:
        say("⏱️  This run hit its time limit (GitHub allows 6h per job). Handing over to the next run.")
        say("   Any open trade stays protected by the stop/target saved at Alpaca.")
        open("HANDOVER", "w").write("1")     # tells GitHub Actions to start part 2
        sys.exit(0)
    if not sys.stdout.isatty():           # e.g. GitHub Actions: no live countdown, just wait
        time.sleep(seconds); return
    end = time.time() + seconds
    i = 0
    while time.time() < end:
        dots = ("." * (i % 4)).ljust(3)
        extra = f" | {also[0]} in {_fmt(also[1] - now())}" if also else ""
        line = f"\r⏳ {label}{dots}  {_fmt(until - now())} left{extra}   "
        print(line[:110], end="", flush=True)
        _live["on"] = True
        i += 1
        time.sleep(1)

def wait_until(h, m, why):
    target = now().replace(hour=h, minute=m, second=0, microsecond=0)
    last = None
    while now() < target:
        left = target - now()
        mins = int(left.total_seconds() // 60)
        if mins != last and (mins % 15 == 0 or mins <= 5):   # every 15 min, then each of last 5 min
            hrs, mm = divmod(mins + 1, 60)
            say(f"⏳ Sleeping until {why} at {target.astimezone(UK):%H:%M} UK time "
                f"({target:%H:%M} in New York). {hrs}h {mm}m to go. Nothing to do yet.")
            last = mins
        nap(min(5, max(1, (target - now()).total_seconds())), f"Market opens at "
            f"{target.astimezone(UK):%H:%M} UK", target)

def bars_today():
    start = now().replace(hour=9, minute=30, second=0, microsecond=0)
    req = StockBarsRequest(symbol_or_symbols=S, timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                           start=start, feed=DataFeed.IEX)   # IEX = free data feed
    df = data.get_stock_bars(req).df
    if df.empty: return df
    df = df.xs(S, level=0) if "symbol" in df.index.names else df
    df.index = df.index.tz_convert(NY)                       # index = candle START time
    return df

def last_price():
    t = data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=S, feed=DataFeed.IEX))
    return float(t[S].price)

def position_qty():
    try:
        return float(trade.get_open_position(S).qty)
    except APIError as e:
        if e.status_code == 404:          # genuinely no position
            return 0.0
        raise

def open_orders():
    return trade.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[S]))

def flatten():
    """Cancel this symbol's stop/target, WAIT until Alpaca confirms, then sell what's left."""
    for o in open_orders():
        trade.cancel_order_by_id(o.id)
    for _ in range(20):                       # cancelling takes a moment at Alpaca
        if not open_orders(): break
        time.sleep(2)
    for attempt in range(1, 11):
        if position_qty() == 0:
            return True
        try:
            trade.close_position(S)
        except APIError as e:
            if e.status_code == 403 and "insufficient qty" in str(e).lower():
                say(f"   Shares still locked by the old stop/target - waiting... ({attempt}/10)")
                for o in open_orders():          # cancel anything that's still hanging on
                    trade.cancel_order_by_id(o.id)
                time.sleep(3)
                continue
            raise
        for _ in range(10):                   # wait for the sale to fill
            time.sleep(2)
            if position_qty() == 0:
                return True
    say(f"⚠️  I could NOT close the {S} position. Please close it yourself in the Alpaca dashboard!")
    return False

def log(**row):
    fields = ["date", "symbol", "mode", "result", "side", "qty", "entry", "stop", "target", "exit"]
    new = not os.path.exists("orb_log_alpaca.csv")
    with open("orb_log_alpaca.csv", "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new: w.writeheader()
        w.writerow({k: row.get(k, "") for k in fields})


# ---------- 0) Is the market open today? ----------
clock = trade.get_clock()
if not clock.is_open and clock.next_open.astimezone(NY).date() != now().date():
    why = ("has already closed for today" if now().weekday() < 5 and now().time() >= dt.time(16, 0)
           else "is closed today (weekend/holiday)")
    say(f"😴 The US market {why}. "
        f"It next opens {clock.next_open.astimezone(UK):%A %d %b at %H:%M} UK time. Bye!")
    sys.exit(0)
# Today's real closing time (handles early-close days like Christmas Eve)
CLOSE = clock.next_close.astimezone(NY)
AUTO_CLOSE = CLOSE - dt.timedelta(minutes=5)
LAST_ENTRY = CLOSE - dt.timedelta(minutes=30)
if CLOSE.time() < dt.time(16, 0):
    say(f"📅 Heads-up: the market closes EARLY today at {CLOSE:%H:%M} NY ({CLOSE.astimezone(UK):%H:%M} UK).")
money = "REAL money ⚠️" if a.live else "PRACTICE money (fake, no risk)"
say(f"👋 Hi! Bot started using {money}. Account balance: ${float(trade.get_account().cash):,.2f}")
say(f"📈 Today I'm watching {S} (it follows the {'Nasdaq-100' if S.startswith('QQQ') else 'US market'}).")
say("📝 Today's plan in plain English:")
say("   1. When the US market opens, I watch the price for the first 15 minutes.")
say("   2. I note the highest and lowest price in that time - that's 'the box'.")
say("   3. If the price clearly breaks OUT of the box, I trade once.")
say("   4. I set a safety exit (stop-loss) and a profit goal. Then I wait.")
say("   5. Whatever happens, I close everything before the market shuts.")

# ---------- 1) The box ----------
wait_until(9, 30, "US market opens")
STARTED_LATE = now() > ny_at(9, 50)
if STARTED_LATE and a.continuation:
    say("🔁 Continuing from the previous run - catching up on today...")
elif STARTED_LATE:
    say(f"⚠️  You started me late - the market opened at {ny_at(9, 30).astimezone(UK):%H:%M} UK. "
        "Catching up on what already happened today...")
    say(f"   Tip: start me before {ny_at(9, 30).astimezone(UK):%H:%M} UK so I don't miss the move.")
else:
    say("🔔 The US market just OPENED! For the next 15 minutes I only WATCH - no trading.")
    say("   (The first minutes are messy. Waiting avoids getting fooled by early jumps.)")
while now().time() < dt.time(9, 46):
    df = bars_today()
    if not df.empty:
        left = max(0, 15 - (now().hour * 60 + now().minute - 570))
        say(f"👀 Watching... price now ${last_price():.2f}. Highest so far ${df.high.max():.2f}, "
            f"lowest ${df.low.min():.2f}. {left} min until the box is set.")
    nap(60, "Building the box", ny_at(9, 45))
df = bars_today()
box = df[df.index.time < dt.time(9, 45)]
if len(box) < 3:
    sys.exit("No opening data (holiday or data issue).")
hi, lo = float(box.high.max()), float(box.low.min())
mid = (hi + lo) / 2
say(f"📦 Box is set! Top = ${hi:.2f}, bottom = ${lo:.2f}.")
say(f"   If price closes ABOVE ${hi:.2f} → I BUY (betting it keeps rising).")
if a.allow_short:
    say(f"   If price closes BELOW ${lo:.2f} → I SELL (betting it keeps falling).")
else:
    say(f"   If it drops below ${lo:.2f} I do nothing (this mode only buys).")
say("   I check every 5 minutes. Most days this takes a while - be patient.")

# ---------- Did an earlier run already trade today? ----------
RESUME = False
prior = None
try:
    prior = trade.get_order_by_client_id(f"orb-{S}-{dt.date.today():%Y%m%d}-entry")
except APIError as e:
    if e.status_code not in (404, 422):
        raise
if prior is not None:
    held = position_qty()
    if held == 0:
        say("✅ I already traded today and that trade is finished. Nothing more to do. Bye!")
        sys.exit(0)
    RESUME = True
    side = "buy" if str(prior.side).lower().endswith("buy") else "sell"
    entry_ref = float(prior.filled_avg_price or last_price())
    qty = abs(held)
    risk_ps = abs(entry_ref - mid)
    tgt = entry_ref + a.rr * risk_ps if side == "buy" else entry_ref - a.rr * risk_ps
    mode = "bracket" if "bracket" in str(prior.order_class).lower() else "fractional"
    say(f"🔁 Picking up today's open trade: {side.upper()} {qty} {S} at ${entry_ref:.2f}.")

if not RESUME:
    # ---------- 2) Wait for a 5-min close outside the box ----------
    side = entry_ref = None
    seen = set()
    while now() < LAST_ENTRY and side is None:
        df = bars_today()
        closed = df[(df.index.time >= dt.time(9, 45)) & (df.index + dt.timedelta(minutes=5) <= now())]
        for t, bar in closed.iterrows():
            if t in seen: continue
            seen.add(t)
            end = t + dt.timedelta(minutes=5)
            late = (now() - end) > dt.timedelta(minutes=10)
            if late and (bar.close > hi or (bar.close < lo and a.allow_short)):
                why = "I was started late" if STARTED_LATE else "the computer was probably asleep"
                say(f"😴 The breakout already happened at {end:%H:%M} NY "
                    f"({end.astimezone(UK):%H:%M} UK) - {why}.")
                say("   Price has moved on, so entering now would be a bad trade. Skipping today.")
                log(date=now().date(), symbol=S, mode="live" if a.live else "paper", result="missed (asleep)")
                sys.exit(0)
            if bar.close > hi:
                say(f"🚀 BREAKOUT UP! The {t:%H:%M}-{end:%H:%M} NY period ended at ${bar.close:.2f}, "
                    f"above the box top ${hi:.2f}. Time to BUY.")
                side, entry_ref = "buy", float(bar.close); break
            if bar.close < lo and a.allow_short:
                say(f"📉 BREAKOUT DOWN! The {t:%H:%M}-{end:%H:%M} NY period ended at ${bar.close:.2f}, "
                    f"below the box bottom ${lo:.2f}. Time to SELL.")
                side, entry_ref = "sell", float(bar.close); break
            if bar.close < lo:
                msg = f"ended at ${bar.close:.2f}, below the box - but I only buy, so I ignore it."
            else:
                msg = f"ended at ${bar.close:.2f}, still inside the box. No breakout yet."
            if (now() - end) > dt.timedelta(minutes=10):
                continue                       # old candle while catching up: don't spam the screen
            say(f"⏸️  {t:%H:%M}-{end:%H:%M} NY: price {msg} Checking again in 5 min.")
        if side is None:
            nxt = now().replace(second=0, microsecond=0)
            nxt += dt.timedelta(minutes=5 - nxt.minute % 5)
            nap(30, "Next 5-min check", nxt, (f"Last entry {LAST_ENTRY.astimezone(UK):%H:%M} UK", LAST_ENTRY))

    if side is None:
        log(date=now().date(), symbol=S, mode="live" if a.live else "paper", result="no signal")
        say("🤷 No clear breakout today, so I didn't trade. That's fine - no trade = no loss.")
        say("   Saved to orb_log_alpaca.csv. Run me again tomorrow!")
        sys.exit(0)

    # ---------- 3) Size it ----------
    risk_ps = abs(entry_ref - mid)
    cash = float(trade.get_account().buying_power)
    qty = min(a.risk / risk_ps, a.max_spend / entry_ref, cash / entry_ref * 0.95)
    tgt = entry_ref + a.rr * risk_ps if side == "buy" else entry_ref - a.rr * risk_ps
    osd = OrderSide.BUY if side == "buy" else OrderSide.SELL
    exit_side = OrderSide.SELL if side == "buy" else OrderSide.BUY

    if qty >= 1:
        # Whole shares: one bracket order, stop + target live at Alpaca
        qty = math.floor(qty)
        submit(MarketOrderRequest(
            symbol=S, qty=qty, side=osd, time_in_force=TimeInForce.DAY, order_class=OrderClass.BRACKET,
            take_profit=TakeProfitRequest(limit_price=round(tgt, 2)),
            stop_loss=StopLossRequest(stop_price=round(mid, 2))), "entry")
        mode = "bracket"
    elif side == "buy" and qty > 0:
        # Fractional (small accounts): buy, stop at Alpaca, script watches the target
        qty = round(qty, 4)
        submit(MarketOrderRequest(symbol=S, qty=qty, side=osd, time_in_force=TimeInForce.DAY), "entry")
        time.sleep(3)
        held = position_qty()
        submit(StopOrderRequest(symbol=S, qty=held, side=exit_side,
                                time_in_force=TimeInForce.DAY, stop_price=round(mid, 2)), "stop")
        mode = "fractional"
    else:
        log(date=now().date(), symbol=S, result="skipped: too small / can't short fractional")
        sys.exit("Trade too small for this account, skipped.")

verb = "Bought" if side == "buy" else "Sold (short)"
say(f"✅ {verb} {qty} share(s) of {S} at about ${entry_ref:.2f}.")
say(f"   🛑 Safety exit (stop-loss): ${mid:.2f} → if hit, I lose about ${risk_ps * qty:.2f}.")
say(f"   🎯 Profit goal (target):    ${tgt:.2f} → if hit, I make about ${a.rr * risk_ps * qty:.2f}.")
say("   Both exits are saved at Alpaca, so they work even if this window closes."
    if mode == "bracket" else "   Keep this window open - I'm watching for the profit goal.")

# ---------- 4) Manage until done ----------
result, exit_px = "eod", None
sign = 1 if side == "buy" else -1
next_update = time.time()
while True:
    nap(10, "Trade running - auto-close", AUTO_CLOSE, (f"Market closes {CLOSE.astimezone(UK):%H:%M} UK", CLOSE))
    if time.time() >= next_update:
        px = last_price()
        pnl = sign * (px - entry_ref) * qty
        mood = "🟢 up" if pnl > 0 else ("🔴 down" if pnl < 0 else "⚪ flat")
        to_tgt, to_stop = abs(tgt - px), abs(px - mid)
        say(f"💼 In the trade: price ${px:.2f}, I'm {mood} ${abs(pnl):.2f}. "
            f"${to_tgt:.2f} away from profit goal, ${to_stop:.2f} away from safety exit.")
        next_update = time.time() + 60
    if position_qty() == 0:
        px = last_price()
        result = "target" if abs(px - tgt) < abs(px - mid) else "stop"
        exit_px = px; break
    if mode == "fractional" and last_price() >= tgt:
        flatten(); result, exit_px = "target", last_price(); break
    if now() >= AUTO_CLOSE:
        exit_px = last_price(); flatten(); break

log(date=now().date(), symbol=S, mode="live" if a.live else "paper", result=result, side=side,
    qty=qty, entry=round(entry_ref, 2), stop=round(mid, 2), target=round(tgt, 2),
    exit=round(exit_px, 2) if exit_px else "")
pnl = sign * (exit_px - entry_ref) * qty
label = {"target": "🎉 Profit goal reached!",
         "stop": "🛑 Safety exit hit - small, planned loss. That's normal; losses are part of it.",
         "eod": "🔚 Market closing soon, so I closed the trade."}[result]
say(label)
say(f"   Result today: {'made' if pnl >= 0 else 'lost'} about ${abs(pnl):.2f} "
    "(check Alpaca for the exact figure).")
say("   Saved to orb_log_alpaca.csv. Run me again tomorrow! 👋")