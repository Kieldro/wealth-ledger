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
    ("FBTC", "Fidelity Wise Origin Bitcoin Fund", "retirement", ("bitcoin", None, False, False)),
    ("IBIT", "", "investment", ("bitcoin", None, False, False)),
    ("BTC", "Grayscale Bitcoin Mini Trust ETF", "hsa", ("bitcoin", None, False, False)),  # the ETF trading as BTC
    ("BTC", "Grayscale Bitcoin Mini Trust ETF", "crypto", ("bitcoin", None, False, False)),  # an exchange's coin, mislabelled
    ("ETH", "Grayscale Ethereum Mini Trust", "retirement", ("ethereum", None, False, False)),
    ("USDT", "Tether", "crypto", ("cash", None, False, False)),
    ("DOGE", "Dogecoin", "crypto", ("crypto_other", None, False, False)),
    ("BSOL", "", "investment", ("solana", None, False, False)),
    ("ZCSH", "", "investment", ("crypto_other", None, False, False)),
    ("PSLV", "Sprott Physical Silver Trust", "retirement", ("metals", X.SILVER, False, False)),
    ("GLD", "", "investment", ("metals", X.GOLD, False, False)),
    ("PHYS", "", "investment", ("metals", X.GOLD, False, False)),
    ("SPPP", "", "investment", ("metals", X.PGM, False, False)),
    ("CEF", "Sprott Physical Gold and Silver Trust", "investment", ("metals", X.OTHER_METAL, False, False)),  # two metals
    ("GDX", "VanEck Gold Miners ETF", "retirement", ("metals", X.GOLD, True, False)),
    ("NEM", "Newmont Corp", "retirement", ("metals", X.GOLD, True, False)),
    ("WPM", "", "retirement", ("metals", X.GOLD, True, False)),  # a streamer, with the gold miners
    ("PAAS", "", "retirement", ("metals", X.SILVER, True, False)),
    ("SBSW", "", "retirement", ("metals", X.PGM, True, False)),
    ("ZZGM", "Example Junior Gold Miners Fund", "investment", ("metals", X.GOLD, True, False)),  # by description
    ("ZZSM", "Example Silver Miners Fund", "investment", ("metals", X.SILVER, True, False)),
    ("ZZPT", "Example Physical Platinum Trust", "investment", ("metals", X.PGM, False, False)),
    ("RIO", "Rio Tinto ADR", "retirement", ("mining", None, False, False)),
    ("LITP", "Sprott Lithium Miners ETF", "retirement", ("mining", None, False, False)),
    ("URNM", "Sprott Uranium Miners ETF", "retirement", ("uranium", None, False, False)),  # uranium before generic miners
    ("ZZU", "Example Uranium Trust", "investment", ("uranium", None, False, False)),
    ("TLT", "iShares 20+ Year Treasury Bond ETF", "retirement", ("bonds", None, False, False)),
    ("ZZB01", "Example Intermediate Treasury Bond Fund", "retirement", ("bonds", None, False, False)),
    ("SPAXX", "Fidelity Government Money Market", "retirement", ("cash", None, False, False)),
    ("SPAXX**", "", "retirement", ("cash", None, False, False)),  # a core position's marker
    ("ZZZXX", "", "investment", ("cash", None, False, False)),  # any money market ticker
    ("", "FDIC insured deposit", "checking", ("cash", None, False, False)),
    ("SGOV", "", "investment", ("cash", None, False, False)),
    ("VTI", "Vanguard Total Stock Market ETF", "investment", ("stocks", None, False, False)),
    ("VFFVX", "Vanguard Target Retirement 2055 Fund", "retirement", ("stocks", None, False, False)),  # target-date: stocks
    ("ZZQ", "Example Widgets Inc", "investment", ("stocks", None, False, False)),
    ("ZZQ", "", "investment", ("stocks", None, False, True)),  # nothing recognised: stocks, flagged
])
def test_classify(sym, desc, kind, want):
    assert X.classify(sym, desc, kind) == want


