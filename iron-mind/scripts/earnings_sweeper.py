from __future__ import annotations
import os
import json
import urllib.request
import urllib.parse
from datetime import datetime, timedelta

def load_env():
    env = {}
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_path = os.path.join(base_dir, '.env')
    if os.path.exists(env_path):
        with open(env_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    if '=' in line:
                        k, v = line.split('=', 1)
                        env[k.strip()] = v.strip()
    return env

def main():
    env = load_env()
    fmp_key = env.get("FMP_API_KEY")
    if not fmp_key:
        fmp_key = os.environ.get("FMP_API_KEY")
    if not fmp_key:
        print("ERROR: FMP_API_KEY not found in .env or environment")
        return

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    portfolio_path = os.path.join(base_dir, 'data', 'portfolio.json')
    if not os.path.exists(portfolio_path):
        print("NO_ACTION")
        return

    try:
        with open(portfolio_path, 'r', encoding='utf-8') as f:
            portfolio = json.load(f)
    except Exception as e:
        print(f"ERROR: Failed to load portfolio: {e}")
        return

    positions = portfolio.get("positions", [])
    held_tickers = set()
    for pos in positions:
        ticker = pos.get("ticker")
        if ticker and ticker not in ("BTC", "IBIT"):
            held_tickers.add(ticker.upper())

    if not held_tickers:
        print("NO_ACTION")
        return

    # Fetch FMP calendar for next 5 days
    today = datetime.now()
    end_date = today + timedelta(days=5)
    date_from = today.strftime("%Y-%m-%d")
    date_to = end_date.strftime("%Y-%m-%d")

    url = f"https://financialmodelingprep.com/api/v3/earning_calendar?from={date_from}&to={date_to}&apikey={fmp_key}"
    
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode('utf-8'))
    except Exception as e:
        print("NO_ACTION")  # Fallback gracefully
        return

    upcoming_earnings = []
    for item in data:
        symbol = item.get("symbol")
        if symbol and symbol.upper() in held_tickers:
            upcoming_earnings.append({
                "ticker": symbol.upper(),
                "date": item.get("date"),
                "epsEstimate": item.get("epsEstimate"),
                "revenueEstimate": item.get("revenueEstimate"),
                "time": item.get("time")
            })

    if not upcoming_earnings:
        print("NO_ACTION")
        return

    # Output details in JSON for the caller to parse or alert
    result = {
        "status": "UPCOMING_EARNINGS_BREACH",
        "earnings": upcoming_earnings
    }
    print(json.dumps(result, indent=2))

if __name__ == "__main__":
    main()
