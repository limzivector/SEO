from __future__ import annotations
import os
import json
import urllib.request
from datetime import datetime

CORE_WATCHLIST = [
    "NVDA", "MSFT", "META", "AMZN", "GOOGL", "AAPL",
    "V", "MA", "COST", "NVO", "MELI", "ADBE", "CRM",
    "ISRG", "INTU", "NOW", "PANW", "ANET",
]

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
        print("ERROR: FMP_API_KEY not found")
        return

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    
    # Build watchlist
    tickers = list(CORE_WATCHLIST)
    seen = set(CORE_WATCHLIST)
    
    portfolio_path = os.path.join(base_dir, 'data', 'portfolio.json')
    if os.path.exists(portfolio_path):
        try:
            with open(portfolio_path, 'r', encoding='utf-8') as f:
                pdata = json.load(f)
            for pos in pdata.get("positions", []):
                t = (pos.get("ticker") or "").upper().strip()
                if t and t not in seen and t not in ("BTC", "IBIT"):
                    tickers.append(t)
                    seen.add(t)
        except Exception:
            pass

    if not tickers:
        print("NO_ACTION")
        return

    # Call FMP batch quote API in a single query
    tickers_str = ",".join(tickers)
    url = f"https://financialmodelingprep.com/api/v3/quote/{tickers_str}?apikey={fmp_key}"

    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode('utf-8'))
    except Exception:
        print("NO_ACTION")
        return

    dips = []
    for item in data:
        symbol = item.get("symbol")
        change_pct = item.get("changesPercentage")
        
        # Check for 7%+ drop
        if change_pct is not None and change_pct <= -7.0:
            dips.append({
                "ticker": symbol.upper(),
                "price": item.get("price"),
                "change": item.get("change"),
                "changesPercentage": change_pct,
                "volume": item.get("volume"),
                "pe": item.get("pe"),
                "timestamp": item.get("timestamp")
            })

    if not dips:
        print("NO_ACTION")
        return

    # Output details in JSON for the caller to parse or alert
    result = {
        "status": "MARKET_DIP_BREACH",
        "dips": dips
    }
    print(json.dumps(result, indent=2))

if __name__ == "__main__":
    main()
