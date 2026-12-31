import json
from datetime import datetime, timezone
from pathlib import Path
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
LATEST_PATH = ROOT / "latest.json"
OVERRIDES_PATH = ROOT / "overrides.json"
TRANSACTIONS_PATH = ROOT / "transactions.json"

ACCOUNTS = ("TFSA", "RRSP", "FHSA")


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


def get_quote_and_sector(ticker: str):
    candidates = [ticker]
    if "." not in ticker:
        candidates.extend([f"{ticker}.CN", f"{ticker}.TO"])

    for sym in candidates:
        try:
            t = yf.Ticker(sym)
            hist = t.history(period="5d")
            if not hist.empty:
                closes = hist["Close"].dropna()
                if not closes.empty:
                    info = t.info or {}
                    sector = info.get("sector") or info.get("quoteType")
                    return float(closes.iloc[-1]), sector, sym
        except Exception:
            pass
    return None, None, ticker


def is_override_active(rule: dict, now_utc: datetime) -> bool:
    if not isinstance(rule, dict):
        return False
    if rule.get("enabled") is False:
        return False
    expires_at = rule.get("expires_at")
    if expires_at:
        try:
            exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if now_utc > exp:
                return False
        except ValueError:
            return False
    return True


def resolve_override(ticker: str, overrides: dict, now_utc: datetime):
    rules = overrides.get("price_overrides", {})
    legacy_prices = overrides.get("manual_prices_cad", {})
    sectors = overrides.get("sector_overrides", {})
    base = ticker.split(".")[0]

    sector_override = sectors.get(ticker) or sectors.get(base)

    rule = rules.get(ticker) or rules.get(base)
    if is_override_active(rule, now_utc) and rule.get("manual_price_cad") is not None:
        return float(rule["manual_price_cad"]), sector_override

    if overrides.get("use_legacy_manual_prices", False):
        legacy = legacy_prices.get(ticker) if ticker in legacy_prices else legacy_prices.get(base)
        if legacy is not None:
            return float(legacy), sector_override

    return None, sector_override


def make_holding(ticker: str, market: str, account: str, shares: float, cost_cad: float, cost_usd=None) -> dict:
    return {
        "ticker": ticker,
        "market": market,
        "account": account,
        "sector": "Unclassified",
        "shares": round(shares, 6),
        "cost_cad": round(cost_cad, 2),
        "cost_usd": round(cost_usd, 2) if cost_usd is not None else None,
        "market_value_cad": round(cost_cad, 2),
        "market_value_usd": None,
        "unrealized_gl_cad": 0.0,
        "unrealized_gl_usd": None,
        "price_source": "cost_placeholder",
    }


