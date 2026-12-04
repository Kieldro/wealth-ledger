"""insights/exposure.py: classing positions and regrouping asset lines by asset class (synthetic data only)."""
import pytest

from insights import exposure as X

CATS = {"Checking": "checking", "Brokerage": "taxable", "IRA": "retirement", "401k": "retirement",
        "Total cryptocurrency (USD)": "crypto", "ExchangeA": "crypto", "Total metals value": "metals", "Home": "realestate",
        "Car": "vehicles", "Watch": "other"}
SRC = {"live": "live", "sheet": "sheet", "estimate": "est"}


def cat(line):
    return CATS[line["line"]]


def src(line):
    return SRC[line["from"].split(" ")[0]]


def line(name, used, frm="live", accounts=None):
    return {"line": name, "type": "asset", "used": used, "from": frm, **({"accounts": accounts} if accounts else {})}


@pytest.mark.parametrize("sym, desc, kind, want", [
    ("FBTC", "Fidelity Wise Origin Bitcoin Fund", "retirement", ("bitcoin", None, False)),
    ("IBIT", "", "investment", ("bitcoin", None, False)),
    ("BTC", "Grayscale Bitcoin Mini Trust ETF", "hsa", ("bitcoin", None, False)),  # the ETF trading as BTC
    ("BTC", "Grayscale Bitcoin Mini Trust ETF", "crypto", ("bitcoin", None, False)),  # an exchange's coin, mislabelled
    ("ETH", "Grayscale Ethereum Mini Trust", "retirement", ("ethereum", None, False)),
    ("USDT", "Tether", "crypto", ("cash", None, False)),
    ("DOGE", "Dogecoin", "crypto", ("crypto_other", None, False)),
    ("BSOL", "", "investment", ("solana", None, False)),
    ("ZCSH", "", "investment", ("crypto_other", None, False)),
    ("PSLV", "Sprott Physical Silver Trust", "retirement", ("metals", X.PHYSICAL, False)),
    ("GLD", "", "investment", ("metals", X.PHYSICAL, False)),
    ("GDX", "VanEck Gold Miners ETF", "retirement", ("metals", X.MINERS, False)),
    ("NEM", "Newmont Corp", "retirement", ("metals", X.MINERS, False)),
    ("ZZGM", "Example Junior Gold Miners Fund", "investment", ("metals", X.MINERS, False)),  # by description
    ("RIO", "Rio Tinto ADR", "retirement", ("mining", None, False)),
    ("LITP", "Sprott Lithium Miners ETF", "retirement", ("mining", None, False)),
    ("URNM", "Sprott Uranium Miners ETF", "retirement", ("uranium", None, False)),  # uranium before generic miners
    ("ZZU", "Example Uranium Trust", "investment", ("uranium", None, False)),
    ("TLT", "iShares 20+ Year Treasury Bond ETF", "retirement", ("bonds", None, False)),
    ("ZZB01", "Example Intermediate Treasury Bond Fund", "retirement", ("bonds", None, False)),
    ("SPAXX", "Fidelity Government Money Market", "retirement", ("cash", None, False)),
    ("SPAXX**", "", "retirement", ("cash", None, False)),  # a core position's marker
    ("ZZZXX", "", "investment", ("cash", None, False)),  # any money market ticker
    ("", "FDIC insured deposit", "checking", ("cash", None, False)),
    ("SGOV", "", "investment", ("cash", None, False)),
    ("VTI", "Vanguard Total Stock Market ETF", "investment", ("stocks", None, False)),
    ("VFFVX", "Vanguard Target Retirement 2055 Fund", "retirement", ("stocks", None, False)),  # target-date: stocks
    ("ZZQ", "Example Widgets Inc", "investment", ("stocks", None, False)),
    ("ZZQ", "", "investment", ("stocks", None, True)),  # nothing recognised: stocks, flagged
])
def test_classify(sym, desc, kind, want):
    assert X.classify(sym, desc, kind) == want


def test_owner_overrides_win_and_bad_ones_are_dropped():
    over = X.overrides({"zzq": "uranium", "GDX": "stocks", "ZZM": "miners", "ZZBAD": "tulips", "_help": "x",
                        "Watch": "other"})
    assert over == {"zzq": "uranium", "GDX": "stocks", "ZZM": "miners", "Watch": "other"}
    assert X.classify("ZZQ", "", "investment", over) == ("uranium", None, False)
    assert X.classify("GDX", "VanEck Gold Miners", "retirement", over) == ("stocks", None, False)
    assert X.classify("ZZM", "", "investment", over) == ("metals", X.MINERS, False)