def test_owner_overrides_win_and_bad_ones_are_dropped():
    over = X.overrides({"zzq": "uranium", "GDX": "stocks", "ZZM": "miners", "ZZBAD": "tulips", "_help": "x",
                        "Watch": "other"})
    assert over == {"zzq": "uranium", "GDX": "stocks", "ZZM": "miners", "Watch": "other"}
    assert X.classify("ZZQ", "", "investment", over) == ("uranium", None, False, False)
    assert X.classify("GDX", "VanEck Gold Miners", "retirement", over) == ("stocks", None, False, False)
    assert X.classify("ZZM", "", "investment", over) == ("metals", X.OTHER_METAL, True, False)  # no metal to read


def test_overrides_take_a_metal():
    over = X.overrides({"ZZG": "Gold", "ZZS": "silver_miners", "ZZP": "platinum_palladium", "ZZX": "copper_miners"})
    assert over == {"ZZG": "gold", "ZZS": "silver_miners", "ZZP": "platinum_palladium"}
    assert X.classify("ZZG", "", "investment", over) == ("metals", X.GOLD, False, False)
    assert X.classify("ZZS", "", "investment", over) == ("metals", X.SILVER, True, False)
    assert X.classify("ZZP", "", "investment", over) == ("metals", X.PGM, False, False)
    assert X.classify("GDX", "", "investment", {"GDX": "silver_miners"}) == ("metals", X.SILVER, True, False)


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


def test_metals_subtotal_per_metal_with_their_funds_and_miners():
    """One Precious metals class; a sub-total per metal: the bars, the metal's funds and its miners (marked)."""
    accounts = {"ira": {"name": "IRA (0002)", "balance": 6600.0, "kind": "retirement"}}
    holdings = {"ira": [{"symbol": "SLV", "description": "iShares Silver Trust", "value": 900.0},
                        {"symbol": "PHYS", "description": "Sprott Physical Gold Trust", "value": 600.0},
                        {"symbol": "GDX", "description": "Gold Miners ETF", "value": 2000.0},
                        {"symbol": "PAAS", "description": "Pan American Silver", "value": 300.0},
                        {"symbol": "SBSW", "description": "Sibanye Stillwater", "value": 250.0},
                        {"symbol": "CEF", "description": "Sprott Physical Gold and Silver Trust", "value": 50.0},
                        {"symbol": "RIO", "description": "Rio Tinto", "value": 1000.0},
                        {"symbol": "URNM", "description": "Uranium miners", "value": 1500.0}]}
    metals = {"Total metals value": {"metals": {"gold": {"spot": 4000.0, "oz": 2}, "silver": {"value": 1000.0, "oz": 20},
                                                "platinum": {"value": 500.0, "oz": 0.5}}}}
    out = build([line("IRA", 6600.0, accounts=["ira"]), line("Total metals value", 9500.0, "estimate (spot)")],
                holdings=holdings, accounts=accounts, metals=metals)
    k = by_key(out)
    assert k["metals"]["value"] == 13600.0
    assert k["metals"]["parts"] == [{"label": X.GOLD, "value": 10600.0, "miners": 2000.0},
                                    {"label": X.SILVER, "value": 2200.0, "miners": 300.0},
                                    {"label": X.PGM, "value": 750.0, "miners": 250.0},
                                    {"label": X.OTHER_METAL, "value": 50.0}]
    assert sum(p["value"] for p in k["metals"]["parts"]) == k["metals"]["value"]  # the sub-totals add up
    assert [(l["line"], l["part"], l.get("miner", False)) for l in k["metals"]["lines"]] == [
        ("Physical gold (2 oz)", X.GOLD, False), ("PHYS · IRA", X.GOLD, False), ("GDX · IRA", X.GOLD, True),
        ("Physical silver (20 oz)", X.SILVER, False), ("SLV · IRA", X.SILVER, False), ("PAAS · IRA", X.SILVER, True),
        ("Physical platinum (0.5 oz)", X.PGM, False), ("SBSW · IRA", X.PGM, True), ("CEF · IRA", X.OTHER_METAL, False)]
    assert k["metals"]["est"] == 9500.0 and k["metals"]["live"] == 4100.0
    assert k["mining"]["value"] == 1000.0 and k["uranium"]["value"] == 1500.0


def test_one_metal_without_miners_needs_no_subtotal():
    metals = {"Total metals value": {"metals": {"gold": {"value": 3000.0, "oz": 1}}}}
    k = by_key(build([line("Total metals value", 3000.0, "estimate (spot)")], metals=metals))
    assert "parts" not in k["metals"] and k["metals"]["lines"][0]["part"] == X.GOLD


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