def replay_account(holdings_list: list, cash_cad: float, transactions: list, account: str, usd_cad: float):
    by_ticker = {h["ticker"]: dict(h, account=account) for h in holdings_list}
    acct_txs = [
        tx for tx in transactions
        if isinstance(tx, dict) and str(tx.get("account", "TFSA")).upper().strip() == account
    ]
    ordered = sorted(acct_txs, key=lambda tx: (str(tx.get("date", "")), str(tx.get("id", ""))))

    for tx in ordered:
        tx_type = str(tx.get("type", tx.get("side", ""))).upper().strip()
        if tx_type in ("DEPOSIT", "ADD_FUNDS", "CASH_IN"):
            cash_cad += float(tx.get("amount_cad", tx.get("amount", 0.0)))
            continue
        if tx_type in ("WITHDRAW", "WITHDRAWAL", "CASH_OUT"):
            cash_cad -= float(tx.get("amount_cad", tx.get("amount", 0.0)))
            continue

        ticker = str(tx.get("ticker", "")).upper().strip()
        if not ticker:
            continue
        market = str(tx.get("market", "CA" if ticker.endswith((".TO", ".CN")) else "US")).upper().strip()
        shares = float(tx.get("shares", 0.0))
        fees_cad = float(tx.get("fees_cad", 0.0))
        fx_used = float(tx.get("fx_rate_used") or usd_cad)

        if tx.get("total_cad") is not None:
            trade_total_cad = float(tx["total_cad"])
        else:
            price_cad = float(tx.get("price_cad", tx.get("price", 0.0)))
            trade_total_cad = shares * price_cad

        h = by_ticker.get(ticker)
        if h is None:
            h = make_holding(ticker, market, account, 0.0, 0.0, 0.0 if market == "US" else None)
            by_ticker[ticker] = h

        cur_shares = float(h.get("shares", 0.0))
        cur_cost_cad = float(h.get("cost_cad", 0.0))
        cur_cost_usd = float(h.get("cost_usd") or (cur_cost_cad / fx_used if market == "US" else 0.0))

        if tx_type == "BUY":
            added_cost_cad = trade_total_cad + fees_cad
            h["shares"] = round(cur_shares + shares, 6)
            h["cost_cad"] = round(cur_cost_cad + added_cost_cad, 2)
            if market == "US":
                added_cost_usd = float(tx.get("total_usd") or (added_cost_cad / fx_used))
                h["cost_usd"] = round(cur_cost_usd + added_cost_usd, 2)
            h["market"] = market
            cash_cad -= added_cost_cad
        elif tx_type == "SELL":
            if cur_shares > 0 and shares > 0:
                sold = min(cur_shares, shares)
                ratio = sold / cur_shares
                h["shares"] = round(max(0.0, cur_shares - sold), 6)
                h["cost_cad"] = round(max(0.0, cur_cost_cad - cur_cost_cad * ratio), 2)
                if market == "US":
                    h["cost_usd"] = round(max(0.0, cur_cost_usd - cur_cost_usd * ratio), 2)
            cash_cad += (trade_total_cad - fees_cad)

    rebuilt = [h for h in by_ticker.values() if float(h.get("shares", 0.0)) > 1e-9]
    return rebuilt, round(cash_cad, 2)


def price_holdings(holdings: list, overrides: dict, usd_cad: float, now_utc: datetime):
    investments_cad = 0.0
    total_cost_cad = 0.0
    by_market_cad = {}
    by_sector_cad = {}

    for h in holdings:
        shares = float(h.get("shares", 0.0))
        cost_cad = float(h.get("cost_cad", 0.0))
        market = str(h.get("market", "CA")).upper()
        total_cost_cad += cost_cad

        override_price_cad, sector_override = resolve_override(h["ticker"], overrides, now_utc)
        yf_price, yf_sector, resolved_sym = get_quote_and_sector(h["ticker"])

        if market == "OVERRIDE" and yf_price is not None:
            market = "CA" if resolved_sym.endswith((".TO", ".CN")) else "US"
            h["market"] = market

        sector = sector_override or yf_sector or h.get("sector") or ("ETF" if market == "CA" else "Unclassified")
        if sector == "ECNQUOTE":
            sector = "Unclassified"
        h["sector"] = sector

        if override_price_cad is not None:
            mv_cad = round(override_price_cad * shares, 2)
            h["market_value_cad"] = mv_cad
            h["price_source"] = "manual_override"
        elif yf_price is not None:
            fx_mult = usd_cad if market == "US" else 1.0
            mv_cad = round(yf_price * shares * fx_mult, 2)
            h["market_value_cad"] = mv_cad
            h["price_source"] = "yfinance"
            if market == "US":
                h["market_value_usd"] = round(yf_price * shares, 2)
        else:
            mv_cad = float(h.get("market_value_cad", cost_cad))
            h["price_source"] = "cached_fallback"

        if market == "US":
            cost_usd = h.get("cost_usd")
            if cost_usd is None:
                cost_usd = round(cost_cad / usd_cad, 2) if usd_cad else None
                h["cost_usd"] = cost_usd
            mv_usd = h.get("market_value_usd")
            if mv_usd is None and usd_cad:
                mv_usd = round(mv_cad / usd_cad, 2)
                h["market_value_usd"] = mv_usd
            if cost_usd is not None and mv_usd is not None:
                h["unrealized_gl_usd"] = round(mv_usd - cost_usd, 2)

        h["unrealized_gl_cad"] = round(mv_cad - cost_cad, 2)
        investments_cad += mv_cad
        by_market_cad[market] = round(by_market_cad.get(market, 0.0) + mv_cad, 2)
        by_sector_cad[sector] = round(by_sector_cad.get(sector, 0.0) + mv_cad, 2)

    return {
        "investments_cad": round(investments_cad, 2),
        "total_cost_cad": round(total_cost_cad, 2),
        "unrealized_gl_cad": round(investments_cad - total_cost_cad, 2),
        "by_market_cad": by_market_cad,
        "by_sector_cad": by_sector_cad,
    }