def build(lines, **kw):
    kw.setdefault("holdings", {})
    kw.setdefault("accounts", {})
    return X.build(lines, category=cat, source=src, crypto_line="Total cryptocurrency (USD)", **kw)


def by_key(out):
    return {c["key"]: c for c in out["classes"]}


def test_bitcoin_gathers_coins_and_funds_without_double_counting():
    """Coins in wallets (the crypto total) plus spot bitcoin funds in a brokerage and an IRA (FBTC, the Mini Trust
    'BTC'). An exchange's own synced account is not a networth line, so its coins are not looked at again."""
    accounts = {"brk": {"name": "Brokerage (0001)", "balance": 10000.0, "kind": "investment"},
                "ira": {"name": "IRA (0002)", "balance": 5000.0, "kind": "retirement"},
                "cb": {"name": "Exchange Wallet (ab12cd34-0000)", "balance": 9000.0, "kind": "crypto"}}
    holdings = {"brk": [{"symbol": "FBTC", "description": "Bitcoin fund", "value": 6000.0},
                        {"symbol": "VTI", "description": "Total Market ETF", "value": 3000.0}],
                "ira": [{"symbol": "BTC", "description": "Grayscale Bitcoin Mini Trust ETF", "value": 2000.0},
                        {"symbol": "SPAXX", "description": "Money market", "value": 3000.0}],
                "cb": [{"symbol": "BTC", "description": "Grayscale Bitcoin Mini Trust ETF", "value": 9000.0}]}
    crypto = {"holdings": [
        {"wallet": "Cold Wallet", "coin": "BTC", "value": 20000.0, "qty_source": "onchain", "counted": True},
        {"wallet": "ExchangeA", "coin": "BTC", "value": 9000.0, "qty_source": "exchange-api", "counted": True},
        {"wallet": "ExchangeA", "coin": "USDT", "value": 500.0, "qty_source": "exchange-api", "counted": True},
        {"wallet": "ExchangeA", "coin": "USD", "value": 70.0, "qty_source": "exchange-api", "counted": False}]}
    lines = [line("Brokerage", 10000.0, accounts=["brk"]), line("IRA", 5000.0, accounts=["ira"]),
             line("Total cryptocurrency (USD)", 29500.0, "estimate (qty: onchain/sheet)"),
             line("ExchangeA", 70.0, "live reading (exchange-api USD balance)")]
    out = build(lines, holdings=holdings, accounts=accounts, crypto=crypto, crypto_cash_rows={"ExchangeA"},
                live_qty={"onchain"})
    k = by_key(out)
    assert k["bitcoin"]["value"] == 37000.0  # 20000 + 9000 coins + 6000 FBTC + 2000 Mini Trust; the 9000 feed not again
    assert {l["line"]: l["value"] for l in k["bitcoin"]["lines"]} == {
        "Cold Wallet BTC": 20000.0, "ExchangeA BTC": 9000.0, "FBTC · Brokerage": 6000.0, "BTC · IRA": 2000.0}
    assert {l["line"]: l["source"] for l in k["bitcoin"]["lines"]}["Cold Wallet BTC"] == "live"  # read on chain today
    assert {l["line"]: l["source"] for l in k["bitcoin"]["lines"]}["ExchangeA BTC"] == "est"  # the line's own badge
    assert {l["line"] for l in k["cash"]["lines"]} == {"SPAXX · IRA", "ExchangeA USDT", "ExchangeA", "Cash · Brokerage"}
    assert k["cash"]["value"] == 4570.0 and k["stocks"]["value"] == 3000.0  # stablecoin and exchange dollars = cash
    assert out["total"] == sum(l["used"] for l in lines) == sum(c["value"] for c in out["classes"])


def test_metals_join_physical_and_funds_and_miners_with_subtotals():
    accounts = {"ira": {"name": "IRA (0002)", "balance": 4000.0, "kind": "retirement"}}
    holdings = {"ira": [{"symbol": "SLV", "description": "iShares Silver Trust", "value": 900.0},
                        {"symbol": "GDX", "description": "Gold Miners ETF", "value": 2000.0},
                        {"symbol": "RIO", "description": "Rio Tinto", "value": 500.0},
                        {"symbol": "URNM", "description": "Uranium miners", "value": 500.0}]}
    metals = {"Total metals value": {"metals": {"gold": {"spot": 4000.0, "oz": 2}, "silver": {"value": 1000.0, "oz": 20}}}}
    out = build([line("IRA", 4000.0, accounts=["ira"]), line("Total metals value", 9000.0, "estimate (spot)")],
                holdings=holdings, accounts=accounts, metals=metals)
    k = by_key(out)
    assert k["metals"]["value"] == 11900.0
    assert k["metals"]["parts"] == [{"label": X.PHYSICAL, "value": 9900.0}, {"label": X.MINERS, "value": 2000.0}]
    assert [(l["line"], l["part"]) for l in k["metals"]["lines"]] == [
        ("Physical gold (2 oz)", X.PHYSICAL), ("Physical silver (20 oz)", X.PHYSICAL), ("SLV · IRA", X.PHYSICAL),
        ("GDX · IRA", X.MINERS)]
    assert k["metals"]["est"] == 9000.0 and k["metals"]["live"] == 2900.0
    assert k["mining"]["value"] == 500.0 and k["uranium"]["value"] == 500.0


