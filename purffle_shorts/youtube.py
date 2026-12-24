"""YouTube Data API v3: OAuth (token.json), resumable uploads with retries, scheduled publishing,
AI-content disclosure, playlists and quota awareness."""

from __future__ import annotations

import logging
import os
import pickle
import random
import shutil
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path

from .config import Settings
from .analytics import ANALYTICS_SCOPE

log = logging.getLogger("purffle")

SCOPE_UPLOAD = "https://www.googleapis.com/auth/youtube.upload"
SCOPE_MANAGE = "https://www.googleapis.com/auth/youtube"
SCOPE_READONLY = "https://www.googleapis.com/auth/youtube.readonly"
RETRY_STATUS = {500, 502, 503, 504}

# ``invalid_grant`` from Google's OAuth2 token endpoint means the refresh token
# is revoked, expired, or belongs to a different client. It is permanent: no
# amount of retrying will obtain a new access token. Only a fresh interactive
# authorization flow (``purffle-shorts auth``) can repair it.
_INVALID_GRANT = "invalid_grant"

# Internal-only template strings that must never reach a public video.
# Legitimate scientific dates, measurements and times (e.g. "66 million years
# ago", "2 billion years", "09:00 IST" in a story context) are intentionally
# NOT rejected here — only the slot/publish scheduling boilerplate.
_INTERNAL_METADATA_MARKERS = (
    "curioStick short — slot",
    "curioStick short - slot",
    "scheduled to go public",
)

_lock = threading.Lock()


def assert_public_metadata(title: str, description: str) -> None:
    """Reject title/description that contains internal-only template text.

    Called immediately before the YouTube API request so an internal slot /
    publish-time line can never be published publicly. Scientific dates and
    times (e.g. "66 million years ago", "2 billion years") are allowed; only
    the scheduling boilerplate is blocked.
    """
    haystack = f"\n{title}\n{description}\n".lower()
    for marker in _INTERNAL_METADATA_MARKERS:
        if marker.lower() in haystack:
            raise ValueError(
                "Refusing to upload: metadata contains internal-only text that "
                f"must not be public: {marker!r}")


def find_existing_video(yt, marker: str) -> str | None:
    """Check whether the authorized channel already has a video matching ``marker``.

    Used as a cross-runner idempotency net: if a slot's video is already on YouTube
    (and the history database did not carry over to this runner), we do not re-upload.
    Any failure is surfaced so callers cannot upload without the duplicate check.
    """
    from googleapiclient.errors import HttpError
    try:
        resp = yt.search().list(part="id,snippet", forMine=True, type="video",
                                q=marker, maxResults=5).execute()
        items = resp.get("items") or []
        marker_folded = marker.casefold()
        for item in items:
            snippet = item.get("snippet") or {}
            searchable = f"{snippet.get('title', '')}\n{snippet.get('description', '')}".casefold()
            if marker_folded in searchable:
                return item["id"]["videoId"]
    except HttpError as e:
        if e.resp.status in (401, 403):
            raise NotAuthorized(
                "YouTube duplicate search is unauthorized. Reauthorize with the "
                "youtube.readonly scope by running `python -m purffle_shorts auth`."
            ) from e
        raise RuntimeError(f"YouTube duplicate search failed (HTTP {e.resp.status}).") from e
    except Exception as e:  # pragma: no cover - network/auth hiccups
        raise RuntimeError(f"YouTube duplicate search failed: {e}") from e


class QuotaExceeded(RuntimeError):
    pass


class NotAuthorized(RuntimeError):
    pass


def scopes_for(settings: Settings) -> list[str]:
    return [SCOPE_UPLOAD, SCOPE_READONLY] + ([SCOPE_MANAGE] if settings.playlist_id else [])


def auth_scopes(settings: Settings) -> list[str]:
    """Everything the current settings will need; asked for once by the `auth` command.

    The Analytics feedback loop (channel/video engagement, traffic sources,
    retention) needs yt-analytics.readonly and is requested with every
    authorization so the token can never silently lose it. Refresh alone never
    adds scopes, so the user must re-run `purffle-shorts auth` (or reauthorize)
    once to grant it; later refreshes are unattended.
    """
    extra = [ANALYTICS_SCOPE]
    return list(dict.fromkeys(scopes_for(settings) + extra))


