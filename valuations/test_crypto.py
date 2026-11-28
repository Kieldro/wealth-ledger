"""Offline tests for valuations/crypto.py: BTC derivation vectors, signing vectors, sheet parse, source precedence.

  cd ~/repos/wealth-ledger && .venv/bin/python -m pytest valuations/test_crypto.py -q
"""
import hashlib
import hmac
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from valuations import crypto as c  # noqa: E402

EXCHANGES = {"Alphax", "Betax"}


@pytest.fixture(autouse=True)
def _no_personal_data(monkeypatch, tmp_path):
    """Never read the owner's personal.json or wallet exports from tests."""
    monkeypatch.setattr(c, "EXCHANGE_ROWS", EXCHANGES)
    monkeypatch.setattr(c, "IGNORE_COINS", set())
    monkeypatch.setattr(c, "XPUB_EXPORT_DIR", tmp_path / "no-exports")


# BIP84/49/44 test mnemonic "abandon x11 about" account-0 extended public keys and first addresses
ZPUB = "zpub6rFR7y4Q2AijBEqTUquhVz398htDFrtymD9xYYfG1m4wAcvPhXNfE3EfH1r1ADqtfSdVCToUG868RvUUkgDKf31mGDtKsAYz2oz2AGutZYs"
YPUB = "ypub6Ww3ibxVfGzLrAH1PNcjyAWenMTbbAosGNB6VvmSEgytSER9azLDWCxoJwW7Ke7icmizBMXrzBx9979FfaHxHcrArf3zbeJJJUZPf663zsP"
XPUB = "xpub6BosfCnifzxcFwrSzQiqu2DBVTshkCXacvNsWGYJVVhhawA7d4R5WSWGFNbi8Aw6ZRc1brxMyWMzG3DSSSSoekkudhUd9yLb6qx39T9nMdj"
MNEMONIC = " ".join(["abandon"] * 11 + ["about"])


def test_bip84_zpub_addresses():
    assert c.xpub_addresses(ZPUB, 0, 0, 2) == ["bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu",
                                               "bc1qnjg0jd8228aq7egyzacy8cys3knf9xvrerkf9g"]
    assert c.xpub_addresses(ZPUB, 1, 0, 1) == ["bc1q8c6fshw2dlwun7ekn9qwf37cu2rn755upcp6el"]


def test_bip49_ypub_address():
    assert c.xpub_addresses(YPUB, 0, 0, 1) == ["37VucYSaXLCAsxYyAPfbSi9eh4iEcbShgf"]


def test_bip44_xpub_address():
    assert c.xpub_addresses(XPUB, 0, 0, 1) == ["1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA"]


def test_xpub_script_override():
    # same key, forced to p2wpkh: matches what a segwit wallet exporting plain "xpub" would use
    assert c.xpub_addresses(XPUB, 0, 0, 1, "p2wpkh")[0].startswith("bc1q")


def test_bip32_vector1_public_ckd():
    # BIP32 test vector 1: public derivation from m/0H gives the published m/0H/1 xpub
    m0h = "xpub68Gmy5EdvgibQVfPdqkBBCHxA5htiqg55crXYuXoQRKfDBFA1WEjWgP6LHhwBZeNK1VTsfTFUHCdrfp1bgwQ9xv5ski8PX9rL2dZXvgGDnw"
    want = "xpub6ASuArnXKPbfEwhqN6e3mwBcDTgzisQN1wXN9BJcM47sSikHjJf3UFHKkNAWbWMiGj7Wf5uMash7SyYq527Hqck2AxYysAA7xmALppuCkwQ"
    key, chain, _ = c.parse_xpub(m0h)
    ck, cc = c.ckd_pub(key, chain, 1)
    raw = c.b58check_decode(want)
    assert (ck, cc) == (raw[45:], raw[13:45])


