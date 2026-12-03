"""Reels-only publishing through Instagram's Facebook Login Graph API."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re  # ADD: needed for CloudinaryConfig validation
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests

from .config import Settings
from .pipeline import Result

log = logging.getLogger("purffle")

API_VERSION = "v27.0"
API_BASE = f"https://graph.facebook.com/{API_VERSION}"
MAX_CLOUDINARY_SIMPLE_UPLOAD_BYTES: int = 100 * 1024 * 1024  # 100 MB
EXPECTED_USERNAME = "curiostickfacts"
REQUIRED_PERMISSIONS = {
    "instagram_basic",
    "instagram_content_publish",
    "pages_read_engagement",
    "pages_show_list",
}
PUBLISH_UNKNOWN_STATES = {"publishing", "publish_unknown", "published_unreconciled", "container_creation_unknown"}


class InstagramError(RuntimeError):
    """A safe, user-facing Instagram or R2 integration error."""


class MetaAPIError(InstagramError):
    def __init__(self, message: str, *, status_code: int | None = None, error_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code

    @property
    def is_rate_limit(self) -> bool:
        return self.status_code == 429 or self.error_code in {4, 17, 32, 613}


class ContainerFailedError(InstagramError):
    """Meta definitively rejected a media container."""


@dataclass(frozen=True)
class InstagramConfig:
    app_id: str | None
    app_secret: str | None
    access_token: str | None
    user_id: str | None = None
    expected_username: str = EXPECTED_USERNAME

    @classmethod
    def from_env(cls) -> InstagramConfig:
        return cls(
            app_id=os.getenv("INSTAGRAM_APP_ID") or None,
            app_secret=os.getenv("INSTAGRAM_APP_SECRET") or None,
            access_token=os.getenv("INSTAGRAM_ACCESS_TOKEN") or None,
            user_id=os.getenv("INSTAGRAM_USER_ID") or None,
        )

    def missing_variables(self) -> list[str]:
        required = {
            "INSTAGRAM_APP_ID": self.app_id,
            "INSTAGRAM_APP_SECRET": self.app_secret,
            "INSTAGRAM_ACCESS_TOKEN": self.access_token,
        }
        return [name for name, value in required.items() if not value]


def _first_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value and value.strip():
            return value.strip()
    return None


@dataclass(frozen=True)
class R2Config:
    account_id: str | None
    access_key_id: str | None
    secret_access_key: str | None
    bucket: str | None
    public_base_url: str | None
    endpoint_url: str | None = None

    @classmethod
    def from_env(cls) -> R2Config:
        return cls(
            account_id=_first_env("CLOUDFLARE_R2_ACCOUNT_ID", "R2_ACCOUNT_ID"),
            access_key_id=_first_env("R2_ACCESS_KEY", "CLOUDFLARE_R2_ACCESS_KEY_ID", "R2_ACCESS_KEY_ID"),
            secret_access_key=_first_env("R2_SECRET_KEY", "CLOUDFLARE_R2_SECRET_ACCESS_KEY", "R2_SECRET_ACCESS_KEY"),
            bucket=_first_env("CLOUDFLARE_R2_BUCKET", "CLOUDFLARE_R2_BUCKET_NAME", "R2_BUCKET", "R2_BUCKET_NAME"),
            public_base_url=_first_env("R2_PUBLIC_URL", "CLOUDFLARE_R2_PUBLIC_URL", "R2_PUBLIC_BASE_URL"),
            endpoint_url=_first_env("R2_ENDPOINT", "CLOUDFLARE_R2_ENDPOINT_URL", "R2_ENDPOINT_URL"),
        )

    def missing_variables(self) -> list[str]:
        missing = []
        if not self.access_key_id:
            missing.append("R2_ACCESS_KEY (or CLOUDFLARE_R2_ACCESS_KEY_ID)")
        if not self.secret_access_key:
            missing.append("R2_SECRET_KEY (or CLOUDFLARE_R2_SECRET_ACCESS_KEY)")
        if not self.bucket:
            missing.append("CLOUDFLARE_R2_BUCKET (or R2_BUCKET)")
        if not self.public_base_url:
            missing.append("R2_PUBLIC_URL (or CLOUDFLARE_R2_PUBLIC_URL)")
        if not self.endpoint_url and not self.account_id:
            missing.append("R2_ENDPOINT (or CLOUDFLARE_R2_ACCOUNT_ID)")
        return missing

    @property
    def endpoint(self) -> str | None:
        if self.endpoint_url:
            return self.endpoint_url.rstrip("/")
        if self.account_id:
            return f"https://{self.account_id}.r2.cloudflarestorage.com"
        return None


@dataclass(frozen=True)
class CloudinaryConfig:
    cloud_name: str | None
    api_key: str | None
    api_secret: str | None

    @classmethod
    def from_env(cls) -> CloudinaryConfig:
        return cls(
            cloud_name=_first_env("CLOUDINARY_CLOUD_NAME"),
            api_key=_first_env("CLOUDINARY_API_KEY"),
            api_secret=_first_env("CLOUDINARY_API_SECRET"),
        )

    def missing_variables(self) -> list[str]:
        values = {
            "CLOUDINARY_CLOUD_NAME": self.cloud_name,
            "CLOUDINARY_API_KEY": self.api_key,
            "CLOUDINARY_API_SECRET": self.api_secret,
        }
        return [name for name, value in values.items() if not value]


@dataclass(frozen=True)
class ReadinessCheck:
    name: str
    ok: bool | None
    detail: str


@dataclass
class PublishResult:
    ok: bool
    media_id: str | None = None
    permalink: str | None = None
    error: str = ""

    def __bool__(self) -> bool:
        return self.ok


class R2Uploader:
    def __init__(self, config: R2Config, client=None):
        self.config = config
        self._client = client

    def _s3(self):
        if self._client is None:
            if self.config.missing_variables():
                raise InstagramError("R2 is not configured; missing " + ", ".join(self.config.missing_variables()))
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:
                raise InstagramError("Cloudflare R2 support requires boto3; install the project dependencies.") from exc

            self._client = boto3.client(
                "s3",
                endpoint_url=self.config.endpoint,
                region_name="auto",
                aws_access_key_id=self.config.access_key_id,
                aws_secret_access_key=self.config.secret_access_key,
                config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"}),
            )
        return self._client

    def verify_bucket(self) -> None:
        try:
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError as exc:
            raise InstagramError("Cloudflare R2 support requires boto3; install the project dependencies.") from exc

        try:
            self._s3().head_bucket(Bucket=self.config.bucket)
        except (BotoCoreError, ClientError, OSError) as exc:
            code = _r2_error_code(exc)
            raise InstagramError(f"Cloudflare R2 bucket check failed ({code}).") from exc

    def upload_video(self, video: Path, key: str) -> int:
        try:
            from boto3.exceptions import S3UploadFailedError
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError as exc:
            raise InstagramError("Cloudflare R2 support requires boto3; install the project dependencies.") from exc

        try:
            client = self._s3()
            client.upload_file(
                str(video),
                self.config.bucket,
                key,
                ExtraArgs={"ContentType": "video/mp4", "CacheControl": "public, max-age=86400"},
            )
            head = client.head_object(Bucket=self.config.bucket, Key=key)
        except (BotoCoreError, ClientError, OSError, S3UploadFailedError) as exc:
            code = _r2_error_code(exc)
            raise InstagramError(f"Cloudflare R2 video upload failed ({code}).") from exc

        uploaded_size = head.get("ContentLength")
        if uploaded_size != video.stat().st_size:
            raise InstagramError(
                f"Cloudflare R2 upload verification failed: expected {video.stat().st_size} bytes, "
                f"found {uploaded_size!r}."
            )
        return uploaded_size


def _r2_error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error", {})
        if isinstance(error, dict) and error.get("Code"):
            return str(error["Code"])
    return type(exc).__name__


def _safe_detail(message: str, config: InstagramConfig) -> str:
    safe = message
    for secret in (config.access_token, config.app_secret):
        if secret:
            safe = safe.replace(secret, "[redacted]")
    return safe


def _validate_public_base_url(value: str | None) -> str:
    if not value:
        raise InstagramError("Cloudflare R2 public URL is not configured.")
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise InstagramError("Cloudflare R2 public URL must be an HTTPS URL without embedded credentials.")
    if parsed.query or parsed.fragment:
        raise InstagramError("Cloudflare R2 public URL must not contain query or fragment strings.")
    return value.rstrip("/") + "/"


def _validate_cloudinary_url(url: str) -> None:
    """Validate that a Cloudinary secure_url has the expected format."""
    if not url.startswith("https://res.cloudinary.com/"):
        raise InstagramError("Cloudinary secure URL must use HTTPS; got HTTP instead.")
    # Cloudinary URLs have format: https://res.cloudinary.com/{cloud_name}/video/...
    # or .../upload/v1/...
    parsed = urlparse(url)
    path = parsed.path
    # Accept paths like /video/, /upload/, /video/upload/, /upload/v1/, etc.
    # The cloud name is always the first path component
    path_parts = [p for p in path.split("/") if p]
    if len(path_parts) < 2:
        raise InstagramError(f"Cloudinary secure URL has invalid path: {url}")
    # Check that the media path components exist (cloud_name, then video/upload)
    if path_parts[1] not in ("video", "upload"):
        raise InstagramError(f"Cloudinary secure URL missing video/upload path: {url}")


def _public_video_url(config: R2Config, key: str) -> str:
    base = _validate_public_base_url(config.public_base_url)
    return urljoin(base, quote(key, safe="/"))


def _response_message(response: requests.Response) -> tuple[str, int | None]:
    try:
        data = response.json()
    except requests.exceptions.JSONDecodeError:
        return f"HTTP {response.status_code}", None
    error = data.get("error", {}) if isinstance(data, dict) else {}
    if not isinstance(error, dict):
        error = {}
    code = error.get("code")
    try:
        parsed_code = int(code) if code is not None else None
    except (TypeError, ValueError):
        parsed_code = None
    message = str(error.get("message") or f"HTTP {response.status_code}")
    return message, parsed_code


@contextmanager
def _state_lock(path: Path):
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InstagramError(f"Instagram publishing state is unreadable: {path.name}") from exc
    if not isinstance(state, dict):
        raise InstagramError(f"Instagram publishing state is invalid: {path.name}")
    return state


def _save_state(path: Path, state: dict) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False
        ) as handle:
            temp_name = handle.name
            json.dump(state, handle, ensure_ascii=True, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if temp_name and Path(temp_name).exists():
            Path(temp_name).unlink()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_reel(video: Path) -> tuple[str, int]:
    from . import ffmpeg

    if not video.is_file():
        raise InstagramError(f"Reel video does not exist: {video}")
    size = video.stat().st_size
    if size <= 0:
        raise InstagramError("Reel video is empty.")
    if size > 300 * 1024 * 1024:
        raise InstagramError(f"Reel video exceeds Meta's 300 MB limit ({size} bytes).")
    try:
        info = ffmpeg.probe(video)
    except (ffmpeg.FFmpegError, OSError) as exc:
        raise InstagramError(f"Reel video cannot be decoded by FFprobe: {type(exc).__name__}.") from exc
    width, height = info.get("width", 0), info.get("height", 0)
    duration = info.get("duration", 0)
    if not info.get("has_video") or not width or not height:
        raise InstagramError("Reel video has no decodable video stream or dimensions.")
    if height <= width:
        raise InstagramError(f"Reel video must be portrait; detected {width}x{height}.")
    if width > 1920:
        raise InstagramError(f"Reel video width exceeds Meta's 1920 px maximum ({width} px).")
    if not isinstance(duration, (int, float)) or not 3 <= duration <= 900:
        raise InstagramError(f"Reel duration must be between 3 seconds and 15 minutes; detected {duration!r}.")
    return _sha256_file(video), size


def _caption(result: Result) -> str:
    meta_path = result.folder / "metadata.json" if result.folder else None
    metadata = {}
    if meta_path and meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                metadata = loaded
        except (OSError, json.JSONDecodeError):
            log.warning("Could not read Instagram caption metadata from %s; using the video title.", meta_path)
    title = str(metadata.get("title") or result.title or "").strip()
    description = str(metadata.get("description") or "").strip()
    tags = metadata.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    caption = "\n\n".join(part for part in (title, description, " ".join(map(str, tags))) if part)
    return caption[:2200]


class InstagramPublisher:
    def __init__(
        self,
        config: InstagramConfig,
        r2_config: R2Config,
        *,
        session: requests.Session | None = None,
        s3_client=None,
        video_host: str = "r2",
        cloudinary_config: CloudinaryConfig | None = None,
        sleep=time.sleep,
        monotonic=time.monotonic,
        wall_clock=time.time,
        poll_interval: int = 60,
        processing_timeout: int = 300,
        max_schedule_wait: int = 300,
    ):
        self.config = config
        self.r2_config = r2_config
        self.session = session or requests.Session()
        self.video_host = video_host
        if video_host == "cloudinary":
            self.cloudinary_uploader = CloudinaryUploader(cloudinary_config or CloudinaryConfig.from_env(), session=self.session)
            self.uploader = None  # type: ignore[assignment]
        else:
            self.uploader = R2Uploader(r2_config, client=s3_client)
            self.cloudinary_uploader = None  # type: ignore[assignment]
        self.sleep = sleep
        self.monotonic = monotonic
        self.wall_clock = wall_clock
        self.poll_interval = poll_interval
        self.processing_timeout = processing_timeout
        self.max_schedule_wait = max_schedule_wait
        self.account_id: str | None = None
        self.page_id: str | None = None

    def _api_request(self, method: str, endpoint: str, *, params=None, data=None, access_token=None) -> dict:
        url = f"{API_BASE}/{endpoint.lstrip('/')}"
        token = access_token or self.config.access_token
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        attempts = 3 if method.upper() == "GET" else 1
        for attempt in range(attempts):
            try:
                response = self.session.request(
                    method.upper(), url, params=params, data=data, headers=headers, timeout=30
                )
            except requests.RequestException as exc:
                if attempt + 1 < attempts and method.upper() == "GET":
                    self.sleep(2**attempt)
                    continue
                raise MetaAPIError(f"Meta {method.upper()} {endpoint} network failure ({type(exc).__name__}).") from exc
            if method.upper() == "GET" and response.status_code in {429, 500, 502, 503, 504}:
                if attempt + 1 < attempts:
                    retry_after = response.headers.get("Retry-After", "")
                    try:
                        delay = min(5, max(0, float(retry_after)))
                    except ValueError:
                        delay = 2**attempt
                    self.sleep(delay)
                    continue
            if response.status_code >= 400:
                message, code = _response_message(response)
                detail = _safe_detail(message, self.config)
                raise MetaAPIError(
                    f"Meta {method.upper()} {endpoint} failed (HTTP {response.status_code}"
                    f"{f', code {code}' if code is not None else ''}): {detail}",
                    status_code=response.status_code,
                    error_code=code,
                )
            try:
                payload = response.json()
            except requests.exceptions.JSONDecodeError as exc:
                raise MetaAPIError(f"Meta {method.upper()} {endpoint} returned invalid JSON.") from exc
            if not isinstance(payload, dict):
                raise MetaAPIError(f"Meta {method.upper()} {endpoint} returned an invalid response.")
            if "error" in payload:
                error = payload["error"]
                message = (
                    str(error.get("message", "Unknown Graph API error")) if isinstance(error, dict) else str(error)
                )
                code = error.get("code") if isinstance(error, dict) else None
                raise MetaAPIError(
                    f"Meta {method.upper()} {endpoint} failed: {_safe_detail(message, self.config)}",
                    status_code=response.status_code,
                    error_code=code if isinstance(code, int) else None,
                )
            return payload
        raise MetaAPIError(f"Meta {method.upper()} {endpoint} exhausted its retry limit.")

    def _page_accounts(self) -> list[dict]:
        pages = []
        after = None
        for _ in range(5):
            params = {
                "fields": "id,name,tasks,instagram_business_account{id,username}",
                "limit": 100,
            }
            if after:
                params["after"] = after
            payload = self._api_request("GET", "me/accounts", params=params)
            data = payload.get("data", [])
            if isinstance(data, list):
                pages.extend(page for page in data if isinstance(page, dict))
            cursors = payload.get("paging", {}).get("cursors", {}) if isinstance(payload.get("paging"), dict) else {}
            after = cursors.get("after") if isinstance(cursors, dict) else None
            if not after or not data:
                break
        return pages

    def _check_meta(self) -> list[ReadinessCheck]:
        checks: list[ReadinessCheck] = []
        missing = self.config.missing_variables()
        if missing:
            return [ReadinessCheck("Meta configuration", False, "Missing " + ", ".join(missing))]

        app_access_token = f"{self.config.app_id}|{self.config.app_secret}"
        try:
            debug = self._api_request(
                "GET",
                "debug_token",
                params={"input_token": self.config.access_token},
                access_token=app_access_token,
            ).get("data", {})
        except MetaAPIError as exc:
            return [ReadinessCheck("Meta token", False, str(exc))]

        if not isinstance(debug, dict) or not debug.get("is_valid"):
            return [
                ReadinessCheck("Meta token", False, "Meta reports that the configured token is invalid or revoked.")
            ]
        if str(debug.get("app_id", "")) != str(self.config.app_id):
            return [ReadinessCheck("Meta token", False, "Token is not issued to the configured Meta application.")]
        now = int(time.time())
        expires_at = debug.get("expires_at")
        if not isinstance(expires_at, (int, float)) or (expires_at > 0 and expires_at <= now):
            checks.append(ReadinessCheck("Token expiry", False, "Meta did not confirm an unexpired access token."))
        else:
            expiry_detail = (
                "does not expire" if expires_at == 0 else datetime.fromtimestamp(expires_at, timezone.utc).isoformat()
            )
            checks.append(ReadinessCheck("Token expiry", True, f"valid until {expiry_detail}"))
        data_access_expires_at = debug.get("data_access_expires_at")
        if (
            isinstance(data_access_expires_at, (int, float))
            and data_access_expires_at > 0
            and data_access_expires_at <= now
        ):
            checks.append(ReadinessCheck("Data access expiry", False, "Meta reports expired data access."))

        try:
            permissions_data = self._api_request("GET", "me/permissions").get("data", [])
            granted = {
                item.get("permission")
                for item in permissions_data
                if isinstance(item, dict) and item.get("status") == "granted"
            }
            missing_permissions = sorted(REQUIRED_PERMISSIONS - granted)
            checks.append(
                ReadinessCheck(
                    "Publishing permissions",
                    not missing_permissions,
                    "granted"
                    if not missing_permissions
                    else "Missing granted permissions: " + ", ".join(missing_permissions),
                )
            )
        except MetaAPIError as exc:
            checks.append(ReadinessCheck("Publishing permissions", False, str(exc)))

        try:
            pages = self._page_accounts()
            match = None
            matching_page = None
            for page in pages:
                account = page.get("instagram_business_account")
                if (
                    isinstance(account, dict)
                    and str(account.get("username", "")).lstrip("@").lower() == self.config.expected_username.lower()
                ):
                    match, matching_page = account, page
                    break
            if not match or not matching_page:
                checks.append(
                    ReadinessCheck(
                        "Instagram account and Facebook Page",
                        False,
                        f"No Page-linked professional account matches @{self.config.expected_username}.",
                    )
                )
            else:
                self.account_id = str(match.get("id", ""))
                self.page_id = str(matching_page.get("id", ""))
                if self.config.user_id and self.account_id != self.config.user_id:
                    checks.append(
                        ReadinessCheck(
                            "Instagram account ID",
                            False,
                            "Resolved account ID does not match INSTAGRAM_USER_ID.",
                        )
                    )
                else:
                    checks.append(
                        ReadinessCheck(
                            "Instagram account and Facebook Page",
                            bool(self.account_id and self.page_id),
                            f"@{match.get('username')} linked to Page {matching_page.get('id')}; "
                            "Page-linked professional account resolved."
                            if self.account_id and self.page_id
                            else "Meta did not return the account or Page ID.",
                        )
                    )
                tasks = matching_page.get("tasks", [])
                if not isinstance(tasks, list) or not {"MANAGE", "CREATE_CONTENT"}.intersection(tasks):
                    checks.append(
                        ReadinessCheck(
                            "Page publishing access",
                            False,
                            "Meta did not confirm the required MANAGE or CREATE_CONTENT Page task.",
                        )
                    )
                else:
                    checks.append(
                        ReadinessCheck("Page publishing access", True, "required Page publishing task granted")
                    )
                checks.append(
                    ReadinessCheck(
                        "Page Publishing Authorization",
                        None,
                        "Meta does not expose a read-only PPA status check; complete it in Meta Business Suite if required.",
                    )
                )
                if self.account_id:
                    try:
                        quota = self._api_request(
                            "GET",
                            f"{self.account_id}/content_publishing_limit",
                            params={"fields": "quota_usage,config"},
                        ).get("data", [])
                    except MetaAPIError as exc:
                        checks.append(ReadinessCheck("Publishing rate limit", False, str(exc)))
                    else:
                        if not isinstance(quota, list) or not quota or not isinstance(quota[0], dict):
                            checks.append(
                                ReadinessCheck("Publishing rate limit", False, "Meta did not return quota usage.")
                            )
                        else:
                            usage = quota[0].get("quota_usage")
                            quota_config = quota[0].get("config", {})
                            total = quota_config.get("quota_total") if isinstance(quota_config, dict) else None
                            if not isinstance(usage, int) or not isinstance(total, int) or total <= 0:
                                checks.append(
                                    ReadinessCheck(
                                        "Publishing rate limit", False, "Meta returned an invalid quota response."
                                    )
                                )
                            else:
                                checks.append(
                                    ReadinessCheck(
                                        "Publishing rate limit",
                                        usage < total,
                                        f"{usage} of {total} API-published containers used in the current window.",
                                    )
                                )
        except MetaAPIError as exc:
            checks.append(ReadinessCheck("Instagram account and Facebook Page", False, str(exc)))
        return checks

    def readiness(self) -> list[ReadinessCheck]:
        checks = self._check_meta()
        if self.video_host == "cloudinary":
            # Cloudinary does not use R2; skip R2-specific checks
            checks.append(ReadinessCheck("Cloudflare R2", True, "Cloudinary upload path active; no R2 configuration needed"))
            return checks
        missing = self.r2_config.missing_variables()
        if missing:
            checks.append(ReadinessCheck("Cloudflare R2 configuration", False, "Missing " + ", ".join(missing)))
        else:
            try:
                _validate_public_base_url(self.r2_config.public_base_url)
                self.uploader.verify_bucket()
                checks.append(ReadinessCheck("Cloudflare R2", True, "bucket credentials and public URL configured"))
            except InstagramError as exc:
                checks.append(ReadinessCheck("Cloudflare R2", False, str(exc)))
        return checks

    def _public_url_reachable(self, url: str, expected_size: int) -> None:
        try:
            response = self.session.head(url, timeout=30, allow_redirects=True)
            if response.status_code in {403, 405, 501}:
                response.close()
                response = self.session.get(
                    url, headers={"Range": "bytes=0-0"}, timeout=30, allow_redirects=True, stream=True
                )
            status = response.status_code
            content_length = response.headers.get("Content-Length")
            response.close()
        except requests.RequestException as exc:
            raise InstagramError(f"Public R2 video URL could not be reached ({type(exc).__name__}).") from exc
        if status not in {200, 206}:
            raise InstagramError(f"Public R2 video URL returned HTTP {status}; Meta cannot fetch the Reel.")
        if content_length and status == 200 and content_length.isdigit() and int(content_length) != expected_size:
            raise InstagramError(
                f"Public R2 video URL length mismatch: expected {expected_size} bytes, got {content_length}."
            )

    def _wait_for_processing(self, container_id: str) -> str:
        started = self.monotonic()
        while True:
            elapsed = self.monotonic() - started
            if elapsed >= self.processing_timeout:
                raise InstagramError(
                    f"Instagram container {container_id} processing timed out after {self.processing_timeout} seconds."
                )
            self.sleep(min(self.poll_interval, self.processing_timeout - elapsed))
            payload = self._api_request("GET", container_id, params={"fields": "status_code,status"})
            status = payload.get("status_code")
            if status in {"FINISHED", "PUBLISHED"}:
                return status
            if status in {"ERROR", "EXPIRED"}:
                detail = payload.get("status") or status
                raise ContainerFailedError(f"Instagram media container {container_id} failed: {detail}")
            if status != "IN_PROGRESS":
                raise InstagramError(f"Instagram returned unexpected container status: {status!r}.")

    def publish(
        self,
        settings: Settings,
        result: Result,
        *,
        publish_at: datetime | None = None,
        state_key: str | None = None,
        state_store=None,
    ) -> PublishResult:
        video = result.video
        state_path = video.with_suffix(video.suffix + ".instagram.json") if video else None
        if state_path and state_key and state_store:
            saved_state = state_store.get_slot_instagram_state(state_key)
            if saved_state and not state_path.exists():
                _save_state(state_path, saved_state)
        try:
            return self._publish(settings, result, publish_at=publish_at)
        except OSError as exc:
            raise InstagramError(f"Instagram local video/state operation failed: {exc}") from exc
        finally:
            if state_path and state_key and state_store and state_path.exists():
                state = _load_state(state_path)
                if state:
                    state_store.save_slot_instagram_state(state_key, state)

    def _publish(
        self, settings: Settings, result: Result, *, publish_at: datetime | None = None
    ) -> PublishResult:
        del settings
        video = result.video
        if video is None:
            raise InstagramError("No final video file is attached to this result.")
        state_path = video.with_suffix(video.suffix + ".instagram.json")
        with _state_lock(state_path):
            video_hash, video_size = _validate_reel(video)
            state = _load_state(state_path)
            if state.get("sha256") == video_hash:
                if state.get("status") == "published" and state.get("media_id"):
                    if not state.get("permalink"):
                        try:
                            permalink = self._api_request("GET", state["media_id"], params={"fields": "permalink"}).get(
                                "permalink"
                            )
                        except MetaAPIError as exc:
                            log.warning(
                                "Instagram Reel %s is already published; permalink recovery failed: %s",
                                state["media_id"],
                                exc,
                            )
                        else:
                            if isinstance(permalink, str) and permalink:
                                state["permalink"] = permalink
                                _save_state(state_path, state)
                    return PublishResult(True, state["media_id"], state.get("permalink"))
                if state.get("status") in PUBLISH_UNKNOWN_STATES:
                    raise InstagramError(
                        "A prior Instagram operation has an ambiguous outcome; refusing to retry blindly. "
                        f"Reconcile container {state.get('container_id', '(unknown)')} before retrying."
                    )
                if state.get("status") == "container_failed":
                    state = {}
            else:
                state = {}

            checks = self.readiness()
            blocked = [f"{check.name}: {check.detail}" for check in checks if check.ok is False]
            if blocked:
                raise InstagramError("Instagram Reels readiness blocked: " + "; ".join(blocked))
            if not self.account_id:
                raise InstagramError("Instagram account ID was not resolved by the Meta readiness check.")

            object_key = f"reels/{video_hash}.mp4"
            if self.video_host == "cloudinary":
                # video_url will be set after upload_video below
                video_url = None  # placeholder, set during upload
            else:
                video_url = _public_video_url(self.r2_config, object_key)
            state = {
                **state,
                "sha256": video_hash,
                "status": "uploading" if not state.get("container_id") else state.get("status", "processing"),
                "r2_key": object_key,
                "video_url": video_url,
                "container_id": state.get("container_id"),
                "media_id": None,
                "permalink": None,
                "error": None,
            }
            _save_state(state_path, state)

            if not state.get("container_id"):
                try:
                    expected_size = video.stat().st_size
                    if self.video_host == "cloudinary":
                        video_url, video_size = self.cloudinary_uploader.upload_video(video, object_key)
                    else:
                        video_size = self.uploader.upload_video(video, object_key)
                        video_url = _public_video_url(self.r2_config, object_key)
                    if video_size != expected_size:
                        raise InstagramError(
                            f"Hosted upload size mismatch: expected {expected_size} bytes, got {video_size}."
                        )
                    state["video_url"] = video_url
                    state["host_provider"] = self.video_host
                    _save_state(state_path, state)
                    if self.video_host == "r2":
                        self._public_url_reachable(video_url, video_size)
                except InstagramError as exc:
                    state["status"] = "upload_failed"
                    state["error"] = str(exc)
                    _save_state(state_path, state)
                    raise
                state["status"] = "creating_container"
                _save_state(state_path, state)
                try:
                    payload = self._api_request(
                        "POST",
                        f"{self.account_id}/media",
                        data={
                            "media_type": "REELS",
                            "video_url": video_url,
                            "caption": _caption(result),
                            "share_to_feed": "false",
                        },
                    )
                except MetaAPIError as exc:
                    state["status"] = (
                        "container_creation_failed"
                        if exc.status_code is not None and exc.status_code < 500
                        else "container_creation_unknown"
                    )
                    state["error"] = str(exc)
                    _save_state(state_path, state)
                    raise
                container_id = payload.get("id")
                if not isinstance(container_id, str) or not container_id:
                    state["status"] = "container_creation_unknown"
                    state["error"] = "Meta returned no container ID."
                    _save_state(state_path, state)
                    raise InstagramError("Meta returned no container ID; refusing to guess or republish.")
                state["container_id"] = container_id
                state["status"] = "processing"
                _save_state(state_path, state)

            try:
                status = self._wait_for_processing(state["container_id"])
            except ContainerFailedError as exc:
                state["status"] = "container_failed"
                state["error"] = str(exc)
                _save_state(state_path, state)
                raise
            except (MetaAPIError, InstagramError) as exc:
                state["status"] = "processing"
                state["error"] = str(exc)
                _save_state(state_path, state)
                raise
            if status == "PUBLISHED":
                state["status"] = "published_unreconciled"
                state["error"] = "Meta reports PUBLISHED, but no media ID was recorded."
                _save_state(state_path, state)
                raise InstagramError(
                    "Meta reports the container is already published, but its media ID is unknown; "
                    "manual reconciliation is required."
                )

            state["status"] = "ready"
            state["error"] = None
            _save_state(state_path, state)
            return self._publish_ready_container(state, state_path, publish_at=publish_at)

    def _publish_ready_container(
        self, state: dict, state_path: Path, *, publish_at: datetime | None
    ) -> PublishResult:
        if publish_at is not None:
            if publish_at.tzinfo is None or publish_at.utcoffset() is None:
                raise InstagramError("Instagram publish_at must include a timezone.")
            wait_seconds = publish_at.timestamp() - self.wall_clock()
            state["publish_at"] = publish_at.astimezone(timezone.utc).isoformat()
            if wait_seconds > self.max_schedule_wait:
                state["status"] = "ready"
                state["error"] = None
                _save_state(state_path, state)
                raise InstagramError(
                    "Instagram Reel container is ready; retry at or after the target time."
                )
            if wait_seconds > 0:
                self.sleep(wait_seconds)

        state["status"] = "publishing"
        _save_state(state_path, state)
        try:
            response = self._api_request(
                "POST",
                f"{self.account_id}/media_publish",
                data={"creation_id": state["container_id"]},
            )
        except MetaAPIError as exc:
            if exc.status_code in {400, 401, 403, 429} or exc.is_rate_limit:
                state["status"] = "ready"
            else:
                state["status"] = "publish_unknown"
            state["error"] = str(exc)
            _save_state(state_path, state)
            raise
        media_id = response.get("id")
        if not isinstance(media_id, str) or not media_id:
            state["status"] = "publish_unknown"
            state["error"] = "Meta accepted media_publish but returned no media ID."
            _save_state(state_path, state)
            raise InstagramError(state["error"])

        state.update(status="published", media_id=media_id, error=None)
        _save_state(state_path, state)
        permalink = None
        try:
            permalink = self._api_request("GET", media_id, params={"fields": "permalink"}).get("permalink")
        except MetaAPIError as exc:
            state["permalink_error"] = str(exc)
            _save_state(state_path, state)
            log.warning("Instagram Reel %s published; permalink lookup failed: %s", media_id, exc)
        if isinstance(permalink, str) and permalink:
            state["permalink"] = permalink
            _save_state(state_path, state)
        return PublishResult(True, media_id, state.get("permalink"))

    def resume(
        self,
        settings: Settings,
        *,
        state_key: str,
        state_store,
        publish_at: datetime | None = None,
    ) -> PublishResult:
        del settings
        state_path = Path(state_store.path).parent / "instagram" / f"{state_key}.instagram.json"
        with _state_lock(state_path):
            state = state_store.get_slot_instagram_state(state_key)
            if not state or not state.get("container_id"):
                raise InstagramError(f"No persisted Instagram container exists for slot {state_key}.")
            if state.get("status") == "published" and state.get("media_id"):
                return PublishResult(True, state["media_id"], state.get("permalink"))
            if state.get("status") in PUBLISH_UNKNOWN_STATES:
                raise InstagramError(
                    "A prior Instagram operation has an ambiguous outcome; refusing to retry blindly. "
                    f"Reconcile container {state.get('container_id')} before retrying."
                )
            _save_state(state_path, state)
            try:
                checks = self.readiness()
                blocked = [f"{check.name}: {check.detail}" for check in checks if check.ok is False]
                if blocked:
                    raise InstagramError("Instagram Reels readiness blocked: " + "; ".join(blocked))
                if not self.account_id:
                    raise InstagramError("Instagram account ID was not resolved by the Meta readiness check.")
                try:
                    status = self._wait_for_processing(state["container_id"])
                except ContainerFailedError as exc:
                    state.update(status="container_failed", error=str(exc))
                    _save_state(state_path, state)
                    raise
                except (MetaAPIError, InstagramError) as exc:
                    state.update(status="processing", error=str(exc))
                    _save_state(state_path, state)
                    raise
                if status == "PUBLISHED":
                    state.update(
                        status="published_unreconciled",
                        error="Meta reports PUBLISHED, but no media ID was recorded.",
                    )
                    _save_state(state_path, state)
                    raise InstagramError(
                        "Meta reports the container is already published, but its media ID is unknown; "
                        "manual reconciliation is required."
                    )
                state.update(status="ready", error=None)
                _save_state(state_path, state)
                return self._publish_ready_container(state, state_path, publish_at=publish_at)
            finally:
                updated_state = _load_state(state_path)
                if updated_state:
                    state_store.save_slot_instagram_state(state_key, updated_state)


def is_instagram_configured() -> bool:
    """Return whether all local settings needed for Meta and R2 calls are present."""
    return not InstagramConfig.from_env().missing_variables() and not R2Config.from_env().missing_variables()


def check_instagram_readiness() -> list[ReadinessCheck]:
    """Perform read-only Meta authentication/account and R2 bucket checks."""
    return InstagramPublisher(InstagramConfig.from_env(), R2Config.from_env()).readiness()


def _publisher_for_settings(settings: Settings) -> InstagramPublisher:
    video_host = getattr(settings, "instagram_video_host", None) or os.getenv("INSTAGRAM_VIDEO_HOST", "r2")
    return InstagramPublisher(
        InstagramConfig.from_env(),
        R2Config.from_env(),
        video_host=video_host,
        cloudinary_config=CloudinaryConfig.from_env(),
    )


def publish_reel(
    settings: Settings,
    result: Result,
    *,
    publish_at: datetime | None = None,
    state_key: str | None = None,
    state_store=None,
) -> bool:
    """Publish or resume the slot's approved MP4 as an Instagram Reel."""
    outcome = _publisher_for_settings(settings).publish(
        settings,
        result,
        publish_at=publish_at,
        state_key=state_key,
        state_store=state_store,
    )
    return outcome.ok


