"""Assets by what they are exposed to, not by the account that holds them: the dashboard's Exposure card.

The same asset lines as the Assets card (networth.py), regrouped. A synced brokerage, IRA or HSA line is looked through
to its positions (v_holdings_latest) and each position is classed by its ticker: a spot bitcoin fund counts as Bitcoin
next to the coins in wallets, a physical-silver trust as Precious metals next to the bars in the safe. The crypto total
is split by coin. Precious metals is one class with a sub-total per metal (gold, silver, platinum & palladium, other):
the bars and coins of that metal, its funds and its miners (marked as miners, so that split still shows). A line with nothing to look through (a typed-in 401(k) total) keeps the
class its Assets category implies, and says so ("Funds, not looked through").

Classing a position, first match wins:
  1. the owner's override (personal.json dashboard.exposure: ticker -> class)
  2. a coin held in a crypto exchange account (account type crypto): BTC is bitcoin, USDT is cash, ...
  3. the built-in map of well-known public tickers below (spot crypto ETFs, metal trusts, miners, uranium, bonds, money
     market funds); "BTC" outside a crypto account is Grayscale's Bitcoin Mini Trust, an ETF, so still Bitcoin
  4. any ticker of the form XXXXX ending in XX: a money market fund, so cash
  5. the position's description (bond / treasury, money market, physical gold, uranium, bitcoin, ...)
  6. otherwise stocks; "assumed" when even the description doesn't read like a company or fund, so the card can flag it

Pure functions: the dashboard (server.py) reads the ledger and hands the rows in. Nothing here touches a file.
"""
from __future__ import annotations

import re

# key, label; the card's order (biggest first is the table's job, this is the tie-break and the legend)
CLASSES = [
    ("stocks", "Stocks & equity funds"),
    ("bonds", "Bonds"),
    ("cash", "Cash"),
    ("bitcoin", "Bitcoin"),
    ("ethereum", "Ethereum"),
    ("solana", "Solana"),
    ("monero", "Monero"),
    ("crypto_other", "Other crypto"),
    ("metals", "Precious metals"),
    ("mining", "Industrial metals & mining"),
    ("uranium", "Uranium"),
    ("realestate", "Real estate"),
    ("vehicles", "Vehicles"),
    ("other", "Other"),
    ("unclassified", "Funds, not looked through"),
]
LABEL = dict(CLASSES)
# Precious metals is one class (one donut slice) with a sub-total per metal in its rows; miners sit under their metal
GOLD, SILVER, PGM, OTHER_METAL = "Gold", "Silver", "Platinum & palladium", "Other"
METALS = (GOLD, SILVER, PGM, OTHER_METAL)
# override values beyond the CLASSES keys: "miners" (precious-metal miners, metal from the ticker or description) and
# a metal, alone (its bars, coins and funds) or with "_miners"
METAL_OVER = {"gold": GOLD, "silver": SILVER, "platinum": PGM, "palladium": PGM, "pgm": PGM, "platinum_palladium": PGM}
OVERRIDE_CLASSES = set(LABEL) | {"miners"} | set(METAL_OVER) | {f"{k}_miners" for k in METAL_OVER}
SMALL_COIN = 0.005  # a coin class under this share of all assets is shown inside Other crypto
COIN_CLASSES = ("ethereum", "solana", "monero")