def _priv_to_account_zpub(mnemonic: str, path: list[int]) -> str:
    """Independent check: BIP39 seed -> private BIP32 derivation -> serialized zpub."""
    seed = hashlib.pbkdf2_hmac("sha512", mnemonic.encode(), b"mnemonic", 2048)
    I = hmac.new(b"Bitcoin seed", seed, hashlib.sha512).digest()
    k, ch, parent_fp = int.from_bytes(I[:32], "big"), I[32:], b"\0" * 4
    for i in path:
        pub = c._ser(c._pmul(k))
        data = (b"\0" + k.to_bytes(32, "big")) if i >= 2**31 else pub
        I = hmac.new(ch, data + i.to_bytes(4, "big"), hashlib.sha512).digest()
        parent_fp = c.hash160(pub)[:4]
        k, ch = (int.from_bytes(I[:32], "big") + k) % c._N, I[32:]
    payload = bytes.fromhex("04B24746") + bytes([len(path)]) + parent_fp + path[-1].to_bytes(4, "big") + ch + c._ser(c._pmul(k))
    return c.b58check_encode(payload)


def test_zpub_vector_matches_mnemonic():
    H = 2**31
    assert _priv_to_account_zpub(MNEMONIC, [84 + H, 0 + H, 0 + H]) == ZPUB


def test_ripemd160_fallback():
    assert c._ripemd160_py(b"").hex() == "9c1185a5c5e9fc54612808977ee8f548b2258d31"
    assert c._ripemd160_py(b"abc").hex() == "8eb208f7e05d987a9b044a8e98c6b087f15a0bfc"
    assert c._ripemd160_py(b"a" * 1000) == hashlib.new("ripemd160", b"a" * 1000).digest()


def test_bad_xpub_rejected():
    with pytest.raises(ValueError):
        c.parse_xpub(ZPUB[:-1] + ("t" if ZPUB[-1] != "t" else "u"))


def test_gap_limit_scan():
    used = {c.xpub_addresses(ZPUB, 0, 0, 30)[i]: (1000 * (i + 1)) for i in (0, 5, 24)}
    used[c.xpub_addresses(ZPUB, 1, 0, 1)[0]] = 7
    calls = []

    def lookup(a):
        calls.append(a)
        return (used[a], 1) if a in used else (0, 0)

    r = c.scan_xpub(ZPUB, lookup, gap=20)
    assert r["sats"] == 1000 + 6000 + 25000 + 7 and r["used"] == 4
    assert r["checked"] == (25 + 20) + (1 + 20)  # receive stops at index 44, change at 20


def test_kraken_signature_vector():
    # example from Kraken's REST API authentication docs
    secret = "kQH5HW/8p1uGOVjbgWA7FunAmGO8lsSUXNsu3eow76sz84Q18fWxnyRzBHCd3pd5nE9qa99HAZtuZuj6F1huXg=="
    post = "nonce=1616492376594&ordertype=limit&pair=XBTUSD&price=37500&type=buy&volume=1.25"
    assert c.kraken_sign("/0/private/AddOrder", post, "1616492376594", secret) == \
        "4/dpxb3iT4tp/ZCVEwSnEsLxx0bqyhLpdfOpc6fn7OR8+UClSV5n9E6aSS8MPtnRfp32bAb0nmbRn6H8ndwLUQ=="


def test_gemini_signature_formula():
    # Gemini docs: X-GEMINI-SIGNATURE = hex(HMAC_SHA384(base64(json payload), key=api_secret))
    b64, sig = c.gemini_sign({"request": "/v1/order/status", "nonce": 123456, "order_id": 18834}, "1234abcd")
    assert b64 == "eyJyZXF1ZXN0IjogIi92MS9vcmRlci9zdGF0dXMiLCAibm9uY2UiOiAxMjM0NTYsICJvcmRlcl9pZCI6IDE4ODM0fQ=="
    assert sig == hmac.new(b"1234abcd", b64.encode(), hashlib.sha384).hexdigest() and len(sig) == 96


@pytest.mark.parametrize("code,want", [("XXBT", "BTC"), ("XBT.M", "BTC"), ("XXMR", "XMR"), ("ETH2.S", "ETH"),
                                       ("ZUSD", "USD"), ("XXDG", "DOGE"), ("TRX", "TRX"), ("USDT", "USDT"),
                                       ("btc", "BTC"), ("GUSD", "USD"), ("XETH", "ETH"), ("ALGO", "ALGO")])
def test_norm_coin(code, want):
    assert c.norm_coin(code) == want


