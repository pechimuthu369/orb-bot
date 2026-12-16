"""Quick check that your Alpaca paper keys work. Places NO orders."""
import os, datetime as dt
from alpaca.trading.client import TradingClient
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestTradeRequest
from alpaca.data.enums import DataFeed

# Load keys from a .env file in the same folder (ALPACA_KEY=... / ALPACA_SECRET=...)
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass
key, secret = os.environ.get("ALPACA_KEY"), os.environ.get("ALPACA_SECRET")
if not key or not secret:
    raise SystemExit("Keys not found. Create a .env file next to this script (see instructions) and run: pip install python-dotenv")

acct = TradingClient(key, secret, paper=True).get_account()
print("Connected to PAPER account:", acct.account_number)
print("Cash: $", acct.cash, "| Status:", acct.status)

clock = TradingClient(key, secret, paper=True).get_clock()
print("Market open now:", clock.is_open, "| Next open:", clock.next_open)

px = StockHistoricalDataClient(key, secret).get_stock_latest_trade(
    StockLatestTradeRequest(symbol_or_symbols="QQQ", feed=DataFeed.IEX))["QQQ"]
print("QQQ last price: $", px.price, "at", px.timestamp)
print("\nAll good - you can run orb_bot_alpaca.py before 14:30 UK time.")