# ---------- well-known public tickers ----------
_T = {
    "bitcoin": "FBTC IBIT GBTC BTC BITB ARKB HODL BRRR EZBC BTCO BTCW MSBT DEFI BITO BTF XBTF",
    "ethereum": "ETHA FETH ETHE ETH ETHW EZET QETH CETH ETHV TETH",
    "solana": "BSOL GSOL FSOL VSOL TSOL SOLZ SSK",
    "crypto_other": "ZCSH XRPC GXRP XRPZ LTCN",
    # physical metal trusts and ETFs
    "metals": "GLD IAU IAUM GLDM SGOL PHYS BAR AAAU OUNZ SLV SIVR PSLV PPLT PALL SPPP CEF GLTR",
    # gold, silver and platinum-group miners and their funds
    "miners": "GDX GDXJ SIL SILJ RING SGDM SGDJ GOAU GLDX AEM AG AGI NEM B GOLD PAAS WPM FNV RGLD KGC AU GFI HMY EQX "
              "IAG NGD BTG OR HL CDE EXK FSM SVM SSRM SBSW IMPUY ANGPY PLG EGO DRD NG USAS SILV",
    # diversified, base-metal, lithium and rare-earth miners
    "mining": "RIO VALE BHP FCX SCCO TECK SSUMY MP LAR LIXMF LITP LIT XME PICK COPX ALB SQM LAC GLNCY AAUKF NEXA HBM "
              "IVPAF TMC REMX SLX CLF",
    "uranium": "URNM URA URNJ SRUUF SPUT U.UN U-UN CCJ UROY NXE UEC DNN LEU UUUU URG EU PALAF BQSSF YLLXF NATKY GLATF "
               "DYLLF FCUUF ISOU EFR",
    "bonds": "TLT BND AGG BNDX VBTLX VBMFX VBTIX VTABX VCSH VCIT VCLT BIV BSV BLV SHY IEF IEI GOVT SCHZ SCHO SCHR SPTL "
             "VGLT VGIT VGSH TIP SCHP VTIP STIP LQD HYG JNK MUB VTEB TLH EDV ZROZ FXNAX FBND FTBFX FUAMX FIPDX VAIPX "
             "VFSUX VBIRX VSBSX IUSB ISTB",
    # Treasury bill funds hold cash-like paper a few weeks long
    "cash": "SGOV BIL BILS SHV TFLO USFR CASH FCASH CORE",
}
TICKERS: dict[str, str] = {s: cls for cls, syms in _T.items() for s in syms.split()}
# the metal behind a metal fund or a precious-metal miner (streaming and royalty companies under gold); a fund of more
# than one metal (CEF, GLTR) is Other
_M = {
    GOLD: "GLD IAU IAUM GLDM SGOL PHYS BAR AAAU OUNZ GDX GDXJ RING SGDM SGDJ GOAU GLDX AEM AGI NEM B GOLD WPM FNV RGLD "
          "KGC AU GFI HMY EQX IAG NGD BTG OR EGO DRD NG FSM SSRM",
    SILVER: "SLV SIVR PSLV SIL SILJ AG PAAS HL CDE EXK SVM USAS SILV",
    PGM: "PPLT PALL SPPP SBSW IMPUY ANGPY PLG",
}
METAL_OF: dict[str, str] = {s: m for m, syms in _M.items() for s in syms.split()}
# a coin's class when it is the coin itself (an exchange account's position, a wallet in the crypto total)
COINS = {"BTC": "bitcoin", "XBT": "bitcoin", "ETH": "ethereum", "ETH2": "ethereum", "STETH": "ethereum",
         "WETH": "ethereum", "SOL": "solana", "XMR": "monero"}
STABLE = {"USD", "USDT", "USDC", "DAI", "PYUSD", "USDP", "GUSD", "BUSD", "FDUSD", "TUSD", "USDE", "USDS", "RLUSD"}

_DESC = [  # (regex on the position's description, class); after the ticker map
    (r"\bmoney (market|mkt)|cash reserves?|government cash|fdic|insured deposit|\bsweep\b|treasury (bills?|money)", "cash"),
    (r"\b(gold|silver|platinum|palladium|precious metals?)\b.*\b(miners?|mining|royalt|streaming)|\b(junior )?(gold|silver) miners?", "miners"),
    (r"\bphysical (gold|silver|platinum|palladium)|\b(gold|silver|platinum|palladium) (trust|shares|bullion|etf)", "metals"),
    (r"uranium", "uranium"),
    (r"\b(miners?|mining|metals & mining|lithium|copper|rare earth)\b", "mining"),
    (r"\b(bonds?|bd|treasury|trsry|t-bills?|fixed income|municipal|muni|aggregate|tips)\b", "bonds"),
    (r"bitcoin", "bitcoin"),
    (r"\bether(eum)?\b", "ethereum"),
    (r"\bsolana\b", "solana"),
]
# reads like a company or a fund: classed as stocks without the "assumed" flag
_EQUITY = re.compile(r"\b(inc|corp|corporation|co|ltd|limited|plc|sa|se|ag|nv|ab|asa|oyj|holdings?|group|partners|lp|"
                     r"adr|ads|trust|fund|fd|fds|etf|index|idx|shares|stock|equity|portfolio|target|s&p|msci|ftse|"
                     r"vanguard|ishares|spdr|fidelity|schwab)\b", re.I)