# synthetic crypto tab (UNFORMATTED + the total's formula); same layout as a real tab, made-up wallets and amounts.
# Alphax and Betax play the exchanges that have their own balance-sheet rows.
VALUES = [
    ["Cryptocurrency", "current", "usd value", "percent of total"], ["BTC price", 50000], ["Hodl", 0.5],
    ["Alphax", 0.25], ["Brokerx", 0.1], ["Mobile", 0.001], ["Total BTC", 0.851],
    ["Total BTC value (USD)", 42550.0], [], ["XMR price", 200], ["Privacy wallet", 10], ["Betax", 2.5],
    ["Total XMR", 12.5], ["Total XMR value (USD)", 2500.0], [], ["ETH price", 3000], ["Hodl", 1.5], ["Alphax", 0],
    ["Total ETH", 1.5], ["Total ETH value (USD)", 4500.0], [], ["TRX"], ["price", 0.25], ["Hodl", 100],
    ["Betax", 2000], ["Total", 2100], ["Total value (USD)", 525.0], ["USDT"], ["price", 1], ["Betax", 250], [],
    ["Total", 250], ["Total value (USD)", 250], [], [], ["SOL price", 100], ["Hodl", 0.5],
    ["Mobile wallet (old)", 0.25], ["Total SOL", 0.75], ["Total SOL value (USD)", 75.0], [],
    ["BCH price", 400], ["Hodl wallet", 0.2], ["Total BCH", 0.2], ["Total BCH value (USD)", 80.0], [],
    ["LTC price", 80], ["Hodl wallet", 2], ["Total LTC", 2], ["Total LTC value (USD)", 160], [],
    ["ALGO price", 0.2], ["Hodl", 100], ["Total ALGO", 100], ["Total ALGO value (USD)", 20.0], [],
    ["DOGE price", 0.1], ["Hodl", 1000], ["Alphax", 0], ["Total DOGE", 1000], ["Total DOGE value (USD)", 100.0],
    [], ["Total cryptocurrency (USD)", 49905.0],
]
FORMULAS = [[]] * 62 + [["Total cryptocurrency (USD)", "=B20+B8+B14+B50+B40+B55+B61"]]


def test_parse_sheet_reproduces_total():
    s = c.parse_sheet(VALUES, FORMULAS)
    assert sorted(s["counted"]) == ["ALGO", "BTC", "DOGE", "ETH", "LTC", "SOL", "XMR"]
    assert s["coins"]["TRX"]["wallets"] == {"Hodl": 100, "Betax": 2000}
    assert s["coins"]["SOL"]["wallets"] == {"Hodl": 0.5, "Mobile": 0.25}
    assert s["coins"]["USDT"]["price"] == 1
    assert abs(c.sheet_reproduction(s) - 49905.0) < 1e-6


def test_combine_precedence_and_exchange_rows():
    s = c.parse_sheet(VALUES, FORMULAS)
    px = {k: (d["price"], "sheet") for k, d in s["coins"].items()} | {"USD": (1.0, "par")}
    # all-sheet: counts everything the sheet counts + BCH and Hodl TRX; Betax TRX/USDT left to the "Betax" row
    base = c.combine(s, [], px)
    extra = 100 * 0.25 + 0.2 * 400
    assert abs(base["total"] - (49905.0 + extra)) < 0.05
    assert not [r for r in base["rows"] if r["wallet"] == "Betax" and r["coin"] in ("TRX", "USDT") and r["counted"]]
    live = [
        {"wallet": "Brokerx", "source": "simplefin", "coins": None, "qty": {"BTC": 0.2, "USD": 0.36, "ETH": 0.0}},
        {"wallet": "Hodl", "source": "onchain", "coins": {"BTC"}, "qty": {"BTC": 0.5}},
        {"wallet": "Hodl", "source": "onchain", "coins": {"BTC"}, "qty": {"BTC": 0.1}},
        {"wallet": "Hodl", "source": "onchain", "coins": {"ETH", "USDT", "USDC"},
         "qty": {"ETH": 2.0, "USDT": 10.0, "USDC": 0.0}},
        {"wallet": "Betax", "source": "exchange-api", "coins": None, "qty": {"XMR": 5.0, "USD": 50.0}},
    ]
    px |= {"USDC": (1.0, "x")}
    r = {(x["wallet"], x["coin"]): x for x in c.combine(s, live, px)["rows"]}
    assert r[("Brokerx", "BTC")]["qty"] == 0.2 and r[("Brokerx", "BTC")]["qty_source"] == "simplefin"
    assert r[("Brokerx", "USD")]["counted"]
    assert r[("Hodl", "BTC")]["qty"] == 0.6 and r[("Hodl", "BTC")]["qty_source"] == "onchain"
    assert r[("Hodl", "ETH")]["qty"] == 2.0 and r[("Hodl", "USDT")]["counted"]
    assert r[("Hodl", "LTC")]["qty_source"] == "sheet"
    assert r[("Betax", "XMR")]["qty"] == 5.0 and r[("Betax", "XMR")]["counted"]
    assert r[("Betax", "TRX")]["qty"] == 0 and r[("Betax", "TRX")]["qty_source"] == "exchange-api"
    assert not r[("Betax", "USD")]["counted"]
    assert r[("Alphax", "BTC")]["qty_source"] == "sheet"


