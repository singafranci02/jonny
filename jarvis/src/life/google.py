"""Google → Jarvis: Gmail, Calendar and Drive, for any number of his accounts.

Each account signs in once from Telegram: /google sends a link, he signs in
(picking the account), and pastes back the address of the page the browser
can't load (http://localhost/?...code=...), as with Strava. Tokens live in
data/google.json (owner-only, gitignored, outside life.db so they never
reach the iCloud backups). Plain REST over httpx: no Google libraries.

- Gmail: search, read a thread, save a draft (never sends), archive / mark
  read / star.
- Calendar: events across every account's calendars, and adding one.
- Drive: search and read (Google Docs, Sheets and Slides as text; PDFs,
  Word files and spreadsheets through tools/documents.py).

Every search covers all his accounts unless one is named; every result says
which account it came from. Setup (once): a Google Cloud OAuth client of
type "Desktop app", with GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

from ..tools import Tool
from ..tools.documents import document_text, is_text, part_text
from .clock import UTC, Clock, utc_now

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
CAL = "https://www.googleapis.com/calendar/v3"
DRIVE = "https://www.googleapis.com/drive/v3"
# a Desktop-app client always allows http://localhost: the browser lands on a
# dead page whose address carries the code, and he pastes that address to the bot
REDIRECT = "http://localhost"
SCOPES = (
    "openid", "email",
    "https://www.googleapis.com/auth/gmail.modify",  # read, label, drafts (Jarvis never sends)
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/drive.readonly",
)
PENDING = "google_pending"  # sign-ins started from /google, waiting for the pasted address
DRIVE_MAX_BYTES = 25 * 1024 * 1024
EXPORTS = {  # Google's own formats, as text
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}

SETUP = (
    "Google needs a free sign-in app first (about 10 minutes, once, best on a computer):\n"
    "1. console.cloud.google.com: create a project called Jarvis\n"
    "2. APIs & Services > Library: enable Gmail API, Google Calendar API, Google Drive API\n"
    "3. Google Auth Platform: Get started. App name Jarvis, your email, audience External\n"
    "4. Audience: Publish app (In production), or Google signs you out every 7 days\n"
    "5. Clients > Create client > Desktop app. Copy its Client ID and Client secret into Jarvis's .env "
    "on the Mac mini as GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET, then make install-web\n"
    "6. Send /google again."
)
CONNECT = (
    "Tap Connect Google, pick the account and allow. Google warns the app isn't verified: that's "
    "expected for your own app (Advanced > Go to Jarvis). You'll land on a page that won't load: copy "
    "its address (it starts with http://localhost) and send it to me here. Repeat for each account."
)


class GoogleError(RuntimeError):
    pass


class Google:
    def __init__(self, store, clock: Clock, token_path: Path, http=None):
        self.store = store
        self.clock = clock
        self.token_path = Path(token_path)
        self._http = http
        self._calendars: dict[str, tuple[float, list[dict]]] = {}

    # ---------------- plumbing ----------------

    def http(self):
        if self._http is None:
            import httpx

            self._http = httpx.Client(timeout=30, follow_redirects=True)
        return self._http

    @staticmethod
    def keys() -> tuple[str, str] | None:
        cid = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
        secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
        return (cid, secret) if cid and secret else None

    def _data(self) -> dict:
        try:
            data = json.loads(self.token_path.read_text())
        except (OSError, ValueError):
            data = {}
        data.setdefault("accounts", {})
        return data

    def _save(self, data: dict) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(self.token_path)

    def accounts(self) -> list[str]:
        """Connected accounts, in the order they were added."""
        return list(self._data()["accounts"])

    def broken(self) -> list[str]:
        return [a for a, t in self._data()["accounts"].items() if t.get("broken")]

    def connected(self) -> bool:
        return bool(self.keys() and self.accounts())

    def resolve(self, account: str | None) -> list[str]:
        """None → every account; otherwise the one account it names (the
        whole address, or a part of it that only one has: "work")."""
        names = self.accounts()
        if not self.keys():
            raise GoogleError("Google isn't set up yet: he sends /google on Telegram for the steps")
        if not names:
            raise GoogleError("no Google account is connected yet: he sends /google on Telegram")
        if not account:
            return names
        a = account.strip().lower()
        exact = [n for n in names if n.lower() == a]
        if exact:
            return exact
        hits = [n for n in names if a in n.lower()]
        if len(hits) == 1:
            return hits
        if not hits:
            raise GoogleError(f"no connected account matches {account!r}; connected: {', '.join(names)}")
        raise GoogleError(f"{account!r} matches {', '.join(hits)}: name one")

    def one(self, account: str | None) -> str:
        names = self.resolve(account)
        return names[0]  # no account named: the first one he connected

    def _token_call(self, **data) -> dict:
        keys = self.keys()
        if not keys:
            raise GoogleError("Google keys are missing: GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env")
        r = self.http().request("POST", TOKEN_URL, data={"client_id": keys[0], "client_secret": keys[1], **data})
        body = _json(r)
        if r.status_code != 200:
            said = body.get("error_description") or body.get("error") or r.text[:200]
            if body.get("error") == "invalid_grant":
                raise _InvalidGrant(f"Google refused the sign-in ({said})")
            raise GoogleError(f"Google said {r.status_code}: {said}")
        return body

    def token(self, account: str, force: bool = False) -> str:
        data = self._data()
        tok = data["accounts"].get(account)
        if tok is None:
            raise GoogleError(f"{account} isn't connected")
        if tok.get("broken"):
            raise GoogleError(f"{account} needs signing in again: he sends /google on Telegram")
        if force or tok.get("expires_at", 0) - time.time() < 120:
            try:
                new = self._token_call(grant_type="refresh_token", refresh_token=tok["refresh_token"])
            except _InvalidGrant:
                # revoked, password changed, or the app was left in Testing (7-day tokens)
                data = self._data()
                data["accounts"][account]["broken"] = True
                self._save(data)
                raise GoogleError(f"{account} needs signing in again (Google ended the sign-in): he sends /google") from None
            data = self._data()
            tok = data["accounts"][account]
            tok.update(access_token=new["access_token"], expires_at=time.time() + int(new.get("expires_in", 3600)))
            if new.get("refresh_token"):
                tok["refresh_token"] = new["refresh_token"]
            self._save(data)
        return tok["access_token"]

    def call(self, account: str, method: str, url: str, *, params=None, json_body=None, raw: bool = False):
        """One API call as `account`; a stale token is refreshed once."""
        for attempt in (1, 2):
            r = self.http().request(method, url, params=params, json=json_body,
                                    headers={"Authorization": f"Bearer {self.token(account, force=attempt == 2)}"})
            if r.status_code == 401 and attempt == 1:
                continue
            if r.status_code >= 400:
                err = _json(r).get("error") or {}
                msg = str((err.get("message") if isinstance(err, dict) else err) or r.text)
                if r.status_code == 403 and ("has not been used" in msg or "is disabled" in msg):
                    msg += " (turn this API on in the Google Cloud project)"
                elif r.status_code == 403 and "insufficient" in msg.lower():
                    msg += " (he sends /google and signs this account in again, leaving every box ticked)"
                raise GoogleError(f"Google ({account}) said {r.status_code}: {msg[:300]}")
            return r if raw else _json(r)
        raise GoogleError(f"Google ({account}) refused the sign-in: he sends /google to sign in again")

    # ---------------- connecting ----------------

    def connect_url(self) -> str:
        keys = self.keys()
        if not keys:
            raise GoogleError("Google keys are missing")
        state = secrets.token_urlsafe(16)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        pending = [p for p in (self.store.get_setting(PENDING) or []) if time.time() - p.get("at", 0) < 3600][-2:]
        self.store.set_setting(PENDING, [*pending, {"state": state, "verifier": verifier, "at": time.time()}])
        return AUTH_URL + "?" + urlencode({
            "client_id": keys[0], "redirect_uri": REDIRECT, "response_type": "code", "scope": " ".join(SCOPES),
            "access_type": "offline", "prompt": "select_account consent", "include_granted_scopes": "true",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })

    @staticmethod
    def looks_like_callback(text: str) -> bool:
        return bool(re.search(r"https?://(localhost|127\.0\.0\.1)\S*[?&]code=", text or "")) \
            and "exchange_token" not in text  # Strava's

    def finish_connect(self, pasted: str) -> str:
        """Exchange the code in the pasted localhost address; returns the account."""
        m = re.search(r"https?://(?:localhost|127\.0\.0\.1)\S*", pasted)
        q = parse_qs(urlparse(m.group(0) if m else pasted).query)
        if q.get("error"):
            raise GoogleError(f"Google didn't allow it ({q['error'][0]}); send /google to try again")
        code, state = (q.get("code") or [""])[0], (q.get("state") or [""])[0]
        if not code:
            raise GoogleError("that address has no code in it; tap Connect Google again")
        pending = self.store.get_setting(PENDING) or []
        match = next((p for p in pending if p["state"] == state), None)
        if match is None:
            raise GoogleError("that link is old or not from me; send /google for a fresh one")
        try:
            tok = self._token_call(grant_type="authorization_code", code=code, redirect_uri=REDIRECT,
                                   code_verifier=match["verifier"])
        except _InvalidGrant:
            raise GoogleError("that sign-in code has expired or was already used; send /google again") from None
        # what he actually allowed: Google's own word for it, else the pasted address
        granted = tok.get("scope") or " ".join(q.get("scope") or [])
        missing = [s.rsplit("/", 1)[-1] for s in SCOPES[2:] if granted and s not in granted]
        email = _id_email(tok.get("id_token", ""))
        if not email:
            raise GoogleError("Google didn't say which account that was; try again")
        if not tok.get("refresh_token"):
            raise GoogleError("Google gave no lasting sign-in; send /google and allow again")
        data = self._data()
        data["accounts"][email] = {
            "access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
            "expires_at": time.time() + int(tok.get("expires_in", 3600)), "scope": tok.get("scope", granted),
            "added_at": utc_now().isoformat(timespec="seconds"),
        }
        self._save(data)
        self.store.set_setting(PENDING, [p for p in pending if p["state"] != state])
        if missing:
            raise GoogleError(f"{email} is connected, but without: {', '.join(missing)}. Send /google again and "
                              "leave every box ticked.")
        return email

    def disconnect(self, account: str) -> str:
        name = self.one(account)
        data = self._data()
        tok = data["accounts"].pop(name)
        self._save(data)
        try:
            self.http().request("POST", REVOKE_URL, data={"token": tok.get("refresh_token", "")})
        except Exception:
            pass  # removed here either way
        self._calendars.pop(name, None)
        return name

    # ---------------- Gmail ----------------

    def gmail_search(self, query: str, account: str | None = None, limit: int = 10) -> tuple[list[dict], list[str]]:
        """Emails matching a Gmail search, newest first, across accounts.
        Returns (emails, problems): one account failing doesn't hide the others."""
        limit = max(1, min(int(limit or 10), 25))
        out, problems = [], []
        for acc in self.resolve(account):
            try:
                found = self.call(acc, "GET", f"{GMAIL}/messages", params={"q": query or "in:inbox", "maxResults": limit})
                for m in found.get("messages") or []:
                    meta = self.call(acc, "GET", f"{GMAIL}/messages/{m['id']}", params={
                        "format": "metadata", "metadataHeaders": ["From", "To", "Subject", "Date"]})
                    out.append(_summary(acc, meta))
            except GoogleError as e:
                problems.append(str(e))
        out.sort(key=lambda e: e["ts"], reverse=True)
        return out[:limit], problems

    def gmail_thread(self, account: str | None, msg_id: str) -> dict:
        acc = self.one(account)
        try:
            thread = self.call(acc, "GET", f"{GMAIL}/threads/{msg_id}", params={"format": "full"})
        except GoogleError as e:
            if "said 404" not in str(e):  # not a thread id: a message's
                raise
            m = self.call(acc, "GET", f"{GMAIL}/messages/{msg_id}", params={"format": "minimal"})
            thread = self.call(acc, "GET", f"{GMAIL}/threads/{m['threadId']}", params={"format": "full"})
        return {"account": acc, "id": thread.get("id"), "messages": [_full(acc, m) for m in thread.get("messages") or []]}

    def gmail_draft(self, account: str | None, body: str, to: str | None = None, subject: str | None = None,
                    reply_to: str | None = None, cc: str | None = None) -> dict:
        acc = self.one(account)
        msg = EmailMessage()
        thread_id = None
        if reply_to:
            orig = self.call(acc, "GET", f"{GMAIL}/messages/{reply_to}", params={
                "format": "metadata", "metadataHeaders": ["From", "Reply-To", "Subject", "Message-ID", "References"]})
            h = _headers(orig)
            thread_id = orig.get("threadId")
            to = to or h.get("reply-to") or h.get("from")
            subj = h.get("subject", "")
            subject = subject or (subj if subj.lower().startswith("re:") else f"Re: {subj}")
            if h.get("message-id"):
                msg["In-Reply-To"] = h["message-id"]
                msg["References"] = " ".join(filter(None, [h.get("references"), h["message-id"]]))
        if not to:
            raise GoogleError("who is it to? give `to` (or reply_to_id for a reply)")
        msg["To"] = to
        if cc:
            msg["Cc"] = cc
        msg["Subject"] = subject or ""
        msg.set_content(body or "")
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        payload = {"message": {"raw": raw, **({"threadId": thread_id} if thread_id else {})}}
        d = self.call(acc, "POST", f"{GMAIL}/drafts", json_body=payload)
        return {"account": acc, "id": d.get("id"), "to": to, "subject": msg["Subject"]}

    def gmail_change(self, account: str | None, ids: list[str], action: str) -> int:
        changes = {
            "archive": ([], ["INBOX"]), "read": ([], ["UNREAD"]), "unread": (["UNREAD"], []),
            "star": (["STARRED"], []), "unstar": ([], ["STARRED"]), "inbox": (["INBOX"], []),
        }
        if action not in changes:
            raise GoogleError(f"action must be one of: {', '.join(changes)}")
        ids = [i for i in dict.fromkeys(ids or []) if i][:100]
        if not ids:
            raise GoogleError("no email ids given")
        add, remove = changes[action]
        self.call(self.one(account), "POST", f"{GMAIL}/messages/batchModify",
                  json_body={"ids": ids, "addLabelIds": add, "removeLabelIds": remove})
        return len(ids)

    # ---------------- Calendar ----------------

    def calendars(self, account: str) -> list[dict]:
        """The calendars he shows in Google Calendar (cached for an hour)."""
        hit = self._calendars.get(account)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        items = self.call(account, "GET", f"{CAL}/users/me/calendarList").get("items") or []
        cals = [c for c in items if c.get("selected") or c.get("primary")]
        self._calendars[account] = (time.time(), cals)
        return cals

    def events(self, start: datetime, end: datetime, account: str | None = None,
               query: str | None = None) -> tuple[list[dict], list[str]]:
        out, problems = [], []
        for acc in self.resolve(account):
            try:
                for cal in self.calendars(acc):
                    params = {"timeMin": _rfc(start), "timeMax": _rfc(end), "singleEvents": "true",
                              "orderBy": "startTime", "maxResults": 100}
                    if query:
                        params["q"] = query
                    items = self.call(acc, "GET", f"{CAL}/calendars/{quote(cal['id'], safe='')}/events",
                                      params=params).get("items") or []
                    for e in items:
                        ev = _event(acc, cal, e, self.clock)
                        if ev:
                            out.append(ev)
            except GoogleError as e:
                problems.append(str(e))
        seen, unique = set(), []
        for e in sorted(out, key=lambda e: e["start"]):
            key = e.get("ical") or e["id"]  # the same meeting on two of his calendars shows once
            if key not in seen:
                seen.add(key)
                unique.append(e)
        return unique, problems

    def add_event(self, account: str | None, title: str, start: str, end: str | None = None,
                  all_day: bool = False, location: str | None = None, notes: str | None = None) -> dict:
        acc = self.one(account)
        body: dict = {"summary": title}
        if all_day:
            first = self.clock.parse_date(start[:10])
            last = self.clock.parse_date((end or start)[:10])
            if not first or not last:
                raise GoogleError("all-day events need dates as YYYY-MM-DD")
            after = (datetime.fromisoformat(last) + timedelta(days=1)).date().isoformat()  # Google's end is exclusive
            body["start"], body["end"] = {"date": first}, {"date": after}
        else:
            s = self.clock.parse(start)
            if s is None:
                raise GoogleError(f'could not read the start "{start}"; use YYYY-MM-DDTHH:mm')
            e = self.clock.parse(end) if end else s + timedelta(hours=1)
            if e is None or e <= s:
                raise GoogleError("the end must be after the start")
            body["start"] = {"dateTime": self.clock.local(s).isoformat(), "timeZone": self.clock.tz_name}
            body["end"] = {"dateTime": self.clock.local(e).isoformat(), "timeZone": self.clock.tz_name}
        if location:
            body["location"] = location
        if notes:
            body["description"] = notes
        made = self.call(acc, "POST", f"{CAL}/calendars/primary/events", json_body=body)
        return _event(acc, {"id": "primary", "summary": "primary", "primary": True}, made, self.clock) or {}

    # ---------------- Drive ----------------

    def drive_search(self, query: str, account: str | None = None, limit: int = 10) -> tuple[list[dict], list[str]]:
        q = (query or "").replace("\\", "\\\\").replace("'", "\\'")
        out, problems = [], []
        for acc in self.resolve(account):
            try:
                found = self.call(acc, "GET", f"{DRIVE}/files", params={
                    "q": f"(name contains '{q}' or fullText contains '{q}') and trashed = false",
                    "fields": "files(id,name,mimeType,modifiedTime,size)", "pageSize": max(1, min(int(limit or 10), 25)),
                    "includeItemsFromAllDrives": "true", "supportsAllDrives": "true", "corpora": "allDrives"})
                out += [{"account": acc, **f} for f in found.get("files") or []]
            except GoogleError as e:
                problems.append(str(e))
        out.sort(key=lambda f: f.get("modifiedTime") or "", reverse=True)
        return out[: max(1, int(limit or 10))], problems

    def drive_read(self, account: str | None, file_id: str, part: int = 1) -> str:
        acc = self.one(account)
        meta = self.call(acc, "GET", f"{DRIVE}/files/{file_id}", params={
            "fields": "id,name,mimeType,size,modifiedTime", "supportsAllDrives": "true"})
        name, mime = meta.get("name") or file_id, meta.get("mimeType") or ""
        if mime in EXPORTS:
            r = self.call(acc, "GET", f"{DRIVE}/files/{file_id}/export", params={"mimeType": EXPORTS[mime]}, raw=True)
            text = r.content.decode("utf-8", errors="replace")
        elif mime.startswith("application/vnd.google-apps."):
            raise GoogleError(f"{name} is a {mime.rsplit('.', 1)[-1]}, which can't be read as text")
        else:
            if int(meta.get("size") or 0) > DRIVE_MAX_BYTES:
                raise GoogleError(f"{name} is too big to read here ({int(meta['size']) // 1_000_000} MB)")
            r = self.call(acc, "GET", f"{DRIVE}/files/{file_id}", params={"alt": "media", "supportsAllDrives": "true"},
                          raw=True)
            text = document_text(name, r.content)
            if not is_text(text):
                raise GoogleError(f"{name}: {text.strip('()')}")
        head = f"{name} ({acc}, changed {self.clock.when(meta['modifiedTime']) if meta.get('modifiedTime') else '?'})\n"
        return head + part_text(text, part)

    def status(self) -> dict:
        return {"keys": bool(self.keys()), "accounts": self.accounts(), "needs_sign_in": self.broken()}