def test_lines_without_holdings_keep_their_category_and_say_so():
    lines = [line("Checking", 1500.0), line("401k", 20000.0, "sheet"), line("Home", 300000.0, "estimate (avm)"),
             line("Car", 9000.0, "estimate (comps)"), line("Watch", 3000.0, "sheet"),
             line("Total metals value", 800.0, "sheet"),  # no valuation detail: one metals line
             line("Total cryptocurrency (USD)", 700.0, "sheet")]  # no detail: other crypto
    k = by_key(build(lines))
    assert k["cash"]["value"] == 1500.0 and k["unclassified"]["lines"][0]["line"] == "401k"
    assert k["unclassified"]["label"] == "Funds, not looked through" and k["unclassified"]["sheet"] == 20000.0
    assert (k["realestate"]["value"], k["vehicles"]["value"], k["other"]["value"]) == (300000.0, 9000.0, 3000.0)
    assert k["metals"]["value"] == 800.0 and "parts" not in k["metals"]
    assert k["crypto_other"]["value"] == 700.0


def test_typed_in_line_looked_through_to_entered_holdings_and_line_override():
    """dashboard.exposure_lines: a typed-in 401(k) total looked through to hand-entered positions, scaled to the line;
    dashboard.exposure with a line label places a whole line."""
    rows = [{"symbol": "ZZB01", "description": "Example Treasury Bond Fund", "value": 300.0},
            {"symbol": "ZZI01", "description": "Example International Index Fund", "value": 100.0}]
    out = build([line("401k", 800.0, "sheet"), line("Watch", 50.0, "sheet")], line_holdings={"401k": rows},
                over={"Watch": "metals"})
    k = by_key(out)
    assert k["bonds"]["value"] == 600.0 and k["stocks"]["value"] == 200.0 and "unclassified" not in k
    assert k["bonds"]["lines"][0]["line"] == "ZZB01 · 401k" and k["bonds"]["sheet"] == 600.0
    assert k["metals"]["value"] == 50.0


def test_account_cash_not_in_positions_and_stale_positions_scaled():
    accounts = {"a": {"name": "Brokerage (1)", "balance": 1000.0, "kind": "investment"},
                "b": {"name": "IRA (2)", "balance": 500.0, "kind": "retirement"}}
    holdings = {"a": [{"symbol": "VTI", "description": "Total Market ETF", "value": 800.0}],
                "b": [{"symbol": "VTI", "description": "Total Market ETF", "value": 800.0},
                      {"symbol": "ZZQ", "description": "", "value": 200.0}]}  # worth more than the balance now
    out = build([line("Brokerage", 1000.0, accounts=["a"]), line("IRA", 500.0, accounts=["b"])],
                holdings=holdings, accounts=accounts)
    k = by_key(out)
    assert {l["line"]: l["value"] for l in k["cash"]["lines"]} == {"Cash · Brokerage": 200.0}
    assert {l["line"]: l["value"] for l in k["stocks"]["lines"]} == {"VTI · Brokerage": 800.0, "VTI · IRA": 400.0,
                                                                    "ZZQ · IRA": 100.0}
    assert out["assumed"] == ["ZZQ"] and [l for l in k["stocks"]["lines"] if l.get("assumed")][0]["line"] == "ZZQ · IRA"
    assert out["total"] == 1500.0


def test_a_small_coin_rolls_into_other_crypto():
    crypto = {"holdings": [{"wallet": "W", "coin": "BTC", "value": 99000.0, "counted": True},
                           {"wallet": "W", "coin": "ETH", "value": 400.0, "counted": True},
                           {"wallet": "W", "coin": "XMR", "value": 600.0, "counted": True}]}
    k = by_key(build([line("Total cryptocurrency (USD)", 100000.0)], crypto=crypto))
    assert set(k) == {"bitcoin", "crypto_other", "monero"}  # ETH is 0.4% of everything, XMR 0.6%
    assert k["crypto_other"]["lines"] == [{"line": "W ETH", "value": 400.0, "source": "live"}]