def test_config_template_created_0600(tmp_path):
    p = tmp_path / "sub" / "crypto_wallets.json"
    cfg = c.load_config(p)
    assert cfg["btc"] == [] and (p.stat().st_mode & 0o777) == 0o600


def test_xpub_exports_parse(tmp_path):
    (tmp_path / "bitcoin.txt").write_text(f"Bitcoin (BTC)\nxpub: {ZPUB}\nbad: zpub{'1' * 107}\n")
    (tmp_path / "dupe.txt").write_text(ZPUB)
    assert c.export_entries(tmp_path, "Hodl") == [{"wallet": "Hodl", "xpub": ZPUB, "_from": "xpub-exports"}]


def test_live_wallet_names_normalized_like_sheet():
    s = c.parse_sheet(VALUES, FORMULAS)
    px = {k: (d["price"], "sheet") for k, d in s["coins"].items()}
    live = [{"wallet": "Hodl wallet", "source": "onchain", "coins": {"BTC"}, "qty": {"BTC": 0.5}},
            {"wallet": "betax pro", "source": "exchange-api", "coins": None, "qty": {"TRX": 10.0}}]
    res = c.combine(s, live, px)
    btc = [r for r in res["rows"] if r["coin"] == "BTC" and r["wallet"].startswith("Hodl")]
    assert len(btc) == 1 and btc[0]["qty"] == 0.5  # no double count with the sheet's "Hodl" row
    assert [r for r in res["rows"] if r["wallet"] == "Betax" and r["coin"] == "TRX"][0]["counted"]  # read by API
    assert res["unmatched"] == []


def test_failed_chain_falls_back_to_sheet(monkeypatch, tmp_path):
    monkeypatch.setattr(c, "XPUB_EXPORT_DIR", tmp_path)
    good = c.xpub_addresses(ZPUB, 0, 0, 1)[0]

    def lookup(a):
        if a == "bc1qbad":
            raise RuntimeError("HTTP 429")
        return (5000, 1) if a == good else (0, 0)

    cfg = {"btc": [{"wallet": "Hodl", "xpub": ZPUB, "gap": 2}, {"wallet": "Hodl", "address": "bc1qbad"},
                   {"wallet": "Mobile", "xpub": ZPUB, "gap": 2}]}
    out, warns = c.onchain_sources(cfg, btc_lookup=lookup)
    assert [e["wallet"] for e in out] == ["Mobile"] and out[0]["qty"]["BTC"] == 5000 / 1e8
    assert any("Hodl: lookup failed" in w for w in warns)


def test_total_formula_ranges():
    f = [[]] * 62 + [["Total cryptocurrency (USD)", "=SUM($B$8,B14:B20)+B61"]]
    assert sorted(c.parse_sheet(VALUES, f)["counted"]) == ["BTC", "DOGE", "ETH", "XMR"]


def test_exchange_rows_counted_per_wallet_coin_and_unpriced_not_fatal():
    s = c.parse_sheet(VALUES, FORMULAS)
    px = {k: (d["price"], "sheet") for k, d in s["coins"].items()}
    live = [{"wallet": "Betax", "source": "exchange-api", "coins": None,
             "qty": {"XMR": 1.0, "BTC": 0.1, "XXLM": 50.0}}]
    res = c.combine(s, live, px)
    r = {(x["wallet"], x["coin"]): x for x in res["rows"]}
    assert r[("Betax", "XMR")]["counted"] and r[("Betax", "BTC")]["counted"]  # read by API: every priced coin
    assert not r[("Betax", "XXLM")]["counted"] and res["warnings"] == ["no price for Betax XXLM, not counted"]


