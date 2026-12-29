"""
Fetches weekly prices for the funds in investment accounts from Alpha Vantage and sends
them to Glacier. Run by .github/workflows/fund-prices.yml (the server's free
PythonAnywhere plan can't reach Alpha Vantage itself).

Needs ALPHAVANTAGE_KEY and DEPLOY_KEY in the environment. Prints only counts: GitHub
logs can be public, so no symbols, prices or keys.
Standard library only.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

FEED = os.environ.get("FEED_URL", "https://sarathpeethu.pythonanywhere.com/api/fp/funds/feed/")
AV = "https://www.alphavantage.co/query"
BUDGET = 22            # Alpha Vantage requests per run (the free key allows 25 a day)
PAUSE = 13             # seconds between Alpha Vantage requests (at most 5 a minute)


def _http(url, data=None, headers=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.loads(res.read().decode() or "{}")


class Budget:
    def __init__(self, n):
        self.left = n

    def av(self, key, **params):
        if self.left <= 0:
            raise RuntimeError("budget")
        if self.left < BUDGET:
            time.sleep(PAUSE)
        self.left -= 1
        return _http(f"{AV}?{urllib.parse.urlencode({**params, 'apikey': key})}")


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _limited(d):
    text = f"{d.get('Information', '')} {d.get('Note', '')}".lower()
    return "rate limit" in text or "per day" in text or "frequency" in text


def fetch(budget, key, symbol, need_name):
    """(payload for the feed, stop) for one symbol."""
    out = {"symbol": symbol}
    d = budget.av(key, function="TIME_SERIES_WEEKLY_ADJUSTED", symbol=symbol)
    series = d.get("Weekly Adjusted Time Series")
    if series:
        out.update(adjusted=True, weekly={k: v.get("5. adjusted close") for k, v in series.items()},
                   # Payouts (for the yield) and the latest close before adjusting.
                   dividends={k: v.get("7. dividend amount") for k, v in series.items()
                              if _num(v.get("7. dividend amount")) > 0},
                   last_close=_num(series[max(series)].get("4. close")))
    elif _limited(d):
        return None, True
    else:
        d = budget.av(key, function="TIME_SERIES_WEEKLY", symbol=symbol)
        series = d.get("Weekly Time Series")
        if series:
            out.update(adjusted=False, weekly={k: v.get("4. close") for k, v in series.items()})
        elif _limited(d):
            return None, True
        else:
            out["error"] = "Alpha Vantage has no weekly prices for this symbol."
            # A symbol typed without its exchange ending (XEQT for XEQT.TRT): suggest the listing.
            if budget.left > 0:
                base = symbol.split(".")[0]
                found = [m for m in budget.av(key, function="SYMBOL_SEARCH", keywords=base).get("bestMatches", [])
                         if m.get("1. symbol", "").upper() != symbol.upper()
                         and m.get("1. symbol", "").upper().split(".")[0] == base.upper()]
                if found:
                    out["error"] += " Did you mean " + " or ".join(
                        f"{m['1. symbol']} ({m.get('4. region', '')})" for m in found[:2]) + "?"
    if need_name and "weekly" in out and budget.left > 0:
        for m in budget.av(key, function="SYMBOL_SEARCH", keywords=symbol).get("bestMatches", []):
            if m.get("1. symbol", "").upper() == symbol.upper():
                out.update(name=m.get("2. name", ""), currency=m.get("8. currency", ""))
                break
    return out, False


def main():
    key, deploy = os.environ.get("ALPHAVANTAGE_KEY", ""), os.environ.get("DEPLOY_KEY", "")
    if not key or not deploy:
        print("ALPHAVANTAGE_KEY or DEPLOY_KEY isn't set.")
        return 1
    headers = {"X-Deploy-Key": deploy}
    due = _http(FEED, headers=headers).get("due", [])
    print(f"{len(due)} due.")
    budget, sent, failed = Budget(BUDGET), 0, 0
    for row in due:
        try:
            payload, stop = fetch(budget, key, row["symbol"], row.get("need_name"))
        except RuntimeError:
            break
        except Exception:
            failed += 1
            continue
        if stop:
            print("Alpha Vantage's request limit reached; the rest go next run.")
            break
        _http(FEED, data=payload, headers=headers)
        if "weekly" in payload:
            sent += 1
        else:
            failed += 1
    print(f"Updated {sent}, without prices {failed}, Alpha Vantage requests left {budget.left}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