class CloudinaryUploader:
    """Signed, server-side Cloudinary video upload using the free Upload API."""

    def __init__(self, config: CloudinaryConfig, *, session: requests.Session | None = None, clock=time.time):
        self.config = config
        self.session = session or requests.Session()
        self.clock = clock

    def upload_video(self, video: Path, key: str) -> tuple[str, int]:
        missing = self.config.missing_variables()
        if missing:
            raise InstagramError("Cloudinary is not configured; missing " + ", ".join(missing))
        if not self.config.cloud_name or not re.fullmatch(r"[A-Za-z0-9_-]+", self.config.cloud_name):
            raise InstagramError("CLOUDINARY_CLOUD_NAME has an invalid format.")
        expected_size = video.stat().st_size
        if expected_size > MAX_CLOUDINARY_SIMPLE_UPLOAD_BYTES:
            raise InstagramError(
                "Cloudinary's standard upload endpoint accepts files up to 100 MB; "
                "use R2 or reduce the video size."
            )

        public_id = key.rsplit(".", 1)[0].strip("/")
        if not public_id or any(part in {".", ".."} for part in public_id.split("/")):
            raise InstagramError("Cloudinary video key is invalid.")
        params = {
            "overwrite": "true",
            "public_id": public_id,
            "timestamp": str(int(self.clock())),
            "unique_filename": "false",
            "use_filename": "false",
        }
        canonical = "&".join(f"{name}={params[name]}" for name in sorted(params))
        signature = hashlib.sha1(f"{canonical}{self.config.api_secret}".encode()).hexdigest()
        data = {**params, "api_key": self.config.api_key, "signature": signature}
        endpoint = f"https://api.cloudinary.com/v1_1/{quote(self.config.cloud_name, safe='')}/video/upload"

        try:
            with video.open("rb") as media:
                response = self.session.post(
                    endpoint,
                    data=data,
                    files={"file": (video.name, media, "video/mp4")},
                    timeout=(15, 300),
                )
        except (OSError, requests.RequestException) as exc:
            raise InstagramError(f"Cloudinary video upload failed ({type(exc).__name__}).") from exc

        if response.status_code >= 400:
            raise InstagramError(f"Cloudinary video upload failed (HTTP {response.status_code}).")

        try:
            payload = response.json()
        except requests.exceptions.JSONDecodeError as exc:
            raise InstagramError("Cloudinary video upload returned invalid JSON.") from exc
        if not isinstance(payload, dict) or payload.get("error"):
            raise InstagramError("Cloudinary video upload was rejected.")

        secure_url = payload.get("secure_url")
        if not isinstance(secure_url, str):
            raise InstagramError("Cloudinary upload response did not include a secure URL.")
        _validate_cloudinary_url(secure_url)
        uploaded_size = payload.get("bytes")
        if not isinstance(uploaded_size, int) or uploaded_size != expected_size:
            raise InstagramError(
                f"Cloudinary upload verification failed: expected {expected_size} bytes, "
                f"found {uploaded_size!r}."
            )
        return secure_url, uploaded_size
def resume_reel(
    settings: Settings,
    state_key: str,
    state_store,
    publish_at: datetime,
) -> bool:
    """Resume the persisted Instagram container without needing to upload YouTube again."""
    publisher = _publisher_for_settings(settings)
    state = state_store.get_slot_instagram_state(state_key)
    if state and state.get("container_id"):
        return publisher.resume(
            settings,
            state_key=state_key,
            state_store=state_store,
            publish_at=publish_at,
        ).ok

    slot = state_store.get_slot(state_key)
    record = state_store.get(slot["video_id"]) if slot and slot.get("video_id") else None
    video_path = Path(record["video_path"]) if record and record.get("video_path") else None
    if video_path is None or not video_path.is_file():
        raise InstagramError(f"No persisted Instagram container or source MP4 exists for slot {state_key}.")
    result = Result(
        ok=True,
        title=record.get("title", ""),
        folder=Path(record["folder"]) if record.get("folder") else None,
        video=video_path,
        status="scheduled",
        record_id=record["id"],
    )
    return publish_reel(
        settings,
        result,
        publish_at=publish_at,
        state_key=state_key,
        state_store=state_store,
    )