def test_ignored_coin_has_no_row_no_warning_and_is_not_counted(monkeypatch):
    s = c.parse_sheet(VALUES, FORMULAS)
    px = {k: (d["price"], "sheet") for k, d in s["coins"].items()}
    live = [{"wallet": "Betax", "source": "exchange-api", "coins": None,
             "qty": {"XMR": 1.0, "BTC": 0.1, "XXLM": 50.0}}]
    before = c.combine(s, live, px)
    assert before["warnings"] == ["no price for Betax XXLM, not counted"]
    monkeypatch.setattr(c, "IGNORE_COINS", {"XXLM"})
    after = c.combine(s, live, px)
    assert after["warnings"] == [] and not [r for r in after["rows"] if r["coin"] == "XXLM"]
    assert after["total"] == before["total"] and after["by_coin"] == before["by_coin"]
    assert [r for r in after["rows"] if r["coin"] != "XXLM"] == [r for r in before["rows"] if r["coin"] != "XXLM"]


def test_ignored_coin_is_left_out_even_when_priced_and_on_the_sheet(monkeypatch):
    s = c.parse_sheet(VALUES, FORMULAS)
    px = {k: (d["price"], "sheet") for k, d in s["coins"].items()}
    before = c.combine(s, [], px)
    ltc = sum(r["value"] for r in before["rows"] if r["coin"] == "LTC" and r["counted"])
    assert ltc > 0
    monkeypatch.setattr(c, "IGNORE_COINS", {"LTC"})
    after = c.combine(s, [], px)
    assert not [r for r in after["rows"] if r["coin"] == "LTC"] and "LTC" not in after["by_coin"]
    assert abs(after["total"] - (before["total"] - ltc)) < 0.01


def test_wallet_holding_only_ignored_coins_is_not_reported_unmatched(monkeypatch):
    s = c.parse_sheet(VALUES, FORMULAS)
    px = {k: (d["price"], "sheet") for k, d in s["coins"].items()}
    live = [{"wallet": "Gammax", "source": "simplefin", "coins": None, "qty": {"XXLM": 3.0}}]
    assert c.combine(s, live, px)["unmatched"] == ["Gammax"]
    monkeypatch.setattr(c, "IGNORE_COINS", {"XXLM"})
    res = c.combine(s, live, px)
    assert res["unmatched"] == [] and res["rows"] == c.combine(s, [], px)["rows"] and res["warnings"] == []


def test_ignore_coins_read_from_personal_json_any_case_or_exchange_code(monkeypatch):
    monkeypatch.setattr(c, "IGNORE_COINS", None)
    monkeypatch.setattr(c, "_crypto_cfg", lambda: {"ignore_coins": ["xxlm", " Dustcoin ", "XBT"]})
    assert c.ignore_coins() == {"XXLM", "DUSTCOIN", "BTC"}
    monkeypatch.setattr(c, "_crypto_cfg", lambda: {})
    assert c.ignore_coins() == set()


def test_fetch_asks_no_price_for_an_ignored_coin_and_names_it_in_the_detail(monkeypatch):
    monkeypatch.setattr(c, "_sheet", lambda rng, render="UNFORMATTED_VALUE": FORMULAS if render == "FORMULA" else VALUES)
    monkeypatch.setattr(c, "load_config", lambda: {})
    monkeypatch.setattr(c, "onchain_sources", lambda cfg: ([], []))
    monkeypatch.setattr(c, "exchange_sources", lambda cfg: (
        [{"wallet": "Betax", "source": "exchange-api", "coins": None, "qty": {"XMR": 1.0, "XXLM": 50.0}}], []))
    monkeypatch.setattr(c, "simplefin_sources", lambda: [])
    asked = []

    def fake_prices(coins, sheet_px):
        asked.append(set(coins))
        return {k: (v, "sheet") for k, v in sheet_px.items() if k in coins} | {"USD": (1.0, "par")}, []

    monkeypatch.setattr(c, "prices", fake_prices)
    before = c.fetch()[0]
    assert "XXLM" in asked[0] and before["detail"]["warnings"] == ["no price for Betax XXLM, not counted"]
    assert before["detail"]["ignored_coins"] == []
    monkeypatch.setattr(c, "IGNORE_COINS", {"XXLM", "NOTHELD"})
    after = c.fetch()[0]
    assert "XXLM" not in asked[1] and after["detail"]["warnings"] == []
    assert after["detail"]["ignored_coins"] == ["XXLM"]  # only the ignored coins that were actually there
    assert after["value"] == before["value"]
    assert not [r for r in after["detail"]["holdings"] if r["coin"] == "XXLM"]


