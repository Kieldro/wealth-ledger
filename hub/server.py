#!/usr/bin/env python3
"""Multi-user front for wealth-ledger: anyone may sign up, link their own SimpleFIN Bridge account and see their own
dashboard. SimpleFIN is the only data source (no spreadsheet, Plaid, wallets or email).

  hub/server.py            # listens on $WLP_HOST:$WLP_PORT (default 127.0.0.1:8768); put a TLS tunnel in front

The hub itself serves only the landing page, sign-up, sign-in, sign-out, the account page (delete account) and the
privacy page. Every other request of a signed-in user goes to that user's own dashboard: dashboard/server.py run
with --behind-hub, one process per user, started on first use, listening on a unix socket in a 0700 folder of its own
and pointed by its WEALTH_LEDGER_* variables at that user's folder only (config, database, status, lock, log). Which
dashboard a request reaches depends on the session cookie alone, never on anything in the request's path or
headers, so no user can reach another's. Once a day each linked ledger is synced (bin/wealth-ledger-sync with that
user's variables), one at a time, each user at a fixed time of their own in the sync window.

Settings (environment):
  WLP_STATE_DIR        hub.db and users/<id>/ (default /var/lib/wealth-ledger-public; keep it 0700)
  WLP_RUN_DIR          the dashboards' sockets (default $RUNTIME_DIRECTORY, else <state>/run)
  WLP_HOST, WLP_PORT   where the hub listens (default 127.0.0.1, 8768)
  WLP_SIGNUPS_PER_DAY  new accounts per calendar day, all visitors together (default 20)
  WLP_PUBLIC_HOSTS     comma-separated host names the site is served under (e.g. the tunnel's), accepted as Origin of
                       a POST besides the request's own Host
  WLP_OPERATOR         who runs the site, named on the privacy page (default "the operator of this site")
  WLP_CREDIT           a line under each user's dashboard, e.g. who built it (default none)
  WLP_SYNC_HOUR, WLP_SYNC_SPREAD_H   the daily sync window: from this local hour, spread over this many hours (3, 3)

Nothing is ever notified: problems go to the journal (stderr) and to each user's status and log files.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DASHBOARD = os.path.join(ROOT, "dashboard", "server.py")
SYNC = os.path.join(ROOT, "bin", "wealth-ledger-sync")


def log(msg: str):
    print(msg, file=sys.stderr, flush=True)


class Config:
    def __init__(self, env=os.environ):
        self.state = os.path.abspath(env.get("WLP_STATE_DIR") or "/var/lib/wealth-ledger-public")
        self.run = os.path.abspath(env.get("WLP_RUN_DIR") or env.get("RUNTIME_DIRECTORY") or os.path.join(self.state, "run"))
        self.host = env.get("WLP_HOST") or "127.0.0.1"
        self.port = int(env.get("WLP_PORT") or 8768)
        self.signups_per_day = int(env.get("WLP_SIGNUPS_PER_DAY") or 20)
        self.public_hosts = {h.strip().lower() for h in (env.get("WLP_PUBLIC_HOSTS") or "").split(",") if h.strip()}
        self.operator = (env.get("WLP_OPERATOR") or "").strip() or "the operator of this site"
        self.credit = (env.get("WLP_CREDIT") or "").strip()
        self.sync_hour = int(env.get("WLP_SYNC_HOUR") or 3)
        self.sync_spread_h = max(1, int(env.get("WLP_SYNC_SPREAD_H") or 3))
        self.python = env.get("WLP_PYTHON") or sys.executable
        # handed on to every dashboard and sync as they are (test runs turn live market prices off this way)
        self.passthrough = {k: env[k] for k in ("TZ", "WEALTH_LEDGER_LIVE_MARKETS") if env.get(k)}


# ---------- passwords and sessions ----------
SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}  # 32 MiB per hash
SCRYPT_MAXMEM = 64 * 1024 * 1024
_hashing = threading.BoundedSemaphore(4)  # at most this many hashes at once (memory)
COOKIE, CSRF_COOKIE = "wlp_session", "wlp_csrf"
SESSION_TTL = 30 * 86400
SID_RE = re.compile(r"[A-Za-z0-9_-]{43}")
USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{2,31}")
PW_MIN, PW_MAX = 10, 1024
LOGIN_FAILS, LOGIN_WINDOW = 10, 15 * 60          # failed sign-ins per IP
SIGNUP_TRIES, SIGNUP_WINDOW = 10, 60 * 60        # sign-up attempts per IP
SIGNUP_OK, SIGNUP_OK_WINDOW = 3, 24 * 60 * 60    # accounts created per IP


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _kdf(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    with _hashing:
        return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32)


def _key(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def password_problem(username: str, password: str) -> str:
    """Why this password can't be used, or ""."""
    if len(password) < PW_MIN:
        return f"Use a password of at least {PW_MIN} characters."
    if len(password) > PW_MAX:
        return "That password is too long."
    if password.strip().lower() == username or len(set(password)) < 4:
        return "Pick a less guessable password."
    return ""


