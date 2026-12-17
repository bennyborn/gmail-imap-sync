#!/usr/bin/env python3
"""gmail-imap-sync: import new mails from an IMAP INBOX into Gmail.

Replacement for Gmail's discontinued "Check mail from other accounts" (POP)
feature:

* The source mailbox is opened READ-ONLY. Nothing is ever deleted, moved or
  flagged on the source server.
* New mails are detected instantly via IMAP IDLE, with a periodic poll
  (SYNC_INTERVAL) as safety net.
* Mails are delivered with the Gmail API (users.messages.import), so Gmail's
  spam classification runs, just like with the old POP import.
* Before each import Gmail is asked whether a mail with the same Message-ID
  already exists. Together with the persisted UID high-water mark this makes
  every sync idempotent: crashes, restarts or a parallel running POP fetch
  never produce duplicates.

Commands:
  run                  (default) start the sync daemon
  auth-url             print the Google consent URL (step 1 of OAuth setup)
  auth-code <url>      finish OAuth setup with the redirected URL or code
  health               exit 0 if the daemon synced recently (Docker healthcheck)
"""

import base64
import email.parser
import email.policy
import hashlib
import imaplib
import json
import logging
import os
import re
import secrets
import signal
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DATA_DIR = os.environ.get("DATA_DIR", "/data")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
TOKEN_FILE = os.path.join(DATA_DIR, "token.json")
PENDING_FILE = os.path.join(DATA_DIR, "oauth_pending.json")
HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "/tmp/heartbeat")

SCOPES = [
    # import mails (cannot read, delete or modify existing mails)
    "https://www.googleapis.com/auth/gmail.insert",
    # duplicate check via Message-ID search
    "https://www.googleapis.com/auth/gmail.readonly",
    # optional GMAIL_LABEL: look up / create the label
    "https://www.googleapis.com/auth/gmail.labels",
]
REDIRECT_URI = "http://127.0.0.1:8765/"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
GMAIL_UPLOAD = "https://gmail.googleapis.com/upload/gmail/v1/users/me"

MAX_PERMANENT_FAILURES = 3   # attempts before a message Gmail rejects is skipped
HTTP_TIMEOUT = 120
IMAP_TIMEOUT = 90