def test_xpub_with_no_used_addresses_is_a_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(c, "XPUB_EXPORT_DIR", tmp_path)
    seen = []
    out, warns = c.onchain_sources({"btc": [{"wallet": "Hodl", "xpub": XPUB, "gap": 2}]},
                                   btc_lookup=lambda a: seen.append(a[0]) or (0, 0))
    assert out == [] and any("no used addresses" in w for w in warns)
    assert {"1", "b", "3"} <= set(seen)  # plain xpub: legacy first, then segwit retries


def test_xpub_export_dedup_by_key(monkeypatch, tmp_path):
    # same account given as zpub in config and re-encoded as xpub in an export -> scanned once
    raw = c.b58check_decode(ZPUB)
    as_xpub = c.b58check_encode(bytes.fromhex("0488B21E") + raw[4:])
    (tmp_path / "btc.txt").write_text(as_xpub)
    monkeypatch.setattr(c, "XPUB_EXPORT_DIR", tmp_path)
    good = c.xpub_addresses(ZPUB, 0, 0, 1)[0]
    out, _ = c.onchain_sources({"btc": [{"wallet": "Hodl", "xpub": ZPUB, "gap": 1}]},
                               btc_lookup=lambda a: (100, 1) if a == good else (0, 0))
    assert len(out) == 1 and out[0]["qty"]["BTC"] == 100 / 1e8


def test_exchange_read_by_api_counts_all_coins_and_its_cash_is_its_own_row():
    s = c.parse_sheet(VALUES, FORMULAS)
    px = {k: (d["price"], "sheet") for k, d in s["coins"].items()} | {"USD": (1.0, "par"), "TRX": (0.3, "sheet")}
    live = [{"wallet": "Betax", "source": "exchange-api", "coins": None,
             "qty": {"XMR": 1.0, "BTC": 0.1, "TRX": 100.0, "USD": 713.0}}]
    res = c.combine(s, live, px)
    r = {(x["wallet"], x["coin"]): x for x in res["rows"]}
    assert r[("Betax", "BTC")]["counted"] and r[("Betax", "TRX")]["counted"] and not r[("Betax", "USD")]["counted"]
    assert res["exchange_cash"] == {"Betax": 713.0}


def test_gemini_advanced_deposit_counts_as_cash(monkeypatch):
    rows = [{"currency": "USD", "amount": "-250.00", "available": "1750.00"},
            {"currency": "BTC", "amount": "0.5", "available": "0.5"}]
    monkeypatch.setattr(c, "_req", lambda *a, **k: rows)
    qty, _ = c.gemini_balances("account-x", "secret")
    assert qty == {"USD": 1750.0, "BTC": 0.5}


def test_coinbase_jwt_signs_with_ed25519_and_ecdsa_keys():
    import base64, json
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    ed = Ed25519PrivateKey.generate()
    raw = ed.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    ed_key = base64.b64encode(raw + ed.public_key().public_bytes(serialization.Encoding.Raw,
                                                                    serialization.PublicFormat.Raw)).decode()
    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()).decode()
    for key, alg in ((ed_key, "EdDSA"), (pem, "ES256")):
        tok = c.coinbase_jwt("organizations/x/apiKeys/y", key, "GET", "/api/v3/brokerage/accounts")
        h, p, sig = tok.split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)
        assert json.loads(base64.urlsafe_b64decode(pad(h)))["alg"] == alg
        assert json.loads(base64.urlsafe_b64decode(pad(p)))["uri"] == "GET api.coinbase.com/api/v3/brokerage/accounts"
        assert len(base64.urlsafe_b64decode(pad(sig))) == 64


def test_coinbase_balances_sum_available_and_hold(monkeypatch):
    monkeypatch.setattr(c, "coinbase_jwt", lambda *a: "t")
    monkeypatch.setattr(c, "_req", lambda *a, **k: {"accounts": [
        {"currency": "BTC", "available_balance": {"value": "0.1"}, "hold": {"value": "0.02"}},
        {"currency": "ETH2", "available_balance": {"value": "0"}, "hold": {"value": "0"}},
        {"currency": "USD", "available_balance": {"value": "5.5"}}]})
    qty, _ = c.coinbase_balances("n", "k")
    assert qty == {"BTC": pytest.approx(0.12), "USD": 5.5}


