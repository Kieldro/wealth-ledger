"""The multi-user hub: sign-up, sign-in, CSRF, the daily sign-up cap, and that no user can reach another's dashboard.
Runs the hub in this process and real dashboards (dashboard/server.py --behind-hub) in child processes, on synthetic
accounts in temp folders."""
import http.client
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlencode

import pytest

from hub import server as hub

PW = "correct horse battery"


class Client:
    """A browser stand-in: keeps cookies, sends Origin on POST like a browser does."""

    def __init__(self, port: int):
        self.port, self.cookies = port, {}

    def req(self, method: str, path: str, form: dict | None = None, headers: dict | None = None, origin=True):
        h = {"Accept": "text/html"} if method == "GET" else {}
        if method == "POST" and origin:
            h["Origin"] = f"http://127.0.0.1:{self.port}"
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        body = None
        if form is not None:
            body = urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read().decode("utf-8", "replace")
        for v in r.headers.get_all("Set-Cookie") or []:
            k, _, rest = v.partition("=")
            val = rest.split(";")[0]
            if "Max-Age=0" in v:
                self.cookies.pop(k, None)
            else:
                self.cookies[k] = val
        c.close()
        return r.status, r.headers, data

    def csrf(self, path: str) -> str:
        _, _, page = self.req("GET", path)
        return re.search(r'name="csrf" value="([^"]+)"', page).group(1)

    def signup(self, username: str, password: str = PW):
        return self.req("POST", "/signup", {"csrf": self.csrf("/signup"), "username": username, "password": password,
                                            "password2": password})

    def login(self, username: str, password: str = PW):
        return self.req("POST", "/login", {"csrf": self.csrf("/login"), "username": username, "password": password})


@pytest.fixture
def site(tmp_path, monkeypatch):
    run = tempfile.mkdtemp(prefix="wlp")  # short: a unix socket path is at most 107 bytes
    monkeypatch.setattr(hub, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1})  # fast hashes for the tests
    cfg = hub.Config({"WLP_STATE_DIR": str(tmp_path / "state"), "WLP_RUN_DIR": run, "WLP_PORT": "0",
                      "WLP_SIGNUPS_PER_DAY": "4", "WLP_OPERATOR": "Example Operator", "WLP_CREDIT": "Built by Example",
                      "WEALTH_LEDGER_LIVE_MARKETS": "off"})
    httpd = hub.make_server(cfg)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield hub.HUB, httpd.server_address[1]
    httpd.shutdown()
    hub.HUB.stop_all()
    shutil.rmtree(run, ignore_errors=True)


def uid_of(h, username: str) -> str:
    return h.sql("SELECT id FROM users WHERE username = ?", (username,))[0][0]


def test_behind_hub_is_off_by_default():
    from dashboard import server
    assert server.BEHIND_HUB is False
    src = Path(server.__file__).read_text()
    # only the command-line flag turns it on: no environment variable or config key does
    assert src.count("BEHIND_HUB = True") == 1 and re.search(r"if a\.behind_hub:\n\s+BEHIND_HUB = True", src)