def norm(sym: str | None) -> str:
    return str(sym or "").strip().upper().rstrip("*")


def overrides(raw: dict | None) -> dict[str, str]:
    """personal.json dashboard.exposure, cleaned: keys as given (a ticker, matched without case, or a balance-sheet line
    label, matched exactly), values that are classes; anything else is dropped."""
    out = {}
    for k, v in (raw or {}).items():
        if isinstance(k, str) and not k.startswith("_") and isinstance(v, str) and v.strip().lower() in OVERRIDE_CLASSES:
            out[k] = v.strip().lower()
    return out


def metal_of(sym: str = "", text: str = "") -> str:
    """The metal a metal fund, miner or holding is about: the ticker map, else the one metal its name says, else Other."""
    if norm(sym) in METAL_OF:
        return METAL_OF[norm(sym)]
    said = {m for pat, m in ((r"\bgold\b", GOLD), (r"\bsilver\b", SILVER), (r"\b(platinum|palladium)\b", PGM))
            if re.search(pat, text or "", re.I)}
    return said.pop() if len(said) == 1 else OTHER_METAL


def _split(cls: str, sym: str = "", text: str = "") -> tuple[str, str | None, bool]:
    """An internal class (an override's metal, "miners" included) -> (card class, its metal or None, a miner)."""
    if cls.endswith("_miners") and cls[:-7] in METAL_OVER:
        return "metals", METAL_OVER[cls[:-7]], True
    if cls in METAL_OVER:
        return "metals", METAL_OVER[cls], False
    if cls in ("metals", "miners"):
        return "metals", metal_of(sym, text), cls == "miners"
    return cls, None, False


def classify(symbol: str | None, description: str | None = "", account_kind: str | None = "",
             over: dict[str, str] | None = None) -> tuple[str, str | None, bool, bool]:
    """(class, metal or None, miner, assumed) for one position. metal: which of Precious metals' sub-totals it is in;
    miner: a precious-metal miner; assumed: nothing about it was recognised and it was put in stocks by default."""
    sym, desc = norm(symbol), str(description or "")
    over = {norm(k): v for k, v in (over or {}).items()}
    if sym and sym in over:
        return (*_split(over[sym], sym, desc), False)
    if account_kind == "crypto" and sym:
        if sym in STABLE:
            return "cash", None, False, False
        return COINS.get(sym, "crypto_other"), None, False, False
    if sym in TICKERS:
        return (*_split(TICKERS[sym], sym, desc), False)
    if re.fullmatch(r"[A-Z]{3}XX", sym):
        return "cash", None, False, False
    for pat, cls in _DESC:
        if re.search(pat, desc, re.I):
            return (*_split(cls, sym, desc), False)
    if not sym and not desc.strip():
        return "cash", None, False, False  # a blank position is the account's cash
    return "stocks", None, False, not _EQUITY.search(desc)


def coin_class(coin: str) -> str:
    """A coin's class inside the crypto total (wallets and exchanges)."""
    c = norm(coin)
    return "cash" if c in STABLE else COINS.get(c, "crypto_other")


def line_fallback(line: dict, category: str, over: dict[str, str], cash_rows: set[str]) -> tuple[str, str | None, bool]:
    """A balance-sheet line that isn't looked through: the owner's override for its label, else its Assets category's
    nearest class (checking and savings are cash, a brokerage or retirement total is a fund not looked through)."""
    name = line["line"]
    if name in over:
        return _split(over[name], "", name)
    if category in ("checking", "savings"):
        return "cash", None, False
    if category == "crypto":
        if name in cash_rows:
            return "cash", None, False
        return ("bitcoin" if re.search(r"bitcoin|\bbtc\b", name, re.I) else "crypto_other"), None, False
    if category == "metals":
        return "metals", metal_of("", name), False
    if category in ("realestate", "vehicles", "other"):
        return category, None, False
    return "unclassified", None, False


def short_account(name: str | None) -> str:
    """'Example Roth IRA (0000)' -> 'Example Roth IRA'; drops a feed's id suffix too."""
    return re.sub(r"\s*\((\d+|[0-9a-f-]{8,})\)$", "", str(name or "")).strip()