def test_coinbase_balances_follow_has_next_past_the_first_page(monkeypatch):
    pages = {"": {"accounts": [{"currency": "BTC", "available_balance": {"value": "0.1"}}],
                  "has_next": True, "cursor": "p2"},
             "p2": {"accounts": [{"currency": "SOL", "available_balance": {"value": "3"}},
                                 {"currency": "BTC", "available_balance": {"value": "0.2"}}],
                    "has_next": False, "cursor": ""}}
    urls = []
    monkeypatch.setattr(c, "coinbase_jwt", lambda *a: "t")
    monkeypatch.setattr(c, "_req", lambda url, **k: (urls.append(url), pages[url.partition("&cursor=")[2]])[1])
    qty, raw = c.coinbase_balances("n", "k")
    assert qty == {"BTC": pytest.approx(0.3), "SOL": 3.0} and raw["BTC"] == pytest.approx(0.3)
    assert len(urls) == 2 and urls[1].endswith("limit=250&cursor=p2")


def test_empty_key_next_to_key_with_history_is_a_note(monkeypatch, tmp_path):
    # wallets export several accounts; an unused one must not fail the wallet that has a used one
    monkeypatch.setattr(c, "XPUB_EXPORT_DIR", tmp_path)
    good = c.xpub_addresses(ZPUB, 0, 0, 1)[0]
    cfg = {"btc": [{"wallet": "Hodl", "xpub": YPUB, "gap": 2}, {"wallet": "Hodl", "xpub": ZPUB, "gap": 2}]}
    out, warns = c.onchain_sources(cfg, btc_lookup=lambda a: (7000, 2) if a == good else (0, 0))
    assert warns == []
    assert sum(e["qty"]["BTC"] for e in out if e["wallet"] == "Hodl") == 7000 / 1e8
    assert any("no used addresses" in e["note"] and "ignored" in e["note"] for e in out)


def test_all_keys_of_a_wallet_empty_falls_back_to_sheet(monkeypatch, tmp_path):
    monkeypatch.setattr(c, "XPUB_EXPORT_DIR", tmp_path)
    good = c.xpub_addresses(ZPUB, 0, 0, 1)[0]
    cfg = {"btc": [{"wallet": "Hodl", "xpub": YPUB, "gap": 1}, {"wallet": "Hodl", "address": "bc1qnever"},
                   {"wallet": "Mobile", "xpub": ZPUB, "gap": 1}]}  # history in another wallet doesn't count
    out, warns = c.onchain_sources(cfg, btc_lookup=lambda a: (100, 1) if a == good else (0, 0))
    assert [e["wallet"] for e in out] == ["Mobile"]
    assert any("Hodl #1: no used addresses" in w for w in warns) and any("Hodl: lookup failed" in w for w in warns)


def test_xpub_exports_skip_other_coins(tmp_path):
    for name in ("w_0-dogecoin-xpub.txt", "w_0-litecoin-xpub.txt", "w_0-bcash-xpub.txt", "bitcoin-cash.txt",
                 "keys_ltc.txt"):
        (tmp_path / name).write_text(YPUB)
    (tmp_path / "w_0-bitcoin-xpub.txt").write_text(ZPUB)
    assert [e["xpub"] for e in c.export_entries(tmp_path, "Hodl")] == [ZPUB]


TRX_A, SOL_A, ALGO_A, ETH_A = "T" + "A" * 33, "So1" + "b" * 40, "A" * 58, "0x" + "ab" * 20