def _load_legacy_pickle():
    """PurffleShorts 1.x stored credentials in token.pickle; migrate them once to token.json."""
    p = Path("token.pickle")
    if not p.exists():
        return None
    try:
        with open(p, "rb") as f:
            return pickle.load(f)  # file written by this app on this machine
    except Exception as e:
        log.warning("Could not read legacy token.pickle: %s", e)
        return None


def _backup_existing_token(token: Path) -> None:
    """Back up an existing token file before replacement, without exposing contents.

    The backup is a plain copy (original is preserved). Contents are never logged
    or printed.
    """
    if token.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = token.with_name(f"{token.name}.bak.{stamp}")
        try:
            shutil.copy2(token, backup)
            log.info("Existing token backed up to %s", backup.name)
        except OSError as e:
            log.warning("Could not back up existing token file: %s", e)


def _run_interactive_flow(secrets: Path, scopes: list[str]):
    """Run an interactive OAuth authorization-code flow for local environments.

    Uses ``run_local_server()`` to start a local HTTP server, open the
    authorization URL in the browser, and capture the callback response.

    Uses PKCE with state validation. Never prints or logs authorization codes,
    access tokens, refresh tokens, client secrets, or complete credential JSON.
    """
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(secrets), scopes)

    # run_local_server starts a local HTTP server on 127.0.0.1 with an
    # ephemeral port, opens the browser to the authorization URL, and
    # captures the redirect callback from Google to exchange the
    # authorization code for credentials. The redirect_uri is automatically
    # included in the authorization URL by the library.
    creds = flow.run_local_server(
        host="127.0.0.1",
        port=0,
        open_browser=True,
    )

    if not creds.refresh_token:
        raise NotAuthorized(
            "Google did not issue a refresh token. This can happen if you already "
            "authorized this OAuth client before (Google issues refresh tokens only "
            "on first grant) or if the client is not configured as a Desktop app in "
            "Google Cloud Console. Revoke the client in your Google Account "
            "permissions (myaccount.google.com/permissions), then run "
            "'purffle-shorts auth' again."
        )

    return creds


def get_credentials(settings: Settings, interactive: bool = True, extra_scopes: list[str] | None = None):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    scopes = list(dict.fromkeys(scopes_for(settings) + list(extra_scopes or [])))
    token = Path(settings.token_file)
    creds = None
    failure_reason = ""

    if token.exists():
        # Read as utf-8-sig so a leading BOM (e.g. from PowerShell Get-Content
        # piped into `gh secret set`) does not make a valid token look malformed.
        try:
            import json
            data = token.read_text(encoding="utf-8-sig")
            creds = Credentials.from_authorized_user_info(json.loads(data))
        except (ValueError, json.JSONDecodeError) as e:  # malformed token JSON
            failure_reason = f"token file '{token.name}' is malformed ({e}); "
            import time
            backup_name = f"{token.name}.bak.malformed.{int(time.time())}"
            backup = token.parent / backup_name
            try:
                token.rename(backup)
                log.warning("Quarantined malformed token file to %s", backup_name)
            except OSError as e:
                log.warning("Could not quarantine malformed token file: %s", e)
            creds = None
    else:
        creds = _load_legacy_pickle()

    if creds is not None and not creds.has_scopes(scopes):
        log.info("Saved YouTube authorization lacks required scopes; asking again")
        failure_reason += f"token lacks required scopes ({', '.join(scopes)}); "
        creds = None

    if creds is not None and not creds.valid and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            err_text = str(e).lower()
            if _INVALID_GRANT in err_text:
                failure_reason += "refresh token revoked (invalid_grant); code cannot repair this — "
                log.error(
                    "YouTube refresh token is revoked or invalid (invalid_grant). "
                    "Re-authorization is required: run 'purffle-shorts auth' with credentials.json, "
                    "then paste the new token.json into the YOUTUBE_TOKEN_JSON GitHub Actions secret. "
                    "Code cannot repair a revoked refresh token."
                )
            else:
                failure_reason += f"token refresh failed ({e}); "
                log.warning("Refreshing YouTube token failed (%s); re-authorization needed", e)
            creds = None
        except Exception as e:
            failure_reason += f"token refresh failed ({e}); "
            log.warning("Refreshing YouTube token failed (%s); re-authorization needed", e)
            creds = None

    if creds is None or not creds.valid:
        if not interactive:
            hint = failure_reason.rstrip("; ") if failure_reason else "no valid credentials"
            raise NotAuthorized(
                f"YouTube is not authorized ({hint}). Run:  purffle-shorts auth"
            )
        secrets = Path(settings.client_secrets)
        if not secrets.exists():
            raise NotAuthorized(
                f"{secrets} not found. Create an OAuth client (Desktop app) in Google Cloud Console with the "
                "YouTube Data API v3 enabled, download its JSON as credentials.json, then run the auth command.")
        creds = _run_interactive_flow(secrets, scopes)
    _backup_existing_token(token)
    token.write_text(creds.to_json(), encoding="utf-8")
    try:
        os.chmod(token, 0o600)
    except OSError:
        pass
    return creds