def build(lines: list[dict], *, category, source, holdings: dict[str, list[dict]], accounts: dict[str, dict],
          line_holdings: dict[str, list[dict]] | None = None, crypto: dict | None = None, crypto_line: str = "",
          crypto_cash_rows: set[str] | frozenset = frozenset(), live_qty: set[str] | frozenset = frozenset(),
          metals: dict[str, dict] | None = None, over: dict[str, str] | None = None) -> dict:
    """The card's data: {"total", "classes": [{key, label, value, live, est, sheet, pct, lines, parts}], "assumed"}.
    parts (Precious metals): a sub-total per metal, [{label, value, miners?}], its lines carrying "part" (the metal) and
    "miner"; only when there is more than one metal or any miner, else the class's lines say it all.

    lines      networth.py lines (assets only are used); a synced one lists its account ids in "accounts"
    category   line -> its Assets category (server.categorize); source: line -> live / est / sheet
    holdings   account id -> positions [{symbol, description, value}] (v_holdings_latest, coins priced)
    accounts   account id -> {"name", "balance", "kind"} (v_accounts)
    line_holdings  line label -> positions to look a typed-in line through (dashboard.exposure_lines), scaled to it
    crypto     valuations detail of the crypto total ({"holdings": [{wallet, coin, value, counted}]})
    live_qty   where a coin amount comes from for it to count as read live (chain, exchange API), when the crypto total
               is from today; empty otherwise. Each coin is badged on its own: a wallet's typed-in coins don't make
               its on-chain bitcoin an estimate
    metals     line label -> valuations detail of that metals line ({"metals": {gold: {value | spot, oz}}})
    Every line's parts are scaled to add up to the line's value, so the classes add up to the Assets total."""
    over = over or {}
    items: list[dict] = []  # {cls, part, miner, line, value, source, title?, assumed?}

    def add(parts: list[dict], value: float, src: str, fallback: tuple[str, str | None, bool], label: str):
        """parts (each with cls, part, line, value) scaled to `value`; none, or nothing to scale = the fallback."""
        parts = [p for p in parts if abs(p["value"]) >= 0.005]
        tot = sum(p["value"] for p in parts)
        if not parts or abs(tot) < 0.005:
            items.append({"cls": fallback[0], "part": fallback[1], "miner": fallback[2], "line": label, "value": value,
                          "source": src})
            return
        k = value / tot
        for p in parts:
            items.append({**p, "value": p["value"] * k, "source": p.get("source") or src})

    def positions(rows: list[dict], where: str, kind: str | None) -> list[dict]:
        out = []
        for h in rows:
            cls, part, miner, assumed = classify(h.get("symbol"), h.get("description"), kind, over)
            sym = norm(h.get("symbol")) or (str(h.get("description") or "").strip()[:24] or "Cash")
            out.append({"cls": cls, "part": part, "miner": miner, "line": f"{sym} · {where}", "value": float(h.get("value") or 0),
                        "title": str(h.get("description") or ""), **({"assumed": True} if assumed else {})})
        return out

    for l in lines:
        value = l.get("used") or 0.0
        if l.get("type") != "asset" or abs(value) < 0.005:
            continue
        cat, src, name = category(l), source(l), l["line"]
        fb = line_fallback(l, cat, over, crypto_cash_rows)
        ids = [a for a in (l.get("accounts") or []) if a in accounts]
        if name in over:  # the owner placed this whole line
            add([], value, src, fb, name)
        elif cat in ("checking", "savings"):
            add([], value, src, fb, name)
        elif name == crypto_line and crypto and crypto.get("holdings"):
            parts = [{"cls": coin_class(h["coin"]), "part": None, "line": f"{h['wallet']} {norm(h['coin'])}",
                      "value": float(h.get("value") or 0), "source": "live" if h.get("qty_source") in live_qty else None}
                     for h in crypto["holdings"] if h.get("counted", True)]
            add(parts, value, src, fb, name)
        elif cat == "metals" and ((metals or {}).get(name) or {}).get("metals"):
            parts = []
            for metal, m in metals[name]["metals"].items():
                v = m.get("value")
                v = float(v) if v is not None else float(m.get("spot") or 0) * float(m.get("oz") or 0)
                oz = m.get("oz")
                parts.append({"cls": "metals", "part": metal_of("", metal), "miner": False, "value": v,
                              "line": f"Physical {metal}" + (f" ({float(oz):,.4g} oz)" if oz else "")})
            add(parts, value, src, fb, name)
        elif ids and any(holdings.get(a) for a in ids):
            parts = []
            for a in ids:
                acct = accounts[a]
                where, bal = short_account(acct.get("name")), float(acct.get("balance") or 0)
                ps = [p for p in positions(holdings.get(a) or [], where, acct.get("kind")) if abs(p["value"]) >= 0.005]
                held = sum(p["value"] for p in ps)
                if not ps:  # an account of the line with no positions: its balance as the line's own class
                    parts.append({"cls": fb[0], "part": fb[1], "miner": fb[2], "line": where, "value": bal})
                    continue
                if bal - held >= 0.5:  # balance not in a listed position: the account's cash
                    ps.append({"cls": "cash", "part": None, "line": f"Cash · {where}", "value": bal - held,
                               "title": "Balance not in a listed position"})
                elif held - bal >= 0.5 and held > 0:  # positions newer or older than the balance: scaled to it
                    ps = [{**p, "value": p["value"] * bal / held} for p in ps]
                parts += ps
            add(parts, value, src, fb, name)
        elif (line_holdings or {}).get(name):
            add(positions(line_holdings[name], name, None), value, src, fb, name)
        else:
            add([], value, src, fb, name)

    total = sum(i["value"] for i in items)
    by = {}
    for i in items:
        by.setdefault(i["cls"], 0.0)
        by[i["cls"]] += i["value"]
    for c in COIN_CLASSES:  # a coin that is a sliver of the whole is read inside Other crypto
        if c in by and total > 0 and abs(by[c]) < SMALL_COIN * total:
            for i in items:
                if i["cls"] == c:
                    i["cls"] = "crypto_other"
    classes = []
    for key, label in CLASSES:
        mine = [i for i in items if i["cls"] == key]
        if not mine:
            continue
        merged: dict[tuple, dict] = {}  # the same position named twice (two lots, two feeds) is one line
        for i in mine:
            m = merged.setdefault((i["line"], i["source"], i.get("part"), bool(i.get("miner"))), {
                "line": i["line"], "value": 0.0, "source": i["source"],
                **({"part": i["part"]} if i.get("part") else {}), **({"miner": True} if i.get("miner") else {}),
                **({"title": i["title"]} if i.get("title") else {}),
                **({"assumed": True} if i.get("assumed") else {})})
            m["value"] += i["value"]
        order = {m: n for n, m in enumerate(METALS)}  # metals: by metal, its bars and funds before its miners
        rows = sorted(merged.values(), key=lambda r: (order.get(r.get("part"), 0), bool(r.get("miner")), -abs(r["value"])))
        c = {"key": key, "label": LABEL[key], "value": 0.0, "live": 0.0, "est": 0.0, "sheet": 0.0, "lines": rows}
        for r in rows:
            c["value"] += r["value"]
            c[r["source"]] = c.get(r["source"], 0.0) + r["value"]
            r["value"] = round(r["value"], 2)
        rows[:] = [r for r in rows if abs(r["value"]) >= 0.5]  # cents left in a closed account say nothing
        parts: dict[str, dict] = {}
        for r in rows:
            if r.get("part"):
                p = parts.setdefault(r["part"], {"label": r["part"], "value": 0.0, "miners": 0.0})
                p["value"] += r["value"]
                p["miners"] += r["value"] if r.get("miner") else 0.0
        if len(parts) > 1 or any(r.get("miner") for r in rows):  # one metal and no miners: the lines say it all
            c["parts"] = [{"label": p["label"], "value": round(p["value"], 2),
                           **({"miners": round(p["miners"], 2)} if p["miners"] else {})}
                          for p in sorted(parts.values(), key=lambda p: order[p["label"]])]
        for k in ("value", "live", "est", "sheet"):
            c[k] = round(c[k], 2)
        c["pct"] = round(100 * c["value"] / total, 2) if total else 0
        classes.append(c)
    classes.sort(key=lambda c: -c["value"])
    assumed = sorted({r["line"].split(" · ")[0] for c in classes for r in c["lines"] if r.get("assumed")})
    return {"total": round(total, 2), "classes": classes, "assumed": assumed}