def test_behind_hub_refuses_an_open_socket_folder(tmp_path):
    folder = tmp_path / "open"
    folder.mkdir(mode=0o755)
    os.chmod(folder, 0o755)
    env = {**os.environ, "WEALTH_LEDGER_CONFIG_DIR": str(tmp_path), "WEALTH_LEDGER_PERSONAL": str(tmp_path / "none.json"),
           "WEALTH_LEDGER_DB": str(tmp_path / "t.db"), "HOME": str(tmp_path)}
    r = subprocess.run([sys.executable, hub.DASHBOARD, "--behind-hub", str(folder / "s.sock")], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "0700" in r.stderr and not (folder / "s.sock").exists()


def test_signup_signin_signout(site):
    h, port = site
    c = Client(port)
    status, _, page = c.req("GET", "/")
    assert status == 200 and "Create an account" in page  # signed out: the landing page
    status, headers, _ = c.signup("alice")
    assert status == 303 and "wlp_session" in c.cookies
    cookie = [v for v in headers.get_all("Set-Cookie") if v.startswith("wlp_session=")][0]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    status, _, page = c.req("GET", "/")  # her own dashboard, through the hub
    assert status == 200 and 'id="connect"' in page and 'href="/account"' in page and "Built by Example" in page
    status, _, body = c.req("GET", "/api/summary")
    assert status == 200 and '"needed": true' in body  # the connect card shows: nothing linked yet
    assert c.req("POST", "/logout")[0] == 303 and "wlp_session" not in c.cookies
    assert c.req("GET", "/api/summary")[0] == 401
    assert c.login("alice", "wrong password 123")[0] == 401
    assert c.login("alice")[0] == 303
    assert c.req("GET", "/api/summary")[0] == 200


def test_signup_rules(site):
    _, port = site
    c = Client(port)
    assert c.signup("al")[0] == 400  # username too short
    assert c.signup("bob", "short")[0] == 400
    assert c.req("POST", "/signup", {"csrf": c.csrf("/signup"), "username": "bob", "password": PW,
                                     "password2": PW + "x"})[0] == 400
    assert c.signup("bob")[0] == 303
    assert Client(port).signup("BOB")[0] == 409  # taken (names are case-insensitive)


def test_csrf(site):
    _, port = site
    c = Client(port)
    tok = c.csrf("/signup")
    form = {"csrf": tok, "username": "carol", "password": PW, "password2": PW}
    assert c.req("POST", "/signup", {**form, "csrf": "x" * 43})[0] == 403  # wrong token
    assert c.req("POST", "/signup", form, origin=False)[0] == 403  # no Origin, no Sec-Fetch-Site
    assert c.req("POST", "/signup", form, headers={"Origin": "https://evil.example"})[0] == 403
    assert c.req("POST", "/signup", form, headers={"Sec-Fetch-Site": "cross-site"}, origin=False)[0] == 403
    assert c.req("POST", "/signup", form)[0] == 303
    # forwarded POSTs need a same-origin request too
    assert c.req("POST", "/api/sync", {}, origin=False)[0] == 403
    assert c.req("POST", "/api/sync", {}, headers={"Origin": "https://evil.example"})[0] == 403
    assert c.req("POST", "/api/sync", {})[0] == 409  # reaches her dashboard: nothing linked yet
    # the account page's form has a token tied to the session
    status, _, _ = c.req("POST", "/account/delete", {"csrf": "nope", "password": PW, "confirm": "DELETE"})
    assert status == 403


def test_signups_per_ip(site):
    _, port = site
    for i in range(hub.SIGNUP_OK):
        assert Client(port).signup(f"pat{i}")[0] == 303
    assert Client(port).signup("pat9")[0] == 429
    # behind the tunnel each visitor is told apart by Cloudflare's header (trusted from loopback only)
    c = Client(port)
    tok = c.csrf("/signup")
    form = {"csrf": tok, "username": "quinn", "password": PW, "password2": PW}
    assert c.req("POST", "/signup", form, headers={"Cf-Connecting-IP": "203.0.113.7"})[0] == 303


def test_daily_signup_cap(site):
    h, port = site
    h.signup_ok.limit = 100  # all from one address here
    for i in range(4):
        assert Client(port).signup(f"user{i}")[0] == 303
    status, _, page = Client(port).signup("user4")
    assert status == 503 and "Full for today" in page
    h.delete_user(uid_of(h, "user0"))  # deleting doesn't free a place today
    assert Client(port).signup("user5")[0] == 503


def test_signin_rate_limit(site):
    _, port = site
    c = Client(port)
    c.signup("dave")
    c.req("POST", "/logout")
    for _ in range(hub.LOGIN_FAILS):
        assert c.login("dave", "not the password")[0] == 401
    assert c.login("dave")[0] == 429  # even the right password, until the window passes


def test_users_never_reach_each_other(site):
    h, port = site
    a, b = Client(port), Client(port)
    a.signup("erin")
    b.signup("frank")
    ua, ub = uid_of(h, "erin"), uid_of(h, "frank")
    for uid, mark in ((ua, "MARK-ERIN"), (ub, "MARK-FRANK")):
        Path(h.user_env(uid)["WEALTH_LEDGER_STATUS"]).write_text(f"last run 2026-01-01T00:00:00+00:00 rc=0\n{mark}\n")
    assert "MARK-ERIN" in a.req("GET", "/api/sync")[2]
    assert "MARK-FRANK" in b.req("GET", "/api/sync")[2]
    tricks = ["/api/sync", f"/api/sync?user={ub}", "/../api/sync", f"/users/{ub}/cache/status",
              f"/../users/{ub}/cache/status", f"/%2e%2e/users/{ub}/cache/status", f"/icons/../../{ub}.png",
              "//127.0.0.1/api/sync", f"http://127.0.0.1:{port}/api/sync", "/api/last", "/api/summary"]
    for path in tricks:
        for c, other in ((a, "MARK-FRANK"), (b, "MARK-ERIN")):
            assert other not in c.req("GET", path)[2], path
    # a session belongs to one user: another user's id in a header or cookie changes nothing
    status, _, body = a.req("GET", "/api/sync", headers={"X-User": ub, "Cookie": f"wlp_session={a.cookies['wlp_session']}; uid={ub}"})
    assert "MARK-ERIN" in body and "MARK-FRANK" not in body
    # every user's folders and sockets are closed to other accounts
    for uid in (ua, ub):
        for d in (h.udir(uid), h.sockdir(uid), h.cfg.run, h.cfg.state):
            assert stat.S_IMODE(os.stat(d).st_mode) == 0o700, d
        assert stat.S_IMODE(os.stat(h.sock(uid)).st_mode) == 0o600
        env = h.user_env(uid)
        for k, v in env.items():
            if k.startswith("WEALTH_LEDGER_") and k not in ("WEALTH_LEDGER_ROOT", "WEALTH_LEDGER_PYTHON") and "/" in v:
                assert v.startswith(h.udir(uid) + "/"), k
        assert env["HOME"] == h.udir(uid)
    # each dashboard process runs with its own user's paths
    pa, pb = h.procs[ua], h.procs[ub]
    ea = Path(f"/proc/{pa.pid}/environ").read_bytes().split(b"\0")
    assert f"WEALTH_LEDGER_DB={h.udir(ua)}/data/txns.db".encode() in ea
    assert not any(h.udir(ub).encode() in e for e in ea)
    # straight to a socket, an instance answers without a session: hence the 0700 folders above
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(h.sock(ua))


def test_delete_account_wipes_everything(site):
    h, port = site
    c = Client(port)
    c.signup("gina")
    uid = uid_of(h, "gina")
    c.req("GET", "/")  # starts her dashboard
    Path(h.user_env(uid)["WEALTH_LEDGER_ACCESS"]).write_text("https://u:p@example.invalid/simplefin\n")
    pid = h.procs[uid].pid
    tok = re.search(r'name="csrf" value="([^"]+)"', c.req("GET", "/account")[2]).group(1)
    assert c.req("POST", "/account/delete", {"csrf": tok, "password": "wrong password!", "confirm": "DELETE"})[0] == 401
    assert c.req("POST", "/account/delete", {"csrf": tok, "password": PW, "confirm": "nope"})[0] == 400
    status, _, page = c.req("POST", "/account/delete", {"csrf": tok, "password": PW, "confirm": "DELETE"})
    assert status == 200 and "revoke" in page
    assert not os.path.exists(h.udir(uid)) and not os.path.exists(h.sockdir(uid))
    assert not h.sql("SELECT 1 FROM users WHERE id = ?", (uid,)) and not h.sql("SELECT 1 FROM sessions WHERE user_id = ?", (uid,))
    assert not os.path.exists(f"/proc/{pid}") or "zombie" in Path(f"/proc/{pid}/status").read_text()
    assert c.req("GET", "/api/summary")[0] == 401
    assert Client(port).login("gina")[0] == 401


def test_daily_sync_spread_and_due(site, monkeypatch):
    h, port = site
    for name in ("hana", "ivan"):
        Client(port).signup(name)
    ids = [uid_of(h, n) for n in ("hana", "ivan")]
    from datetime import datetime
    day = datetime(2026, 3, 4).astimezone()
    for uid in ids:
        slot = h.sync_slot(uid, day)
        assert day.replace(hour=3).timestamp() <= slot < day.replace(hour=6).timestamp()
    Path(h.user_env(ids[0])["WEALTH_LEDGER_ACCESS"]).write_text("https://u:p@example.invalid/simplefin\n")
    h.sql("UPDATE users SET last_auto_sync = 0")
    late = day.replace(hour=7).timestamp()
    assert h.due_syncs(late) == [ids[0]]  # only a linked ledger is synced
    ran = []
    monkeypatch.setattr(hub, "SYNC", "/bin/true")
    for uid in h.due_syncs(late):
        ran.append(h.run_sync(uid))
    assert ran == [0] and h.sql("SELECT last_auto_sync FROM users WHERE id = ?", (ids[0],))[0][0] > late - 86400