class _InvalidGrant(GoogleError):
    pass


# ---------------- parsing Google's answers ----------------


def _json(r) -> dict:
    try:
        body = r.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _id_email(id_token: str) -> str | None:
    """The account's address from the ID token (it came straight from
    Google's token endpoint over TLS, so it isn't verified again)."""
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return None
    return claims.get("email")


def _headers(m: dict) -> dict:
    return {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers") or []}


def _who(value: str) -> str:
    """'Ann Lee <ann@x.com>' → 'Ann Lee'; a bare address stays as it is."""
    pairs = getaddresses([value or ""])
    return ", ".join(name or addr for name, addr in pairs if name or addr) or (value or "")


def _summary(account: str, m: dict) -> dict:
    h = _headers(m)
    labels = m.get("labelIds") or []
    return {
        "account": account, "id": m.get("id"), "thread": m.get("threadId"),
        "ts": int(m.get("internalDate") or 0) / 1000, "from": _who(h.get("from", "")), "subject": h.get("subject", ""),
        "snippet": html.unescape(m.get("snippet") or ""), "unread": "UNREAD" in labels,
        "inbox": "INBOX" in labels, "starred": "STARRED" in labels,
    }


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode((data or "") + "=" * (-len(data or "") % 4)).decode("utf-8", errors="replace")


def _body(payload: dict) -> tuple[str, list[str]]:
    """(the message's text, its attachment names): plain text when there is
    one, else the HTML with the tags taken out."""
    plain, rich, files = [], [], []

    def walk(p: dict) -> None:
        mime = p.get("mimeType") or ""
        if p.get("filename"):
            files.append(p["filename"])
        elif mime == "text/plain" and (p.get("body") or {}).get("data"):
            plain.append(_decode(p["body"]["data"]))
        elif mime == "text/html" and (p.get("body") or {}).get("data"):
            rich.append(_decode(p["body"]["data"]))
        for child in p.get("parts") or []:
            walk(child)

    walk(payload or {})
    text = "\n".join(plain) if plain else _strip_html("\n".join(rich))
    return text, files


def _strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    return "\n".join(" ".join(line.split()) for line in s.splitlines() if line.strip())


def _trim_quoted(text: str) -> str:
    """Drop the quoted history under a reply: the thread has those messages already."""
    cut = re.search(r"(?m)^(On .{5,200}wrote:|-{2,} ?Original Message ?-{2,}|From: .+\nSent: )", text)
    text = text[: cut.start()] if cut else text
    return "\n".join(line for line in text.splitlines() if not line.startswith(">")).strip()


def _full(account: str, m: dict) -> dict:
    s = _summary(account, m)
    h = _headers(m)
    text, files = _body(m.get("payload") or {})
    return {**s, "to": h.get("to", ""), "cc": h.get("cc", ""), "date": h.get("date", ""),
            "text": _trim_quoted(text), "files": files}


def _rfc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _event(account: str, cal: dict, e: dict, clock: Clock) -> dict | None:
    if e.get("status") == "cancelled":
        return None
    me = next((a for a in e.get("attendees") or [] if a.get("self")), None)
    if me and me.get("responseStatus") == "declined":
        return None
    start, end = e.get("start") or {}, e.get("end") or {}
    all_day = "date" in start and "dateTime" not in start
    if all_day:
        s = datetime.fromisoformat(start["date"]).replace(tzinfo=clock.tz)
        en = datetime.fromisoformat(end.get("date") or start["date"]).replace(tzinfo=clock.tz)
    else:
        s = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00"))
        en = datetime.fromisoformat((end.get("dateTime") or start["dateTime"]).replace("Z", "+00:00"))
    return {
        "account": account, "calendar": "" if cal.get("primary") else (cal.get("summary") or ""),
        "id": e.get("id"), "ical": e.get("iCalUID"), "title": e.get("summary") or "(no title)",
        "start": s.astimezone(UTC), "end": en.astimezone(UTC), "all_day": all_day,
        "location": e.get("location") or "", "meet": e.get("hangoutLink") or "",
        "response": (me or {}).get("responseStatus", ""),
    }


def _when_event(e: dict, clock: Clock) -> str:
    if e["all_day"]:
        days = (e["end"] - e["start"]).days
        first = clock.when(e["start"]).rsplit(" ", 1)[0]
        return f"{first} (all day{f', {days} days' if days > 1 else ''})"
    return f"{clock.when(e['start'])}–{clock.local(e['end']):%H:%M}"


# ---------------- Jarvis's tools ----------------


def build_google_tools(g: Google) -> list[Tool]:
    def multi() -> bool:
        return len(g.accounts()) > 1

    def tag(acc: str) -> str:
        return f"[{acc}] " if multi() else ""

    def problems_line(problems: list[str]) -> str:
        return ("\n(" + "; ".join(problems) + ")") if problems else ""

    def gmail_search(query: str = "in:inbox", account: str | None = None, limit: int = 10) -> str:
        emails, problems = g.gmail_search(query, account, limit)
        if not emails:
            return f"No emails match {query!r}." + problems_line(problems)
        lines = []
        for e in emails:
            flags = "".join(f for f, on in (("● ", e["unread"]), ("★ ", e["starred"])) if on)
            when = g.clock.when(datetime.fromtimestamp(e["ts"], UTC)) if e["ts"] else ""
            lines.append(f"{flags}{tag(e['account'])}{when} · {e['from']} · {e['subject'] or '(no subject)'} — "
                         f"{e['snippet'][:160]} (id {e['id']})")
        return "\n".join(lines) + problems_line(problems)

    def gmail_read(id: str, account: str | None = None) -> str:
        t = g.gmail_thread(account, id)
        out = []
        for m in t["messages"][-8:]:
            files = f"\nAttached: {', '.join(m['files'])}" if m["files"] else ""
            out.append(f"From {m['from']} · {m['date']}\nTo: {m['to']}" + (f"\nCc: {m['cc']}" if m["cc"] else "")
                       + f"\nSubject: {m['subject']} (id {m['id']})\n\n{m['text'][:4000]}{files}")
        skipped = len(t["messages"]) - 8
        head = f"Thread in {t['account']}" + (f" ({skipped} earlier messages not shown)" if skipped > 0 else "")
        return head + "\n\n" + "\n\n---\n\n".join(out)

    def gmail_draft(body: str, to: str | None = None, subject: str | None = None, reply_to_id: str | None = None,
                    account: str | None = None, cc: str | None = None) -> str:
        d = g.gmail_draft(account, body, to, subject, reply_to_id, cc)
        return f"Draft saved in {d['account']} Drafts (not sent): to {d['to']}, \"{d['subject']}\"."

    def gmail_update(ids: list[str], action: str, account: str | None = None) -> str:
        n = g.gmail_change(account, ids, action)
        return f"{action.capitalize()}: {n} email{'s' if n != 1 else ''}."

    def calendar_events(start: str | None = None, end: str | None = None, query: str | None = None,
                        account: str | None = None) -> str:
        s = g.clock.parse(start) if start else utc_now()
        if s is None:
            raise GoogleError(f'could not read "{start}"; use YYYY-MM-DDTHH:mm')
        e = g.clock.parse(end) if end else s + timedelta(days=7)
        if e is None or e <= s:
            raise GoogleError("end must be after start")
        events, problems = g.events(s, e, account, query)
        if not events:
            return f"Nothing in his calendar between {g.clock.when(s)} and {g.clock.when(e)}." + problems_line(problems)
        lines = []
        for ev in events[:60]:
            bits = [_when_event(ev, g.clock), ev["title"]]
            if ev["location"]:
                bits.append(ev["location"][:60])
            if ev["calendar"]:
                bits.append(f"({ev['calendar']})")
            if ev["response"] in ("needsAction", "tentative"):
                bits.append("[not accepted yet]" if ev["response"] == "needsAction" else "[maybe]")
            lines.append(tag(ev["account"]) + " · ".join(bits))
        return "\n".join(lines) + problems_line(problems)

    def calendar_add(title: str, start: str, end: str | None = None, all_day: bool = False,
                     location: str | None = None, notes: str | None = None, account: str | None = None) -> str:
        ev = g.add_event(account, title, start, end, all_day, location, notes)
        return f"Added to {ev.get('account')}'s calendar: {ev.get('title')}, {_when_event(ev, g.clock)}."

    def drive_search(query: str, account: str | None = None) -> str:
        files, problems = g.drive_search(query, account)
        if not files:
            return f"Nothing in Drive matches {query!r}." + problems_line(problems)
        return "\n".join(
            f"{tag(f['account'])}{f['name']} ({f.get('mimeType', '').rsplit('.', 1)[-1].rsplit('/', 1)[-1]}, "
            f"changed {g.clock.when(f['modifiedTime']) if f.get('modifiedTime') else '?'}) id {f['id']}"
            for f in files) + problems_line(problems)

    def drive_read(id: str, account: str | None = None, part: int = 1) -> str:
        return g.drive_read(account, id, part)

    acct = {"type": "string", "description": "which account (an address or a unique part of it, e.g. 'work'); "
                                             "omit for all"}
    one = {"type": "string", "description": "which account; omit for the first one connected"}
    return [
        Tool("gmail_search",
             "Search his email (every connected Gmail account, or one). query uses Gmail search syntax: "
             "'is:unread in:inbox', 'from:gfs newer_than:30d', 'subject:invoice has:attachment', 'is:starred'. "
             "One line per email, newest first, with its account and id (● unread, ★ starred). Open one with "
             "gmail_read.",
             {"type": "object", "properties": {"query": {"type": "string"}, "account": acct,
                                               "limit": {"type": "integer", "description": "default 10, max 25"}}},
             gmail_search, timeout=45),
        Tool("gmail_read",
             "Read an email's whole thread (every message, quoted history trimmed, attachment names). id: from "
             "gmail_search; account: the one it came from.",
             {"type": "object", "properties": {"id": {"type": "string"}, "account": one}, "required": ["id"]},
             gmail_read, timeout=45),
        Tool("gmail_draft",
             "Write an email as a draft in his Gmail Drafts. It is never sent: he sends it from Gmail. For a "
             "reply give reply_to_id (it threads under that email; to and subject come from it). Write as him, "
             "plainly, and tell him it's in Drafts.",
             {"type": "object", "properties": {
                 "body": {"type": "string"}, "to": {"type": "string"}, "subject": {"type": "string"},
                 "reply_to_id": {"type": "string"}, "cc": {"type": "string"}, "account": one},
              "required": ["body"]},
             gmail_draft, timeout=45),
        Tool("gmail_update",
             "Archive, mark read or unread, star or unstar emails (ids from gmail_search), or put back in the "
             "inbox. Only when he asks you to tidy his email.",
             {"type": "object", "properties": {
                 "ids": {"type": "array", "items": {"type": "string"}},
                 "action": {"type": "string", "enum": ["archive", "read", "unread", "star", "unstar", "inbox"]},
                 "account": one},
              "required": ["ids", "action"]},
             gmail_update, timeout=45),
        Tool("calendar_events",
             "His Google Calendar, across every connected account and calendar: events between two local times "
             "(YYYY-MM-DDTHH:mm; default now to 7 days ahead), optionally matching words. Use for what's on, "
             "whether he's free, and before planning anything into his day.",
             {"type": "object", "properties": {
                 "start": {"type": "string"}, "end": {"type": "string"},
                 "query": {"type": "string", "description": "words in the event"}, "account": acct}},
             calendar_events, timeout=45),
        Tool("calendar_add",
             "Put an event in his Google Calendar (meetings, appointments, plans with a time). Times are local "
             "YYYY-MM-DDTHH:mm; end defaults to an hour later; all_day takes dates. For a nudge to do something, "
             "use a reminder instead. account: which calendar's account (default the first connected).",
             {"type": "object", "properties": {
                 "title": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"},
                 "all_day": {"type": "boolean"}, "location": {"type": "string"}, "notes": {"type": "string"},
                 "account": one},
              "required": ["title", "start"]},
             calendar_add, timeout=45),
        Tool("drive_search",
             "Search his Google Drive (every connected account): file names and the text inside. Returns files "
             "with ids; open one with drive_read. Files on the Mac itself are behind find.",
             {"type": "object", "properties": {"query": {"type": "string"}, "account": acct}, "required": ["query"]},
             drive_search, timeout=45),
        Tool("drive_read",
             "Read a Drive file as text: Google Docs, Sheets (as CSV), Slides, PDFs, Word and Excel files. Long "
             "files come in parts: part 2, 3… for more.",
             {"type": "object", "properties": {"id": {"type": "string"}, "account": one,
                                               "part": {"type": "integer"}}, "required": ["id"]},
             drive_read, timeout=60),
    ]