def test_address_exports_read_own_addresses_by_asset(tmp_path):
    hdr = "ADDRESS,PATH,BALANCE\n"
    files = {"w_0-tronmainnet-addresses-2026-01-01_00-00-00.csv": f"{TRX_A},m/0/0,1.5",
             "w_0-tetherusd_tron-addresses-2026-01-01_00-00-00.csv": f"{TRX_A},m/0/0,9",  # same address: once
             "w_0-solana-addresses-2026-01-01_00-00-00.csv": f"{SOL_A},m/0/0,0.1\nnot-an-address,m/0/1,5",
             "w_0-algorand-addresses-2026-01-01_00-00-00.csv": f"{ALGO_A},m/0/0,3",
             "w_0-tetherusd-addresses-2026-01-01_00-00-00.csv": f"{ETH_A},m/0/0,0",
             "w_0-usdt_bsc_ddedf0f8-addresses-2026-01-01_00-00-00.csv": f"{ETH_A},m/0/0,0",   # no BSC reader
             "w_0-bitcoin-addresses-2026-01-01_00-00-00.csv": "bc1qxyz,m/0/0,1",              # the xpub covers it
             "w_0-solana-addresses-broken.csv": "\x00garbage"}
    for name, body in files.items():
        (tmp_path / name).write_text(hdr + body)
    (tmp_path / "transactions.csv").write_text(hdr + f"{TRX_A},x,1")  # not an address export
    got = c.export_address_entries(tmp_path, "Hodl")
    assert {k: [e["address"] for e in v] for k, v in got.items()} == \
        {"trx": [TRX_A], "sol": [SOL_A], "algo": [ALGO_A], "eth": [ETH_A]}
    assert all(e["wallet"] == "Hodl" for v in got.values() for e in v)


def test_address_exports_merge_with_config_without_double_count(monkeypatch, tmp_path):
    (tmp_path / "w_0-tronmainnet-addresses-x.csv").write_text(f"ADDRESS,PATH,BALANCE\n{TRX_A},m/0/0,1")
    monkeypatch.setattr(c, "XPUB_EXPORT_DIR", tmp_path)
    monkeypatch.setattr(c, "_crypto_cfg", lambda: {"xpub_export_wallet": "Hodl"})
    monkeypatch.setattr(c, "trx_balances", lambda a: {"TRX": 2.0, "USDT": 300.0})
    monkeypatch.setattr(c, "algo_balances", lambda a: {"ALGO": 4.0})
    out, warns = c.onchain_sources({"trx": [{"wallet": "Hodl", "address": TRX_A}],
                                    "algo": [{"wallet": "Hodl", "address": ALGO_A}]}, btc_lookup=lambda a: (0, 0))
    assert warns == [] and [(e["chain"], e["qty"]) for e in out] == \
        [("trx", {"TRX": 2.0, "USDT": 300.0}), ("algo", {"ALGO": 4.0})]


def test_trx_balances_count_trc20_usdt(monkeypatch):
    monkeypatch.setattr(c, "_req", lambda *a, **k: {"data": [{"balance": 12_500_000, "trc20": [
        {c.TRC20["USDT"][0]: "42000001"}, {"TOtherToken111111111111111111111": "5"}]}]})
    assert c.trx_balances(TRX_A) == {"TRX": 12.5, "USDT": 42.000001}


def test_algo_balances(monkeypatch):
    monkeypatch.setattr(c, "_req", lambda url, *a, **k: {"amount": 3_250_000} if ALGO_A in url else {})
    assert c.algo_balances(ALGO_A) == {"ALGO": 3.25}
    with pytest.raises(ValueError):
        c.algo_balances("bad")


def test_xmr_balance_reads_wallet_cli_output(tmp_path):
    w = tmp_path / "view"
    w.write_bytes(b"x")
    entry = {"cli": "/bin/true", "view_wallet": str(w)}
    out = lambda text: lambda argv, **k: types.SimpleNamespace(stdout=text, returncode=0)
    seen = []
    run = lambda argv, **k: seen.append(argv) or types.SimpleNamespace(
        stdout="Opened wallet: 4abc\nBalance: 12.345600000000, unlocked balance: 12.000000000000\n", returncode=0)
    assert c.xmr_balance(entry, run=run) == {"XMR": 12.3456}
    assert seen[0][-1] == "balance" and str(w) in seen[0]
    with pytest.raises(ValueError):
        c.xmr_balance(entry, run=out("Error: wallet failed to connect to daemon\n"))
    with pytest.raises(ValueError):
        c.xmr_balance({"cli": "/bin/true", "view_wallet": str(tmp_path / "missing")}, run=run)


def test_failed_xmr_wallet_keeps_sheet_quantity(monkeypatch, tmp_path):
    monkeypatch.setattr(c, "XPUB_EXPORT_DIR", tmp_path)
    out, warns = c.onchain_sources({"xmr": [{"wallet": "Hodl", "cli": "/bin/true", "view_wallet": str(tmp_path / "nope")}]},
                                   btc_lookup=lambda a: (0, 0))
    assert out == [] and any("XMR Hodl" in w and "sheet quantity" in w for w in warns)
