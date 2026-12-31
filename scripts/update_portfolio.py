import json
from datetime import datetime, timezone
from pathlib import Path
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
LATEST_PATH = ROOT / "latest.json"
OVERRIDES_PATH = ROOT / "overrides.json"


def load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def get_usd_cad(fallback: float) -> float:
    try:
        fx = yf.Ticker("USDCAD=X").history(period="5d")
        if not fx.empty:
            closes = fx["Close"].dropna()
            if not closes.empty:
                return round(float(closes.iloc[-1]), 4)
    except Exception:
        pass
    return round(float(fallback), 4)


def get_last_price(ticker: str) -> float | None:
    try:
        hist = yf.Ticker(ticker).history(period="5d")
        if not hist.empty:
            closes = hist["Close"].dropna()
            if not closes.empty:
                return float(closes.iloc[-1])
    except Exception:
        return None
    return None


def apply_calendar_notes(holding: dict, calendar_notes: dict) -> None:
    ticker = holding.get("ticker", "")
    base_ticker = ticker.split(".")[0]
    note = calendar_notes.get(ticker) or calendar_notes.get(base_ticker)
    if isinstance(note, dict) and note.get("earnings"):
        holding["next_earnings"] = note["earnings"]


def apply_override(holding: dict, manual_prices_cad: dict) -> bool:
    ticker = holding["ticker"]
    base_ticker = ticker.split(".")[0]
    price_cad = manual_prices_cad.get(ticker)
    if price_cad is None:
        price_cad = manual_prices_cad.get(base_ticker)
    if price_cad is None:
        return False

    shares = float(holding.get("shares", 0))
    cost_cad = float(holding.get("cost_cad", 0))
    mv_cad = round(float(price_cad) * shares, 2)

    holding["market_value_cad"] = mv_cad
    holding["unrealized_gl_cad"] = round(mv_cad - cost_cad, 2)
    holding["price_source"] = "manual_override"
    return True


def main():
    data = load_json(LATEST_PATH, {})
    overrides = load_json(OVERRIDES_PATH, {})

    manual_prices_cad = overrides.get("manual_prices_cad", {})
    calendar_notes = overrides.get("calendar_notes", {})

    fallback_fx = overrides.get("usd_cad_fallback", data.get("usd_cad", 1.4416))
    usd_cad = get_usd_cad(float(fallback_fx))

    holdings = data.get("holdings", [])
    investments_cad = 0.0
    total_cost_cad = 0.0

    for h in holdings:
        shares = float(h.get("shares", 0))
        cost_cad = float(h.get("cost_cad", 0))
        total_cost_cad += cost_cad

        apply_calendar_notes(h, calendar_notes)

        if apply_override(h, manual_prices_cad):
            investments_cad += float(h["market_value_cad"])
            continue

        price = get_last_price(h["ticker"])
        if price is not None:
            fx_mult = usd_cad if h.get("market") == "US" else 1.0
            mv_cad = round(price * shares * fx_mult, 2)
            h["market_value_cad"] = mv_cad
            h["unrealized_gl_cad"] = round(mv_cad - cost_cad, 2)
            h["price_source"] = "yfinance"
        else:
            mv_cad = float(h.get("market_value_cad", cost_cad))
            h["unrealized_gl_cad"] = round(mv_cad - cost_cad, 2)

        investments_cad += mv_cad

    cash_cad = float(overrides.get("cash_cad", data.get("cash_cad", 0.0)))
    investments_cad = round(investments_cad, 2)
    total_cost_cad = round(total_cost_cad, 2)

    data["as_of_utc"] = datetime.now(timezone.utc).isoformat()
    data["usd_cad"] = usd_cad
    data["cash_cad"] = round(cash_cad, 2)
    data["investments_cad"] = investments_cad
    data["portfolio_balance_cad"] = round(investments_cad + cash_cad, 2)
    data["total_cost_cad"] = total_cost_cad
    data["unrealized_gl_cad"] = round(investments_cad - total_cost_cad, 2)

    with LATEST_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