class RateLimit:
    """At most `limit` events per `window` seconds per key. Memory is bounded: old keys are dropped."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window, self.lock, self.hits = limit, window, threading.Lock(), {}

    def wait(self, key: str, now: float | None = None) -> int:
        """Seconds until another event is allowed for key (0: now). Doesn't count one."""
        now = time.monotonic() if now is None else now
        with self.lock:
            q = self.hits.get(key)
            while q and q[0] <= now - self.window:
                q.popleft()
            return max(1, math.ceil(q[0] + self.window - now)) if q and len(q) >= self.limit else 0

    def add(self, key: str, now: float | None = None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if len(self.hits) > 10000:
                self.hits = {k: q for k, q in self.hits.items() if q and q[-1] > now - self.window}
            self.hits.setdefault(key, deque()).append(now)


def ip_bucket(ip: str) -> str:
    """Rate-limit key: the address, or its /64 for IPv6 (one host usually owns the whole /64)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    return str(ipaddress.ip_network(f"{a}/64", strict=False)) if a.version == 6 else str(a)


# ---------- users ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, pw TEXT NOT NULL,
                                  created REAL NOT NULL, last_auto_sync REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS signups (ts REAL NOT NULL);  -- kept after an account is deleted: the daily cap counts these
"""


class Hub:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        for d in (cfg.state, os.path.join(cfg.state, "users"), cfg.run):
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
        self.db_lock = threading.Lock()
        self.con = sqlite3.connect(os.path.join(cfg.state, "hub.db"), check_same_thread=False, isolation_level=None)
        self.con.executescript(SCHEMA)
        os.chmod(os.path.join(cfg.state, "hub.db"), 0o600)
        secret_file = os.path.join(cfg.state, "csrf_secret")
        if not os.path.exists(secret_file):
            fd = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32))
        with open(secret_file) as f:
            self.secret = bytes.fromhex(f.read().strip())
        self.login_fails = RateLimit(LOGIN_FAILS, LOGIN_WINDOW)
        self.signup_tries = RateLimit(SIGNUP_TRIES, SIGNUP_WINDOW)
        self.signup_ok = RateLimit(SIGNUP_OK, SIGNUP_OK_WINDOW)
        self.procs: dict[str, subprocess.Popen] = {}
        self.user_locks: dict[str, threading.Lock] = {}
        self.procs_lock = threading.Lock()
        self.stopping = threading.Event()

    def sql(self, q: str, args=()) -> list[tuple]:
        with self.db_lock:
            return self.con.execute(q, args).fetchall()

    # --- paths: everything of a user's is under users/<id>/ (and the socket under run/<id>/); ids are random hex
    def udir(self, uid: str) -> str:
        assert re.fullmatch(r"[0-9a-f]{32}", uid)
        return os.path.join(self.cfg.state, "users", uid)

    def sockdir(self, uid: str) -> str:
        assert re.fullmatch(r"[0-9a-f]{32}", uid)
        return os.path.join(self.cfg.run, uid)

    def user_env(self, uid: str) -> dict[str, str]:
        """The environment of this user's dashboard and syncs: every path of the ledger inside their folder, HOME
        too, so nothing can fall back to a default path of anyone else's."""
        d = self.udir(uid)
        conf, cache = os.path.join(d, "config"), os.path.join(d, "cache")
        return {
            "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": d, "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "WEALTH_LEDGER_ROOT": ROOT, "WEALTH_LEDGER_PYTHON": self.cfg.python,
            "WEALTH_LEDGER_CONFIG_DIR": conf, "WEALTH_LEDGER_PERSONAL": os.path.join(conf, "personal.json"),
            "WEALTH_LEDGER_ACCESS": os.path.join(conf, "simplefin_access_url"),
            "PLAID_CONFIG": os.path.join(conf, "plaid.json"),  # never created: no Plaid here
            "WEALTH_LEDGER_DB": os.path.join(d, "data", "txns.db"),
            "WEALTH_LEDGER_STATUS": os.path.join(cache, "status"),
            "WEALTH_LEDGER_LOCK": os.path.join(cache, "sync.lock"),
            "WEALTH_LEDGER_SYNC_LOG": os.path.join(cache, "sync.log"),
            "WEALTH_LEDGER_EMAIL_STATE": os.path.join(cache, "monthly-email"),
            # SimpleFIN allows about 24 requests a day per token; a sync is 1 (3 at most): the daily sync plus at most
            # 3 from the button, an hour apart
            "WEALTH_LEDGER_SYNC_MIN_GAP_S": "3600", "WEALTH_LEDGER_SYNC_MAX_PER_DAY": "3",
            **self.cfg.passthrough,
        }

    def make_user_dir(self, uid: str):
        d = self.udir(uid)
        for sub in ("", "config", "data", "cache"):
            os.makedirs(os.path.join(d, sub), mode=0o700, exist_ok=True)
        dash = {"web_connect": True, "theme": "graphite"}
        if self.cfg.credit:
            dash["credit"] = self.cfg.credit
        # SimpleFIN only: no sheet_id (so no spreadsheet, valuations or wallets), no monthly_email, no backup
        fd = os.open(os.path.join(d, "config", "personal.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"auto_kind": True, "dashboard": dash}, f, indent=1)

    # --- accounts
    def signups_today(self) -> int:
        midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.sql("SELECT COUNT(*) FROM signups WHERE ts >= ?", (midnight,))[0][0]

    def signup(self, username: str, password: str) -> tuple[str | None, str]:
        """(user id, "") or (None, why not). The caller has checked the form and the rate limits."""
        if self.signups_today() >= self.cfg.signups_per_day:  # cheap check first; checked again under the lock
            return None, "full"
        salt = secrets.token_bytes(16)
        pw = json.dumps({"kdf": "scrypt", **SCRYPT, "salt": _b64e(salt), "hash": _b64e(_kdf(password, salt, **SCRYPT))})
        uid = secrets.token_hex(16)
        with self.db_lock:
            midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            if self.con.execute("SELECT COUNT(*) FROM signups WHERE ts >= ?", (midnight,)).fetchone()[0] \
                    >= self.cfg.signups_per_day:
                return None, "full"
            try:
                now = time.time()
                self.con.execute("INSERT INTO users (id, username, pw, created, last_auto_sync) VALUES (?,?,?,?,?)",
                                 (uid, username, pw, now, now))
            except sqlite3.IntegrityError:
                return None, "That username is taken."
            self.con.execute("INSERT INTO signups (ts) VALUES (?)", (now,))
        try:
            self.make_user_dir(uid)
        except OSError:
            self.sql("DELETE FROM users WHERE id = ?", (uid,))
            raise
        log(f"hub: new account {uid}")
        return uid, ""

    def check_password(self, username: str, password: str) -> str | None:
        """The user id when this username and password match, else None (the same work either way)."""
        rows = self.sql("SELECT id, pw FROM users WHERE username = ?", (username,))
        if not rows:
            _kdf(password, b"\0" * 16, **SCRYPT)
            return None
        uid, pw = rows[0]
        c = json.loads(pw)
        ok = hmac.compare_digest(_kdf(password, _b64d(c["salt"]), c["n"], c["r"], c["p"]), _b64d(c["hash"]))
        return uid if ok else None

    def new_session(self, uid: str) -> str:
        sid = _b64e(secrets.token_bytes(32))
        now = time.time()
        self.sql("DELETE FROM sessions WHERE expires <= ?", (now,))
        self.sql("INSERT INTO sessions (key, user_id, expires) VALUES (?,?,?)", (_key(sid), uid, now + SESSION_TTL))
        return sid

    def session_user(self, sid: str) -> tuple[str, str] | None:
        """(user id, username) of a live session, else None."""
        if not SID_RE.fullmatch(sid or ""):
            return None
        rows = self.sql("SELECT u.id, u.username FROM sessions s JOIN users u ON u.id = s.user_id "
                        "WHERE s.key = ? AND s.expires > ?", (_key(sid), time.time()))
        return rows[0] if rows else None

    def end_session(self, sid: str):
        if SID_RE.fullmatch(sid or ""):
            self.sql("DELETE FROM sessions WHERE key = ?", (_key(sid),))

    def csrf_for(self, sid: str) -> str:
        return _b64e(hmac.new(self.secret, b"csrf." + sid.encode(), hashlib.sha256).digest())

    def delete_user(self, uid: str):
        """Everything of this user's: sessions, account, dashboard, any sync under way, their folder and socket."""
        self.sql("DELETE FROM sessions WHERE user_id = ?", (uid,))
        self.sql("DELETE FROM users WHERE id = ?", (uid,))
        with self.lock_for(uid):
            self.stop_instance(uid)
            self.kill_user_procs(uid)
            shutil.rmtree(self.udir(uid), ignore_errors=True)
            shutil.rmtree(self.sockdir(uid), ignore_errors=True)
            if os.path.exists(self.udir(uid)):  # a sync wrote a file meanwhile: once more
                self.kill_user_procs(uid)
                shutil.rmtree(self.udir(uid), ignore_errors=True)
        log(f"hub: account {uid} deleted")

    # --- dashboards
    def lock_for(self, uid: str) -> threading.Lock:
        with self.procs_lock:
            return self.user_locks.setdefault(uid, threading.Lock())

    def sock(self, uid: str) -> str:
        return os.path.join(self.sockdir(uid), "dash.sock")

    def instance(self, uid: str) -> str:
        """The socket of this user's dashboard, started first if it isn't running."""
        with self.lock_for(uid):
            p = self.procs.get(uid)
            if p and p.poll() is None and os.path.exists(self.sock(uid)):
                return self.sock(uid)
            if p:
                self.stop_instance(uid)
            os.makedirs(self.sockdir(uid), mode=0o700, exist_ok=True)
            os.chmod(self.sockdir(uid), 0o700)
            logf = open(os.path.join(self.udir(uid), "cache", "dashboard.log"), "ab")
            try:
                p = subprocess.Popen([self.cfg.python, DASHBOARD, "--behind-hub", self.sock(uid)],
                                     env=self.user_env(uid), cwd=self.udir(uid), stdin=subprocess.DEVNULL,
                                     stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
            finally:
                logf.close()
            self.procs[uid] = p
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if p.poll() is not None:
                    raise RuntimeError(f"dashboard for {uid} exited rc={p.returncode} at start")
                try:
                    with socket.socket(socket.AF_UNIX) as s:
                        s.connect(self.sock(uid))
                    return self.sock(uid)
                except OSError:
                    time.sleep(0.05)
            raise RuntimeError(f"dashboard for {uid} did not start")

    def stop_instance(self, uid: str):
        p = self.procs.pop(uid, None)
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                p.wait(5)

    def kill_user_procs(self, uid: str):
        """Any process still working on this user's folder (a sync the dashboard started runs in a session of its
        own): found by the config folder in its environment."""
        mark = f"WEALTH_LEDGER_CONFIG_DIR={os.path.join(self.udir(uid), 'config')}".encode()
        for _ in range(3):
            found = False
            for pid in filter(str.isdigit, os.listdir("/proc")):
                if int(pid) == os.getpid():
                    continue
                try:
                    with open(f"/proc/{pid}/environ", "rb") as f:
                        if mark in f.read().split(b"\0"):
                            os.kill(int(pid), signal.SIGKILL)
                            found = True
                except OSError:
                    pass
            if not found:
                return
            time.sleep(0.2)

    def stop_all(self):
        self.stopping.set()
        for uid in list(self.procs):
            self.stop_instance(uid)

    # --- the daily sync
    def sync_slot(self, uid: str, day: datetime) -> float:
        """This user's sync time on that local day: a fixed point in the window, so the syncs are spread out."""
        start = day.replace(hour=self.cfg.sync_hour, minute=0, second=0, microsecond=0).timestamp()
        return start + int(uid[:8], 16) % (self.cfg.sync_spread_h * 3600)

    def due_syncs(self, now: float | None = None) -> list[str]:
        now = now or time.time()
        today = datetime.fromtimestamp(now).astimezone()
        out = []
        for uid, last in self.sql("SELECT id, last_auto_sync FROM users ORDER BY id"):
            slot = self.sync_slot(uid, today)
            if slot <= now and last < slot and os.path.exists(self.user_env(uid)["WEALTH_LEDGER_ACCESS"]):
                out.append(uid)
        return sorted(out, key=lambda u: self.sync_slot(u, today))

    def run_sync(self, uid: str) -> int | None:
        """One daily sync for this user, waited for (one at a time). None when the account is gone."""
        with self.lock_for(uid):
            if not self.sql("SELECT 1 FROM users WHERE id = ?", (uid,)):
                return None
            env = self.user_env(uid)
            with open(env["WEALTH_LEDGER_SYNC_LOG"], "ab") as out:
                try:
                    rc = subprocess.run([SYNC], env=env, cwd=self.udir(uid), stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, timeout=1800).returncode
                except subprocess.TimeoutExpired:
                    rc = -1
            self.sql("UPDATE users SET last_auto_sync = ? WHERE id = ?", (time.time(), uid))
        log(f"hub: daily sync of {uid} rc={rc}")
        return rc

    def scheduler(self):
        while not self.stopping.wait(60):
            try:
                for uid in self.due_syncs():
                    if self.stopping.is_set():
                        return
                    self.run_sync(uid)
            except Exception as e:  # noqa: BLE001 - keep scheduling
                log(f"hub: scheduler error: {e!r}")


# ---------- pages ----------
CSP = ("default-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; style-src 'unsafe-inline'; "
       "img-src data:")
CSS = """
:root { color-scheme: dark; --bg: #111110; --surface: #1a1a19; --border: #2e2e2c; --border-2: #45453f; --text: #f0efec;
  --text-2: #c3c2b7; --muted: #96958e; --accent: #5a9bef; --btn: #2b6fc9; --btn-hover: #2563b6; --neg: #f07068;
  --err-bg: #2c1614; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); min-height: 100vh; display: flex; flex-direction: column;
  align-items: center; padding: 8vh 16px 10vh; font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto,
  "Helvetica Neue", Arial, sans-serif; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 16px; padding: 30px 28px 24px; width: 100%;
  max-width: 460px; }
.wide { max-width: 640px; }
.mark { display: block; width: 36px; height: 36px; margin: 0 0 16px; }
h1 { font-size: 22px; line-height: 1.25; font-weight: 650; margin: 0 0 6px; }
h2 { font-size: 16px; margin: 22px 0 6px; }
p, li { color: var(--text-2); }
.sub { margin: 0 0 20px; }
a { color: var(--accent); }
label { display: block; font-size: 13px; font-weight: 500; color: var(--text-2); margin: 0 0 6px; }
input { display: block; width: 100%; height: 46px; font: inherit; font-size: 16px; color: var(--text); background: var(--bg);
  border: 1px solid var(--border-2); border-radius: 10px; padding: 0 12px; margin: 0 0 14px; }
input:focus { outline: none; border-color: var(--accent); }
.go { display: inline-block; width: 100%; height: 46px; line-height: 46px; text-align: center; font: inherit; font-weight: 600;
  color: #fff; background: var(--btn); border: 0; border-radius: 10px; padding: 0 16px; margin: 6px 0 0; cursor: pointer;
  text-decoration: none; }
.go:hover { background: var(--btn-hover); }
.go.alt { background: none; border: 1px solid var(--border-2); color: var(--text); }
.go.danger { background: #a3332b; }
.row { display: flex; gap: 10px; } .row .go { flex: 1; }
.err { background: var(--err-bg); color: var(--neg); border: 1px solid #5a2723; border-radius: 10px; padding: 10px 12px;
  margin: 0 0 16px; font-size: 14px; }
.note { font-size: 13px; color: var(--muted); }
.foot { font-size: 12.5px; color: var(--muted); text-align: center; margin: 18px 0 0; }
"""
MARK = ('<svg class="mark" viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#2b6fc9"/>'
        '<path d="M3 11l3-3 2 2 5-5" stroke="#fff" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" '
        'fill="none"/></svg>')
FOOT = '<p class="foot"><a href="/">Home</a> · <a href="/privacy">Privacy</a></p>'


def page(title: str, body: str, wide: bool = False) -> bytes:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer"><meta name="color-scheme" content="dark">
<title>{html_escape(title)} · Wealth Ledger</title><style>{CSS}</style></head>
<body><main class="card{' wide' if wide else ''}">{MARK}{body}</main>{FOOT}</body></html>""".encode()


def err_html(msg: str) -> str:
    return f'<p class="err" role="alert">{html_escape(msg)}</p>' if msg else ""


def landing_page() -> bytes:
    return page("Your money in one place", """<h1>Wealth Ledger</h1>
<p class="sub">All your bank, card and investment accounts on one private dashboard: net worth over time, spending by
category and merchant, upcoming bills, holdings and more.</p>
<p>It reads your accounts through <a href="https://bridge.simplefin.org/" rel="noopener noreferrer">SimpleFIN Bridge</a>,
a small paid subscription you hold yourself. The connection is read-only: it can't move money.</p>
<div class="row"><a class="go" href="/signup">Create an account</a><a class="go alt" href="/login">Sign in</a></div>""")


def login_page(csrf: str, error: str = "", username: str = "") -> bytes:
    return page("Sign in", f"""<h1>Sign in</h1><p class="sub">to your Wealth Ledger.</p>{err_html(error)}
<form method="post" action="/login"><input type="hidden" name="csrf" value="{html_escape(csrf)}">
<label for="u">Username</label><input id="u" name="username" autocomplete="username" autocapitalize="none" required
 value="{html_escape(username)}">
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button class="go" type="submit">Sign in</button></form>
<p class="note">No account yet? <a href="/signup">Create one</a>.</p>""")


def signup_page(csrf: str, error: str = "", username: str = "") -> bytes:
    return page("Create an account", f"""<h1>Create an account</h1>
<p class="sub">Pick a username and a password. There is no email and no password reset: if you lose your password,
make a new account and link SimpleFIN again.</p>{err_html(error)}
<form method="post" action="/signup"><input type="hidden" name="csrf" value="{html_escape(csrf)}">
<label for="u">Username (3 to 32 letters, digits, . _ -)</label><input id="u" name="username" autocomplete="username"
 autocapitalize="none" required minlength="3" maxlength="32" value="{html_escape(username)}">
<label for="p">Password (at least {PW_MIN} characters)</label><input id="p" name="password" type="password"
 autocomplete="new-password" required minlength="{PW_MIN}">
<label for="p2">Password again</label><input id="p2" name="password2" type="password" autocomplete="new-password" required>
<button class="go" type="submit">Create account</button></form>
<p class="note">By creating an account you accept how your data is handled: see <a href="/privacy">Privacy</a>.</p>""")


def full_page() -> bytes:
    return page("Full for today", """<h1>Full for today</h1>
<p>We've reached today's limit for new accounts. Please come back tomorrow.</p>
<a class="go alt" href="/">Back</a>""")


def account_page(username: str, csrf: str, error: str = "") -> bytes:
    return page("Account", f"""<h1>Account</h1><p class="sub">Signed in as <b>{html_escape(username)}</b>.</p>
<a class="go alt" href="/">Back to the dashboard</a>
<h2>Delete account</h2>
<p>Deletes your account and everything stored for it, right away: your synced balances and transactions, your SimpleFIN
connection and your settings. This can't be undone.</p>{err_html(error)}
<form method="post" action="/account/delete"><input type="hidden" name="csrf" value="{html_escape(csrf)}">
<label for="p">Your password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<label for="c">Type DELETE to confirm</label><input id="c" name="confirm" autocomplete="off" required>
<button class="go danger" type="submit">Delete my account</button></form>""")


def deleted_page() -> bytes:
    return page("Account deleted", """<h1>Account deleted</h1>
<p>Your account and all its data are gone from this server.</p>
<p><b>One more step:</b> also revoke this app's access in your SimpleFIN Bridge account
(<a href="https://bridge.simplefin.org/" rel="noopener noreferrer">bridge.simplefin.org</a>, under your app connections),
so the old connection can't be used again.</p>
<a class="go alt" href="/">Home</a>""")


def privacy_page(operator: str) -> bytes:
    op = html_escape(operator)
    return page("Privacy", f"""<h1>Privacy</h1>
<h2>What is stored</h2>
<ul><li>Your username and your password, hashed (scrypt): the password itself is never stored.</li>
<li>Your SimpleFIN access token, and the balances, holdings and transactions SimpleFIN sends for the accounts you linked
there, with logs of each sync.</li>
<li>A sign-in cookie on your device. No ads, trackers or analytics.</li></ul>
<h2>Where</h2><p>On one server run by {op}.</p>
<h2>Who can see it</h2><p>Only you, through your sign-in. The operator of the server can technically access the data
stored on it. Your data is never sold or shared.</p>
<h2>Deleting it</h2><p>Delete your account any time (Account, then Delete account): everything stored for you is removed
from the server right away. Also revoke the connection in SimpleFIN Bridge.</p>
<h2>Security logs</h2><p>The server logs sign-in attempts with their IP address, to stop password guessing.</p>""",
                wide=True)


# ---------- http ----------
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding",
       "upgrade", "host", "cookie", "set-cookie", "content-length"}
# the dashboard's own copies of headers this hub sets on every answer
OWN = {"server", "date", "x-content-type-options", "x-frame-options", "referrer-policy", "x-robots-tag",
       "strict-transport-security"}
HUB_POST = {"/login", "/signup", "/logout", "/account/delete"}
MAX_BODY = 65536
HUB: Hub | None = None


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 120):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Handler(BaseHTTPRequestHandler):
    server_version = "wealth-ledger-hub"
    sys_version = ""
    timeout = 30
    protocol_version = "HTTP/1.0"

    def version_string(self):
        return self.server_version

    def log_message(self, fmt, *args):  # quiet; events worth keeping go to the journal via log()
        pass

    # --- helpers
    def _loopback(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _https(self) -> bool:
        return self._loopback() and (self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"
                                     or "https" in self.headers.get("Cf-Visitor", "").lower())

    def _client_ip(self) -> str:
        cf = self.headers.get("Cf-Connecting-IP", "").strip()
        # the tunnel's header only from loopback, where cloudflared connects
        if cf and self._loopback() and len(cf) <= 45 and re.fullmatch(r"[0-9A-Fa-f:.]+", cf):
            return cf
        return self.client_address[0]

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        if self._https():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        super().end_headers()

    def _send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8", headers=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj, headers=()):
        return self._send(code, json.dumps(obj).encode(), "application/json", headers)

    def _redirect(self, to: str, headers=()):
        return self._send(303, b"", "text/plain", [("Location", to), *headers])

    def _cookie(self, name: str) -> str:
        for h in self.headers.get_all("Cookie") or []:
            for part in h.split(";"):
                k, _, v = part.strip().partition("=")
                if k == name:
                    return v.strip().strip('"')
        return ""

    def _set_cookie(self, name: str, value: str, max_age: int, same_site: str = "Lax") -> tuple[str, str]:
        # Lax for the session, so a link from another site opens the dashboard signed in; every POST is checked
        # for its origin and a CSRF token besides
        c = f"{name}={value}; Max-Age={max_age}; Path=/; HttpOnly; SameSite={same_site}"
        return "Set-Cookie", c + "; Secure" if self._https() else c

    def _user(self) -> tuple[str, str] | None:
        return HUB.session_user(self._cookie(COOKIE))

    def _same_origin(self) -> bool:
        """A POST must say it comes from this site: an Origin naming this host (or a configured public host), else
        Sec-Fetch-Site same-origin. A request with neither is refused (every current browser sends one)."""
        origin = self.headers.get("Origin")
        if origin is not None:
            host = urlparse(origin).netloc.lower()
            return bool(host) and (host == self.headers.get("Host", "").lower() or host in HUB.cfg.public_hosts)
        return self.headers.get("Sec-Fetch-Site") == "same-origin"

    def _read_body(self) -> bytes | None:
        n = self.headers.get("Content-Length", "0").strip() or "0"
        if not (n.isascii() and n.isdigit()) or int(n) > MAX_BODY:
            return None
        return self.rfile.read(int(n)) if int(n) else b""

    def _pre_csrf(self) -> tuple[str, list]:
        """The sign-in and sign-up forms' token: the visitor's CSRF cookie (set now if missing), echoed in the form."""
        tok = self._cookie(CSRF_COOKIE)
        if SID_RE.fullmatch(tok):
            return tok, []
        tok = _b64e(secrets.token_bytes(32))
        return tok, [self._set_cookie(CSRF_COOKIE, tok, 86400, "Strict")]

    # --- routes
    def do_HEAD(self):
        return self.do_GET()

    def do_GET(self):
        try:
            p = urlparse(self.path).path
            user = self._user()
            if p == "/robots.txt":
                return self._send(200, b"User-agent: *\nDisallow: /\n", "text/plain")
            if p == "/healthz":
                return self._send(200, b"ok\n", "text/plain")
            if p == "/privacy":
                return self._send(200, privacy_page(HUB.cfg.operator))
            if p in ("/login", "/signup"):
                if user:
                    return self._redirect("/")
                tok, hdrs = self._pre_csrf()
                return self._send(200, (login_page if p == "/login" else signup_page)(tok), headers=hdrs)
            if p == "/account":
                if not user:
                    return self._redirect("/login")
                return self._send(200, account_page(user[1], HUB.csrf_for(self._cookie(COOKIE))))
            if p == "/" and not user:
                return self._send(200, landing_page())
            if not user:
                return self._deny(p)
            return self._proxy(user[0], None)
        except Exception as e:  # noqa: BLE001
            log(f"hub: error on GET: {e!r}")
            return self._json(500, {"error": "internal error"})

    def _deny(self, p: str):
        if p.startswith("/api/") or "text/html" not in self.headers.get("Accept", ""):
            return self._json(401, {"error": "unauthorized"})
        return self._redirect("/login")

    def do_POST(self):
        try:
            p = urlparse(self.path).path
            if not self._same_origin():
                log(f"hub: refused cross-site POST {p[:100]} ip={self._client_ip()}")
                return self._json(403, {"error": "cross-site request refused"})
            body = self._read_body()
            if body is None:
                return self._json(413, {"error": "bad or oversized request body"})
            user = self._user()
            if p not in HUB_POST:
                if not user:
                    return self._deny(p)
                return self._proxy(user[0], body)
            form = parse_qs(body.decode("utf-8", "replace"), max_num_fields=10)
            f = lambda k: form.get(k, [""])[0]  # noqa: E731
            if p == "/logout":
                HUB.end_session(self._cookie(COOKIE))
                return self._redirect("/", [self._set_cookie(COOKIE, "", 0)])
            if p in ("/login", "/signup"):
                tok = self._cookie(CSRF_COOKIE)
                if not (SID_RE.fullmatch(tok) and hmac.compare_digest(tok, f("csrf"))):
                    return self._json(403, {"error": "missing or wrong CSRF token: reload the page and try again"})
                return self._login(f, tok) if p == "/login" else self._signup(f, tok)
            # /account/delete
            if not user:
                return self._deny(p)
            sid = self._cookie(COOKIE)
            if not hmac.compare_digest(HUB.csrf_for(sid), f("csrf")):
                return self._json(403, {"error": "missing or wrong CSRF token: reload the page and try again"})
            if f("confirm").strip() != "DELETE":
                return self._send(400, account_page(user[1], HUB.csrf_for(sid), "Type DELETE to confirm."))
            if HUB.check_password(user[1], f("password")[:PW_MAX]) != user[0]:
                return self._send(401, account_page(user[1], HUB.csrf_for(sid), "Wrong password."))
            HUB.delete_user(user[0])
            return self._send(200, deleted_page(), headers=[self._set_cookie(COOKIE, "", 0)])
        except Exception as e:  # noqa: BLE001
            log(f"hub: error on POST: {e!r}")
            return self._json(500, {"error": "internal error"})

    def _login(self, f, tok: str):
        ip = ip_bucket(self._client_ip())
        username = f("username").strip().lower()[:64]
        wait = HUB.login_fails.wait(ip)
        if wait:
            log(f"hub: sign-in refused (rate limit) ip={ip}")
            return self._send(429, login_page(tok, f"Too many failed attempts. Try again in about "
                                                   f"{max(1, round(wait / 60))} min.", username),
                              headers=[("Retry-After", str(wait))])
        uid = HUB.check_password(username, f("password")[:PW_MAX])
        if not uid:
            HUB.login_fails.add(ip)
            log(f"hub: sign-in FAILED ip={ip}")
            return self._send(401, login_page(tok, "Wrong username or password.", username))
        log(f"hub: sign-in ok {uid} ip={ip}")
        return self._redirect("/", [self._set_cookie(COOKIE, HUB.new_session(uid), SESSION_TTL)])

    def _signup(self, f, tok: str):
        ip = ip_bucket(self._client_ip())
        username, pw = f("username").strip().lower(), f("password")
        wait = HUB.signup_tries.wait(ip) or HUB.signup_ok.wait(ip)
        if wait:
            log(f"hub: sign-up refused (rate limit) ip={ip}")
            return self._send(429, signup_page(tok, "Too many sign-ups from your network. Try again later.", username),
                              headers=[("Retry-After", str(wait))])
        HUB.signup_tries.add(ip)
        if HUB.signups_today() >= HUB.cfg.signups_per_day:
            return self._send(503, full_page())
        why = ("Usernames are 3 to 32 letters, digits, dots, dashes or underscores, starting with a letter or digit."
               if not USERNAME_RE.fullmatch(username) else password_problem(username, pw)
               or ("The two passwords don't match." if pw != f("password2") else ""))
        if why:
            return self._send(400, signup_page(tok, why, username[:32]))
        uid, why = HUB.signup(username, pw)
        if why == "full":
            return self._send(503, full_page())
        if not uid:
            return self._send(409, signup_page(tok, why, username))
        HUB.signup_ok.add(ip)
        return self._redirect("/", [self._set_cookie(COOKIE, HUB.new_session(uid), SESSION_TTL)])

    def _proxy(self, uid: str, body: bytes | None):
        """Forward this request to the signed-in user's own dashboard (the only one this session can reach)."""
        if not self.path.startswith("/") or self.path.startswith("//"):
            return self._json(400, {"error": "bad request"})
        try:
            sock = HUB.instance(uid)
        except Exception as e:  # noqa: BLE001
            log(f"hub: {e}")
            return self._json(502, {"error": "Your dashboard could not be started. Try again in a minute."})
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Host"] = "localhost"
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn = UnixHTTPConnection(sock)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in HOP and k.lower() not in OWN:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except OSError as e:
            log(f"hub: proxy to {uid} failed: {e!r}")
            return self._json(502, {"error": "Your dashboard didn't answer. Try again in a minute."})
        finally:
            conn.close()


def make_server(cfg: Config) -> ThreadingHTTPServer:
    global HUB
    HUB = Hub(cfg)
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), Handler)
    httpd.daemon_threads = True
    return httpd


def main():
    os.umask(0o077)
    httpd = make_server(Config())
    threading.Thread(target=HUB.scheduler, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: (HUB.stop_all(), sys.exit(0)))
    log(f"hub: listening on http://{HUB.cfg.host}:{HUB.cfg.port}/ (state {HUB.cfg.state})")
    try:
        httpd.serve_forever()
    finally:
        HUB.stop_all()


if __name__ == "__main__":
    main()