def main():
    now_utc = datetime.now(timezone.utc)
    data = load_json(LATEST_PATH, {})
    overrides = load_json(OVERRIDES_PATH, {})
    transactions = load_json(TRANSACTIONS_PATH, [])

    fallback_fx = overrides.get("usd_cad_fallback", data.get("usd_cad", 1.4416))
    usd_cad = get_usd_cad(float(fallback_fx))

    existing_accounts = data.get("accounts", {})
    base_tfsa_holdings = existing_accounts.get("TFSA", {}).get("holdings", data.get("holdings", []))
    base_tfsa_cash = float(
        existing_accounts.get("TFSA", {}).get("cash_cad", overrides.get("cash_cad", data.get("cash_cad", 0.0)))
    )

    accounts_out = {}
    all_holdings = []
    all_cash_cad = 0.0
    all_investments_cad = 0.0
    all_cost_cad = 0.0
    all_market_cad = {}
    all_sector_cad = {}

    for acct in ACCOUNTS:
        prev_acct = existing_accounts.get(acct, {})
        base_h = base_tfsa_holdings if acct == "TFSA" else prev_acct.get("holdings", [])
        base_c = base_tfsa_cash if acct == "TFSA" else float(prev_acct.get("cash_cad", 0.0))

        holdings, cash_cad = replay_account(base_h, base_c, transactions, acct, usd_cad)
        metrics = price_holdings(holdings, overrides, usd_cad, now_utc)

        balance_cad = round(metrics["investments_cad"] + cash_cad, 2)
        accounts_out[acct] = {
            "account": acct,
            "cash_cad": cash_cad,
            "investments_cad": metrics["investments_cad"],
            "portfolio_balance_cad": balance_cad,
            "total_cost_cad": metrics["total_cost_cad"],
            "unrealized_gl_cad": metrics["unrealized_gl_cad"],
            "by_market_cad": metrics["by_market_cad"],
            "by_sector_cad": metrics["by_sector_cad"],
            "holdings": holdings,
        }

        all_holdings.extend(holdings)
        all_cash_cad += cash_cad
        all_investments_cad += metrics["investments_cad"]
        all_cost_cad += metrics["total_cost_cad"]
        for k, v in metrics["by_market_cad"].items():
            all_market_cad[k] = round(all_market_cad.get(k, 0.0) + v, 2)
        for k, v in metrics["by_sector_cad"].items():
            all_sector_cad[k] = round(all_sector_cad.get(k, 0.0) + v, 2)

    all_cash_cad = round(all_cash_cad, 2)
    all_investments_cad = round(all_investments_cad, 2)
    all_cost_cad = round(all_cost_cad, 2)

    data["schema_version"] = 2
    data["as_of_utc"] = now_utc.isoformat()
    data["usd_cad"] = usd_cad
    data["cash_cad"] = all_cash_cad
    data["investments_cad"] = all_investments_cad
    data["portfolio_balance_cad"] = round(all_investments_cad + all_cash_cad, 2)
    data["total_cost_cad"] = all_cost_cad
    data["unrealized_gl_cad"] = round(all_investments_cad - all_cost_cad, 2)
    data["by_market_cad"] = all_market_cad
    data["by_sector_cad"] = all_sector_cad
    data["accounts"] = accounts_out
    data["holdings"] = all_holdings

    with LATEST_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