def service(settings: Settings, interactive: bool = True, extra_scopes: list[str] | None = None):
    from googleapiclient.discovery import build
    creds = get_credentials(settings, interactive, extra_scopes)
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def _tz(settings: Settings):
    if settings.timezone:
        from zoneinfo import ZoneInfo
        return ZoneInfo(settings.timezone)
    return datetime.now().astimezone().tzinfo


def next_publish_slot(settings: Settings, taken: list[str], now: datetime | None = None) -> datetime | None:
    """Next free PUBLISH_TIMES slot (local time) at least 15 minutes from now, skipping taken ones."""
    if not settings.publish_times:
        return None
    tz = _tz(settings)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    slots = []
    for t in settings.publish_times:
        try:
            hh, mm = (int(x) for x in t.split(":"))
            slots.append(dtime(hh, mm))
        except ValueError:
            log.warning("Ignoring bad PUBLISH_TIMES entry %r (use HH:MM)", t)
    taken_set = {x for x in taken if x}
    for day in range(0, 60):
        date = (now + timedelta(days=day)).date()
        for slot in sorted(slots):
            cand = datetime.combine(date, slot, tzinfo=tz)
            if cand < now + timedelta(minutes=15):
                continue
            iso = to_rfc3339(cand)
            if iso not in taken_set:
                return cand
    return None


def to_rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_body(settings: Settings, title: str, description: str, tags: list[str], category_id: str,
               language: str, publish_at: datetime | None = None) -> dict:
    status = {
        "privacyStatus": "private" if publish_at else settings.privacy,
        "selfDeclaredMadeForKids": settings.made_for_kids,
        "embeddable": True,
    }
    if settings.synthetic_media:
        status["containsSyntheticMedia"] = True
    if publish_at:
        status["publishAt"] = to_rfc3339(publish_at)
    return {
        "snippet": {
            "title": title[:100],
            "description": description[:4900],
            "tags": tags,
            "categoryId": category_id,
            "defaultLanguage": language,
            "defaultAudioLanguage": language,
        },
        "status": status,
    }


def upload(settings: Settings, video: Path, body: dict) -> dict:
    """Resumable upload with exponential backoff. Returns the API video resource."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    with _lock:  # one upload at a time; the API client is not thread-safe
        yt = service(settings, interactive=False)
        media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
        response, retry, last_pct = None, 0, -1
        while response is None:
            try:
                status, response = request.next_chunk()
                if status:
                    pct = int(status.progress() * 100)
                    if pct >= last_pct + 25:
                        log.info("Upload %d%%", pct)
                        last_pct = pct
            except HttpError as e:
                text = str(e)
                # quotaExceeded comes as a 403 and uploadLimitExceeded as a 400; both clear at midnight Pacific
                if "quotaExceeded" in text or "uploadLimitExceeded" in text:
                    raise QuotaExceeded(text) from e
                if e.resp.status not in RETRY_STATUS:
                    raise
                retry += 1
            except (ConnectionError, TimeoutError, OSError) as e:
                log.warning("Upload connection error: %s", e)
                retry += 1
            else:
                continue
            if retry > 8:
                raise RuntimeError("Upload failed after 8 retries")
            wait = min(64, 2 ** retry) + random.random()
            log.warning("Upload retry %d in %.0fs", retry, wait)
            time.sleep(wait)

        if settings.playlist_id and response.get("id"):
            try:
                yt.playlistItems().insert(part="snippet", body={"snippet": {
                    "playlistId": settings.playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": response["id"]}}}).execute()
            except Exception as e:
                log.warning("Could not add video to playlist %s: %s", settings.playlist_id, e)
        return response