log = logging.getLogger("gmail-imap-sync")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib would forward the Authorization header."""
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = urllib.request.build_opener(_NoRedirect)


def env(name, default=None, *, legacy=None, required=False):
    value = os.environ.get(name)
    if (value is None or value == "") and legacy:
        value = os.environ.get(legacy)
    if value is None or value == "":
        value = default
    if required and not value:
        raise SystemExit(f"[FATAL] environment variable {name} is not set")
    return value


def env_bool(name, default=False):
    value = env(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self):
        self.imap_host = env("IMAP_HOST", legacy="IMAP_HOST1", required=True)
        self.imap_port = int(env("IMAP_PORT", "993"))
        self.imap_user = env("IMAP_USER", legacy="IMAP_USER1", required=True)
        self.imap_pass = env("IMAP_PASS", legacy="IMAP_PASS1", required=True)
        self.imap_folder = env("IMAP_FOLDER", "INBOX")
        self.gmail_user = env("GMAIL_USER")
        self.gmail_label = env("GMAIL_LABEL")
        self.gmail_archive = env_bool("GMAIL_ARCHIVE")
        self.client_id = env("GOOGLE_CLIENT_ID", required=True)
        self.client_secret = env("GOOGLE_CLIENT_SECRET", required=True)
        self.sync_interval = max(10, int(env("SYNC_INTERVAL", "60")))
        self.initial_since = env("INITIAL_SYNC_SINCE")
        self.dry_run = env_bool("DRY_RUN")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def atomic_write_json(path, data, mode=0o600):
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def printable(value, limit=200):
    """Make an untrusted value (e.g. a mail header) safe for a single log line."""
    return re.sub(r"[^\x20-\x7e]", "?", value)[:limit]


def searchable_message_id(message_id):
    """Message-ID without <>, or None if it could alter a Gmail search query."""
    mid = message_id.strip().strip("<>")
    if mid and re.fullmatch(r'[\x21-\x7e]+', mid) and not re.search(r'["(){}]', mid):
        return mid
    return None


def heartbeat():
    with open(HEARTBEAT_FILE, "w") as fh:
        fh.write(str(int(time.time())))


class TransientError(Exception):
    """Temporary problem (network, 5xx, rate limit): retry later."""


class PermanentMessageError(Exception):
    """Gmail rejected this particular message."""


class AuthError(Exception):
    """OAuth token missing, revoked or expired: needs `auth-url` again."""


# --------------------------------------------------------------------------
# Gmail API client (stdlib only)
# --------------------------------------------------------------------------

class Gmail:
    def __init__(self, cfg):
        self.cfg = cfg
        self.access_token = None
        self.token_expiry = 0.0
        self._label_ids = None

    # ---- HTTP ---------------------------------------------------------
    def _http(self, method, url, *, data=None, headers=None, auth=True,
              retries=6, return_headers=False):
        headers = dict(headers or {})
        delay = 2
        for attempt in range(1, retries + 1):
            if auth:
                headers["Authorization"] = f"Bearer {self._token()}"
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with HTTP.open(req, timeout=HTTP_TIMEOUT) as resp:
                    body = resp.read()
                    if return_headers:
                        return resp.headers, body
                    return json.loads(body) if body else {}
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8", "replace")[:500]
                rate_limited = err.code == 403 and "ratelimitexceeded" in body.lower().replace(" ", "")
                if err.code == 401 and auth and attempt == 1:
                    self.access_token = None        # force token refresh, retry once
                    reason = "HTTP 401"
                    continue
                if err.code == 401 or (err.code == 403 and not rate_limited):
                    raise AuthError(f"Gmail API {err.code}: {body}") from None
                if err.code in (400, 413):
                    raise PermanentMessageError(f"HTTP {err.code}: {body}") from None
                if not (rate_limited or err.code in (408, 429) or err.code >= 500):
                    raise TransientError(f"HTTP {err.code}: {body}") from None
                reason = f"HTTP {err.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError) as err:
                reason = str(err)
            if attempt < retries:
                log.warning("Gmail API request failed (%s), retry %d/%d in %ds",
                            reason, attempt, retries - 1, delay)
                time.sleep(delay)
                delay = min(delay * 2, 120)
        raise TransientError(f"Gmail API unreachable: {reason}")

    # ---- OAuth --------------------------------------------------------
    def _token(self):
        if self.access_token and time.time() < self.token_expiry - 120:
            return self.access_token
        token = read_json(TOKEN_FILE)
        if not token or not token.get("refresh_token"):
            raise AuthError("no OAuth token found - run the `auth-url` command first")
        data = urllib.parse.urlencode({
            "client_id": self.cfg.client_id,
            "client_secret": self.cfg.client_secret,
            "refresh_token": token["refresh_token"],
            "grant_type": "refresh_token",
        }).encode()
        req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
        try:
            with HTTP.open(req, timeout=HTTP_TIMEOUT) as resp:
                result = json.loads(resp.read())
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", "replace")[:300]
            if err.code in (400, 401):
                raise AuthError(f"token refresh rejected ({body}) - run `auth-url` again") from None
            raise TransientError(f"token refresh failed: HTTP {err.code}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError) as err:
            raise TransientError(f"token refresh failed: {err}") from None
        self.access_token = result["access_token"]
        self.token_expiry = time.time() + int(result.get("expires_in", 3600))
        return self.access_token

    # ---- API calls ----------------------------------------------------
    def profile(self):
        return self._http("GET", f"{GMAIL_API}/profile")

    def exists(self, mid):
        """True if Gmail already holds a mail with this Message-ID (incl. spam/trash).

        `mid` must come from searchable_message_id().
        """
        query = urllib.parse.urlencode({
            "q": f"rfc822msgid:{mid}",
            "includeSpamTrash": "true",
            "maxResults": "1",
        })
        result = self._http("GET", f"{GMAIL_API}/messages?{query}")
        return bool(result.get("messages"))

    def label_ids(self):
        if self._label_ids is not None:
            return self._label_ids
        ids = ["UNREAD"]
        if not self.cfg.gmail_archive:
            ids.append("INBOX")
        if self.cfg.gmail_label:
            ids.append(self._ensure_label(self.cfg.gmail_label))
        self._label_ids = ids
        return ids

    def _ensure_label(self, name):
        for label in self._http("GET", f"{GMAIL_API}/labels").get("labels", []):
            if label["name"] == name:
                return label["id"]
        log.info("Creating Gmail label %r", name)
        body = json.dumps({"name": name, "labelListVisibility": "labelShow",
                           "messageListVisibility": "show"}).encode()
        return self._http("POST", f"{GMAIL_API}/labels", data=body,
                          headers={"Content-Type": "application/json"})["id"]

    def import_message(self, raw):
        """Import raw RFC822 bytes like a normally received mail (resumable upload)."""
        params = urllib.parse.urlencode({
            "uploadType": "resumable",
            "internalDateSource": "dateHeader",
            "neverMarkSpam": "false",       # let Gmail's spam filter decide
            "processForCalendar": "true",   # handle invitations like normal delivery
            "deleted": "false",
        })
        meta = json.dumps({"labelIds": self.label_ids()}).encode()
        headers, _ = self._http(
            "POST", f"{GMAIL_UPLOAD}/messages/import?{params}", data=meta,
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "message/rfc822",
                "X-Upload-Content-Length": str(len(raw)),
            },
            return_headers=True,
        )
        session_url = headers.get("Location")
        if not session_url:
            raise TransientError("Gmail did not return an upload session")
        parsed = urllib.parse.urlsplit(session_url)
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".googleapis.com"):
            raise TransientError(f"unexpected upload session URL: {printable(session_url, 100)}")
        return self._http("PUT", session_url, data=raw,
                          headers={"Content-Type": "message/rfc822"})


# --------------------------------------------------------------------------
# IMAP source (read-only)
# --------------------------------------------------------------------------

class Source:
    def __init__(self, cfg):
        self.cfg = cfg
        self.imap = None

    def __enter__(self):
        ctx = ssl.create_default_context()          # verifies certificate + hostname
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.imap = imaplib.IMAP4_SSL(self.cfg.imap_host, self.cfg.imap_port,
                                      ssl_context=ctx, timeout=IMAP_TIMEOUT)
        self.imap.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.imap.login(self.cfg.imap_user, self.cfg.imap_pass)
        self.imap.capability()
        self.select()
        self.idle_supported = "IDLE" in self.imap.capabilities
        log.info("Connected to %s (%s, IDLE %s)", self.cfg.imap_host,
                 self.cfg.imap_folder, "yes" if self.idle_supported else "no - polling")
        return self

    def __exit__(self, *exc):
        try:
            self.imap.logout()
        except Exception:
            pass

    def select(self):
        # readonly=True -> EXAMINE: the server never changes any flag
        typ, data = self.imap.select(self._quote(self.cfg.imap_folder), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"cannot open folder {self.cfg.imap_folder}: {data}")
        self.uidvalidity = int(self.imap.response("UIDVALIDITY")[1][0])
        uidnext = self.imap.response("UIDNEXT")[1]
        self.uidnext = int(uidnext[0]) if uidnext and uidnext[0] else None

    @staticmethod
    def _quote(name):
        return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def uids_after(self, last_uid):
        typ, data = self.imap.uid("SEARCH", None, f"UID {last_uid + 1}:*")
        if typ != "OK":
            raise imaplib.IMAP4.error(f"SEARCH failed: {data}")
        # "n:*" always matches the highest UID, even if it is <= last_uid
        return sorted(u for u in (int(x) for x in data[0].split()) if u > last_uid)

    def uids_since(self, date):
        since = date.strftime("%d-%b-%Y")
        typ, data = self.imap.uid("SEARCH", None, f"SINCE {since}")
        if typ != "OK":
            raise imaplib.IMAP4.error(f"SEARCH failed: {data}")
        return sorted(int(x) for x in data[0].split())

    def highest_uid(self):
        if self.uidnext:
            return self.uidnext - 1
        typ, data = self.imap.uid("SEARCH", None, "ALL")
        uids = [int(x) for x in data[0].split()]
        return max(uids) if uids else 0

    def fetch(self, uid):
        """Return (raw_bytes, internaldate_epoch) or None if the mail vanished."""
        typ, data = self.imap.uid("FETCH", str(uid), "(INTERNALDATE BODY.PEEK[])")
        if typ != "OK":
            raise imaplib.IMAP4.error(f"FETCH {uid} failed: {data}")
        for part in data:
            if isinstance(part, tuple):
                internal = imaplib.Internaldate2tuple(part[0])
                ts = time.mktime(internal) if internal else time.time()
                return part[1], ts
        return None

    def wait_for_changes(self, timeout):
        """Block until the server reports new mail or `timeout` seconds pass."""
        if not self.idle_supported:
            time.sleep(timeout)
            self.imap.noop()
            return
        with self.imap.idle(duration=timeout) as idler:
            for typ, _ in idler:
                if typ in ("EXISTS", "RECENT"):
                    log.debug("IDLE: server reported %s", typ)
                    return


# --------------------------------------------------------------------------
# Sync logic
# --------------------------------------------------------------------------

def parse_since(value):
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise SystemExit(f"[FATAL] INITIAL_SYNC_SINCE must be YYYY-MM-DD, got {value!r}")


class Syncer:
    def __init__(self, cfg, gmail):
        self.cfg = cfg
        self.gmail = gmail
        self.state = read_json(STATE_FILE, {}) or {}

    def save(self):
        if not self.cfg.dry_run:
            atomic_write_json(STATE_FILE, self.state)

    def _initialise(self, src, reason):
        """Decide where to start when there is no (valid) state."""
        if reason == "uidvalidity":
            # Server renumbered the mailbox: rescan the recent past,
            # Message-ID dedup prevents duplicates.
            last_ts = self.state.get("last_internaldate") or time.time()
            since = datetime.fromtimestamp(last_ts) - timedelta(days=2)
        elif self.cfg.initial_since:
            since = parse_since(self.cfg.initial_since)
        else:
            since = None

        if since:
            uids = src.uids_since(since)
            last_uid = (uids[0] - 1) if uids else src.highest_uid()
            log.warning("Starting at mails since %s (%d candidates, already "
                        "existing ones are skipped)", since.date(), len(uids))
        else:
            last_uid = src.highest_uid()
            log.warning("No state yet: existing mails (up to UID %d) are NOT imported, "
                        "only mails arriving from now on (set INITIAL_SYNC_SINCE to "
                        "change this)", last_uid)
        self.state = {
            "uidvalidity": src.uidvalidity,
            "last_uid": last_uid,
            "last_internaldate": self.state.get("last_internaldate"),
            "failures": {},
            "skipped": self.state.get("skipped", []),
        }
        self.save()

    def sync(self, src):
        src.select()
        if not self.state:
            self._initialise(src, "new")
        elif self.state.get("uidvalidity") != src.uidvalidity:
            log.warning("UIDVALIDITY changed (%s -> %s), rescanning recent mails",
                        self.state.get("uidvalidity"), src.uidvalidity)
            self._initialise(src, "uidvalidity")

        uids = src.uids_after(self.state["last_uid"])
        if uids:
            log.info("%d new mail(s) in %s", len(uids), self.cfg.imap_folder)
        for uid in uids:
            if not self._process(src, uid):
                break      # permanent error being retried: keep order, try next cycle

    def _process(self, src, uid):
        fetched = src.fetch(uid)
        if fetched is None:
            log.info("UID %d disappeared before it could be fetched, skipping", uid)
            self._advance(uid, None)
            return True
        raw, internal_ts = fetched
        headers = email.parser.BytesHeaderParser(policy=email.policy.compat32).parsebytes(raw)
        message_id = str(headers.get("Message-ID") or "").strip()
        ident = (printable(message_id) if message_id
                 else f"sha256:{hashlib.sha256(raw).hexdigest()[:16]}")
        search_id = searchable_message_id(message_id)
        if message_id and not search_id:
            log.warning("UID %d has an unusual Message-ID %s, importing without "
                        "duplicate check", uid, ident)

        if search_id:
            try:
                duplicate = self.gmail.exists(search_id)
            except PermanentMessageError as err:   # odd Message-ID Gmail cannot search
                log.warning("Duplicate check failed for UID %d %s: %s", uid, ident, err)
                duplicate = False
            if duplicate:
                log.info("UID %d %s already in Gmail, skipped", uid, ident)
                self._advance(uid, internal_ts)
                return True

        if self.cfg.dry_run:
            log.info("[DRY RUN] would import UID %d %s (%d bytes)", uid, ident, len(raw))
            self._advance(uid, internal_ts)      # in memory only, state file untouched
            return True

        try:
            result = self.gmail.import_message(raw)
        except PermanentMessageError as err:
            failures = self.state.setdefault("failures", {})
            count = failures.get(str(uid), 0) + 1
            failures[str(uid)] = count
            if count < MAX_PERMANENT_FAILURES:
                log.error("Gmail rejected UID %d %s (attempt %d/%d): %s",
                          uid, ident, count, MAX_PERMANENT_FAILURES, err)
                self.save()
                return False
            log.error("Gmail rejected UID %d %s %d times, GIVING UP - the mail "
                      "stays only on the source server: %s",
                      uid, ident, count, err)
            self.state.setdefault("skipped", []).append(
                {"uid": uid, "message_id": ident, "error": str(err)[:300],
                 "time": datetime.now().isoformat(timespec="seconds")})
            self._advance(uid, internal_ts)
            return True

        log.info("Imported UID %d %s (%d bytes) -> Gmail %s",
                 uid, ident, len(raw), result.get("id"))
        self._advance(uid, internal_ts)
        return True

    def _advance(self, uid, internal_ts):
        self.state["last_uid"] = uid
        if internal_ts:
            self.state["last_internaldate"] = internal_ts
        self.state.get("failures", {}).pop(str(uid), None)
        self.save()


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

STOP = False


def _on_signal(signum, _frame):
    global STOP
    STOP = True
    raise SystemExit(0)


def cmd_run(cfg):
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    log.info("gmail-imap-sync starting: %s@%s/%s -> Gmail%s, interval %ds%s",
             cfg.imap_user, cfg.imap_host, cfg.imap_folder,
             f" (label {cfg.gmail_label})" if cfg.gmail_label else "",
             cfg.sync_interval, " [DRY RUN]" if cfg.dry_run else "")
    gmail = Gmail(cfg)
    syncer = Syncer(cfg, gmail)
    delay = 5

    while not STOP:
        try:
            account = gmail.profile().get("emailAddress", "?")
            if cfg.gmail_user and account.lower() != cfg.gmail_user.lower():
                raise SystemExit(f"[FATAL] OAuth token belongs to {account}, "
                                 f"but GMAIL_USER is {cfg.gmail_user}")
            log.info("Gmail account: %s", account)
            with Source(cfg) as src:
                while not STOP:
                    syncer.sync(src)
                    heartbeat()
                    delay = 5
                    src.wait_for_changes(cfg.sync_interval)
        except AuthError as err:
            log.error("Gmail authorisation problem: %s", err)
            delay = 300
        except (imaplib.IMAP4.error, OSError, TransientError, RuntimeError) as err:
            log.warning("Connection problem: %s: %s", type(err).__name__, err)
        if STOP:
            break
        log.info("Reconnecting in %ds", delay)
        time.sleep(delay)
        delay = min(delay * 2, 300)


def cmd_auth_url(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    atomic_write_json(PENDING_FILE, {"verifier": verifier, "state": state,
                                     "created": time.time()})
    params = {
        "client_id": cfg.client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if cfg.gmail_user:
        params["login_hint"] = cfg.gmail_user
    print("1. Open this URL in a browser and allow access:\n")
    print(f"   {AUTH_URL}?{urllib.parse.urlencode(params)}\n")
    print("2. The browser is redirected to http://127.0.0.1:8765/?... and shows an")
    print("   error page - that is expected. Copy the complete URL from the address")
    print("   bar and run:\n")
    print("   docker compose run --rm gmail-imap-sync auth-code '<URL>'")


def cmd_auth_code(cfg, value):
    pending = read_json(PENDING_FILE)
    if not pending or time.time() - pending.get("created", 0) > 1800:
        raise SystemExit("[FATAL] no pending authorisation (or older than 30 min) - run auth-url first")
    if value.startswith("http"):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(value).query)
        if "error" in query:
            raise SystemExit(f"[FATAL] Google returned an error: {query['error'][0]}")
        if query.get("state", [None])[0] != pending["state"]:
            raise SystemExit("[FATAL] state mismatch - use the URL from the latest auth-url run")
        if "code" not in query:
            raise SystemExit("[FATAL] the URL contains no code - copy the complete URL")
        code = query["code"][0]
        granted = set(query.get("scope", [""])[0].split())
        missing = [s for s in SCOPES if granted and s not in granted]
        if missing:
            raise SystemExit("[FATAL] not all permissions were granted, missing: "
                             + ", ".join(missing) + " - run auth-url again and tick all boxes")
    else:
        code = value
    data = urllib.parse.urlencode({
        "code": code,
        "client_id": cfg.client_id,
        "client_secret": cfg.client_secret,
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
        "code_verifier": pending["verifier"],
    }).encode()
    try:
        with HTTP.open(urllib.request.Request(TOKEN_URL, data=data),
                       timeout=HTTP_TIMEOUT) as resp:
            result = json.loads(resp.read())
    except urllib.error.HTTPError as err:
        raise SystemExit("[FATAL] token exchange failed: "
                         + err.read().decode("utf-8", "replace")[:300]) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError) as err:
        raise SystemExit(f"[FATAL] token exchange failed: {err}") from None
    if "refresh_token" not in result:
        raise SystemExit("[FATAL] Google returned no refresh token")
    atomic_write_json(TOKEN_FILE, {"refresh_token": result["refresh_token"],
                                   "scope": result.get("scope"),
                                   "created": datetime.now().isoformat(timespec="seconds")})
    os.remove(PENDING_FILE)
    account = Gmail(cfg).profile().get("emailAddress")
    print(f"OK - authorised for Gmail account {account}")
    if cfg.gmail_user and account and account.lower() != cfg.gmail_user.lower():
        print(f"WARNING: GMAIL_USER is {cfg.gmail_user} - the daemon will refuse to start")


def cmd_health(cfg):
    try:
        age = time.time() - os.path.getmtime(HEARTBEAT_FILE)
    except FileNotFoundError:
        print("no successful sync yet")
        sys.exit(1)
    limit = max(300, 3 * cfg.sync_interval + 120)
    print(f"last successful sync {int(age)}s ago (limit {limit}s)")
    sys.exit(0 if age < limit else 1)


def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    args = sys.argv[1:] or ["run"]
    cfg = Config()
    match args:
        case ["run"]:
            cmd_run(cfg)
        case ["auth-url"]:
            cmd_auth_url(cfg)
        case ["auth-code", value]:
            cmd_auth_code(cfg, value)
        case ["health"]:
            cmd_health(cfg)
        case _:
            print(__doc__)
            sys.exit(2)


if __name__ == "__main__":
    main()
