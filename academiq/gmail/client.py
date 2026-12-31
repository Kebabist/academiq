"""Gmail API access for academiq workers.

Token format (~/.config/academiq/google_token.json by default):
    {"token": "...", "refresh_token": "...", "token_uri": "https://oauth2...",
     "client_id": "...", "client_secret": "...", "scopes": [...]}

Create it with:  academiq setup-gmail --client-secret ~/client_secret.json
Requires the "gmail" optional dependency group: pip install academiq[gmail].
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
from email.mime.text import MIMEText
from pathlib import Path

# Least privilege: read replies + create drafts only. Do not request gmail.modify.
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
]


class GmailUnavailable(RuntimeError):
    """Raised when Gmail features can't run (no deps, no token, API error)."""


_ALLOWED_SCOPES = frozenset(SCOPES)


def _validate_scopes(raw_scopes) -> list[str]:
    """Fail closed when Gmail scopes are missing, malformed, or exceed least privilege."""
    if not isinstance(raw_scopes, (list, tuple, set)) or not raw_scopes:
        raise GmailUnavailable(
            "Gmail credentials are missing valid OAuth scopes. Re-run: academiq setup-gmail"
        )
    cleaned: list[str] = []
    for item in raw_scopes:
        if not isinstance(item, str) or not item.strip():
            raise GmailUnavailable(
                "Gmail credentials contain an invalid scope entry. Re-run: academiq setup-gmail"
            )
        cleaned.append(item.strip())
    unexpected = sorted(set(cleaned) - _ALLOWED_SCOPES)
    if unexpected:
        raise GmailUnavailable(
            "Gmail credentials include unexpected scopes beyond least privilege. Re-run: academiq setup-gmail"
        )
    return cleaned


def _require_google_libs():
    try:
        from googleapiclient.discovery import build  # noqa: F401
        from google.oauth2.credentials import Credentials  # noqa: F401
        from google.auth.transport.requests import Request  # noqa: F401
    except ImportError as e:
        raise GmailUnavailable(
            "Google libraries not installed. Run: pip install academiq[gmail]"
        ) from e


def _require_oauth_libs():
    _require_google_libs()
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow  # noqa: F401
    except ImportError as e:
        raise GmailUnavailable(
            "Google OAuth setup libraries not installed. Run: pip install academiq[gmail]"
        ) from e


def load_token(token_path: str | Path | None = None) -> dict:
    p = Path(token_path).expanduser() if token_path else _default_token_path()
    if not p.exists():
        raise GmailUnavailable(
            f"Gmail token not found at {p}. Run: academiq setup-gmail")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_token(data: dict, token_path: str | Path | None = None) -> Path:
    p = Path(token_path).expanduser() if token_path else _default_token_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    # Write atomically with owner-only permissions on POSIX (use NTFS ACLs on Windows).
    fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, p)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return p


def _default_token_path() -> Path:
    from .. import paths
    return paths.default_token_path()


def get_service(token_path: str | Path | None = None):
    """Build an authenticated gmail v1 service, refreshing if needed."""
    _require_google_libs()
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    tp = Path(token_path).expanduser() if token_path else _default_token_path()
    data = load_token(tp)
    scopes = _validate_scopes(data.get("scopes"))
    creds = Credentials(
        token=data.get("token"),
        refresh_token=data.get("refresh_token"),
        token_uri=data.get("token_uri"),
        client_id=data.get("client_id"),
        client_secret=data.get("client_secret"),
        scopes=scopes,
    )
    if not creds.valid and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as exc:
            raise GmailUnavailable(f"Failed to refresh Gmail credentials: {exc}") from exc
        data["token"] = creds.token
        if getattr(creds, "expiry", None):
            data["expiry"] = creds.expiry.isoformat()
        try:
            save_token(data, tp)
        except OSError:
            raise GmailUnavailable(
                "Failed to persist refreshed Gmail token. Check folder permissions and available disk space."
            ) from None
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


# --- high-level operations ---------------------------------------------------


def search_message_ids(service, query: str, *, max_results: int = 50,
                       max_pages: int = 10) -> list[str]:
    ids: list[str] = []
    page_token: str | None = None
    pages = 0
    cap = max(1, int(max_results))
    while len(ids) < cap and pages < max(1, int(max_pages)):
        remaining = cap - len(ids)
        kwargs: dict = {"userId": "me", "q": query, "maxResults": min(remaining, 100)}
        if page_token:
            kwargs["pageToken"] = page_token
        resp = service.users().messages().list(**kwargs).execute()
        ids.extend(m["id"] for m in resp.get("messages", []) if m.get("id"))
        page_token = resp.get("nextPageToken")
        pages += 1
        if not page_token:
            break
    if page_token:
        print(f"warning: Gmail search truncated at {len(ids)} message(s) after {pages} page(s).", flush=True)
    return ids[:cap]


def get_message(service, msg_id: str) -> dict:
    """Full message dict: id, threadId, headers (dict), body_text."""
    msg = service.users().messages().get(
        userId="me", id=msg_id, format="full").execute()
    headers = {}
    for h in msg.get("payload", {}).get("headers", []):
        headers[h["name"].lower()] = h["value"]

    body_text = ""
    parts = [msg.get("payload", {})]
    while parts:
        part = parts.pop(0)
        if part.get("parts"):
            parts.extend(part["parts"])
        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")
        if data and mime.startswith("text/"):
            decoded = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
            if mime == "text/plain":
                body_text = decoded
                break
            if not body_text:
                body_text = decoded
    if not body_text and msg.get("snippet"):
        body_text = msg["snippet"]
    return {"id": msg["id"], "thread_id": msg.get("threadId"),
            "headers": headers, "body_text": body_text}


def create_draft(service, to: str, subject: str, body: str) -> str:
    """Create a Gmail draft; returns the draft id."""
    message = MIMEText(body)
    message["to"] = to
    message["subject"] = subject
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    draft = service.users().drafts().create(
        userId="me", body={"message": {"raw": raw}}).execute()
    return draft["id"]


# --- first-time setup ------------------------------------------------------------


def run_oauth_flow(client_secret_path: str | Path,
                   token_path: str | Path | None = None) -> Path:
    """Interactive OAuth consent flow. Saves token JSON and returns its path."""
    _require_oauth_libs()
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(
        str(Path(client_secret_path).expanduser()), SCOPES)
    creds = flow.run_local_server(port=0)
    granted_scopes = _validate_scopes(getattr(creds, "scopes", None))
    data = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": granted_scopes,
    }
    try:
        return save_token(data, token_path)
    except OSError:
        raise GmailUnavailable(
            "Failed to persist Gmail token. Check folder permissions and available disk space."
        ) from None
