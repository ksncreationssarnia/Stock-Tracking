import json
from datetime import datetime, timezone
from pathlib import Path
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
LATEST_PATH = ROOT / "latest.json"
OVERRIDES_PATH = ROOT / "overrides.json"
TRANSACTIONS_PATH = ROOT / "transactions.json"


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


def make_holding(ticker: str, market: str, shares: float, cost_cad: float) -> dict:
    return {
        "ticker": ticker,
        "market": market,
        "shares": round(shares, 6),
        "cost_cad": round(cost_cad, 2),
        "market_value_cad": round(cost_cad, 2),
        "unrealized_gl_cad": 0.0,
        "price_source": "cost_placeholder",
        "ex_div": None,
        "pay_date": None,
        "est_div_per_share": None,
        "projected_payout_cad": None,
        "next_earnings": None,
        "eps_forecast": None,
    }


def replay_transactions(holdings_list: list, cash_cad: float, transactions: list):
    holdings_by_ticker = {h["ticker"]: dict(h) for h in holdings_list}

    ordered = sorted(
        [tx for tx in transactions if isinstance(tx, dict)],
        key=lambda tx: (str(tx.get("date", "")), str(tx.get("id", ""))),
    )

    for tx in ordered:
        tx_type = str(tx.get("type", tx.get("side", ""))).upper().strip()

        if tx_type in ("DEPOSIT", "ADD_FUNDS", "CASH_IN"):
            amount = float(tx.get("amount_cad", tx.get("amount", 0.0)))
            cash_cad += amount
            continue

        if tx_type in ("WITHDRAW", "WITHDRAWAL", "CASH_OUT"):
            amount = float(tx.get("amount_cad", tx.get("amount", 0.0)))
            cash_cad -= amount
            continue

        ticker = str(tx.get("ticker", "")).upper().strip()
        if not ticker:
            continue

        market = str(tx.get("market", "CA" if ticker.endswith(".TO") else "US")).upper().strip()
        shares = float(tx.get("shares", 0.0))
        fees_cad = float(tx.get("fees_cad", 0.0))

        if "total_cad" in tx and tx["total_cad"] is not None:
            trade_total_cad = float(tx["total_cad"])
        else:
            price_cad = float(tx.get("price_cad", tx.get("price", 0.0)))
            trade_total_cad = shares * price_cad

        holding = holdings_by_ticker.get(ticker)
        if holding is None:
            holding = make_holding(ticker, market, 0.0, 0.0)
            holdings_by_ticker[ticker] = holding

        cur_shares = float(holding.get("shares", 0.0))
        cur_cost = float(holding.get("cost_cad", 0.0))

        if tx_type == "BUY":
            new_shares = cur_shares + shares
            new_cost = cur_cost + trade_total_cad + fees_cad
            holding["shares"] = round(new_shares, 6)
            holding["cost_cad"] = round(new_cost, 2)
            holding["market"] = market or holding.get("market", "US")
            cash_cad -= (trade_total_cad + fees_cad)

        elif tx_type == "SELL":
            if cur_shares > 0 and shares > 0:
                avg_cost = cur_cost / cur_shares
                sold_shares = min(cur_shares, shares)
                relieved_cost = avg_cost * sold_shares
                new_shares = max(0.0, cur_shares - sold_shares)
                new_cost = max(0.0, cur_cost - relieved_cost)
                holding["shares"] = round(new_shares, 6)
                holding["cost_cad"] = round(new_cost, 2)
            cash_cad += (trade_total_cad - fees_cad)

    rebuilt = [
        h for h in holdings_by_ticker.values()
        if float(h.get("shares", 0.0)) > 1e-9
    ]
    return rebuilt, round(cash_cad, 2)


def main():
    data = load_json(LATEST_PATH, {})
    overrides = load_json(OVERRIDES_PATH, {})
    transactions = load_json(TRANSACTIONS_PATH, [])

    manual_prices_cad = overrides.get("manual_prices_cad", {})
    calendar_notes = overrides.get("calendar_notes", {})

    fallback_fx = overrides.get("usd_cad_fallback", data.get("usd_cad", 1.4416))
    usd_cad = get_usd_cad(float(fallback_fx))

    base_cash = float(overrides.get("cash_cad", data.get("cash_cad", 0.0)))
    base_holdings = data.get("holdings", [])

    if isinstance(transactions, list) and len(transactions) > 0:
        holdings, cash_cad = replay_transactions(base_holdings, base_cash, transactions)
    else:
        holdings, cash_cad = base_holdings, round(base_cash, 2)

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

    investments_cad = round(investments_cad, 2)
    total_cost_cad = round(total_cost_cad, 2)

    data["as_of_utc"] = datetime.now(timezone.utc).isoformat()
    data["usd_cad"] = usd_cad
    data["cash_cad"] = cash_cad
    data["investments_cad"] = investments_cad
    data["portfolio_balance_cad"] = round(investments_cad + cash_cad, 2)
    data["total_cost_cad"] = total_cost_cad
    data["unrealized_gl_cad"] = round(investments_cad - total_cost_cad, 2)
    data["holdings"] = holdings

    with LATEST_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
