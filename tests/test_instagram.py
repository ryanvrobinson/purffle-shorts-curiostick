import hashlib
import json
from datetime import datetime, timezone
from urllib.parse import urlparse

import pytest
import requests

from purffle_shorts.config import Settings
from purffle_shorts.instagram import (
    CloudinaryConfig,
    InstagramConfig,
    InstagramError,
    InstagramPublisher,
    R2Config,
    ReadinessCheck,
)
from purffle_shorts.pipeline import Result


class FakeResponse:
    def __init__(self, payload=None, status_code=200, headers=None):
        self.payload = payload or {}
        self.status_code = status_code
        self.headers = headers or {}

    def json(self):
        return self.payload

    def close(self):
        pass


class FakeMetaSession:
    def __init__(self, *, permissions=None, pages=None, debug=None, publish=None, statuses=None):
        self.permissions = permissions or [
            {"permission": name, "status": "granted"}
            for name in (
                "instagram_basic",
                "instagram_content_publish",
                "pages_read_engagement",
                "pages_show_list",
            )
        ]
        self.pages = pages or [
            {
                "id": "page-id",
                "name": "CurioStick",
                "tasks": ["CREATE_CONTENT"],
                "instagram_business_account": {"id": "ig-id", "username": "curiostickfacts"},
            }
        ]
        self.debug = debug or {
            "is_valid": True,
            "app_id": "app-id",
            "expires_at": 4_000_000_000,
            "data_access_expires_at": 4_000_000_000,
        }
        self.publish = publish or {"id": "published-media-id"}
        self.statuses = list(statuses or [{"status_code": "FINISHED"}])
        self.quota = {"data": [{"quota_usage": 1, "config": {"quota_total": 50, "quota_duration": 86400}}]}
        self.calls = []
        self.publish_calls = 0
        self.publish_timestamps = []
        self.clock = None
        self.debug_failures = 0
        self.publish_exception = None

    def request(self, method, url, *, params=None, data=None, headers=None, timeout=None):
        path = urlparse(url).path
        self.calls.append((method, path, params or {}, data or {}, headers or {}))
        if path.endswith("/debug_token"):
            if self.debug_failures:
                self.debug_failures -= 1
                return FakeResponse({"error": {"message": "retry"}}, 503)
            return FakeResponse({"data": self.debug})
        if path.endswith("/me/permissions"):
            return FakeResponse({"data": self.permissions})
        if path.endswith("/me/accounts"):
            return FakeResponse({"data": self.pages})
        if path.endswith("/content_publishing_limit"):
            return FakeResponse(self.quota)
        if path.endswith("/media_publish"):
            self.publish_calls += 1
            self.publish_timestamps.append(self.clock() if self.clock else None)
            if self.publish_exception:
                raise self.publish_exception
            if isinstance(self.publish, FakeResponse):
                return self.publish
            return FakeResponse(self.publish)
        if path.endswith("/media"):
            return FakeResponse({"id": "container-id"})
        if path.endswith("/container-id"):
            return FakeResponse(self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0])
        if path.endswith("/published-media-id"):
            return FakeResponse({"permalink": "https://instagram.com/reel/example/"})
        raise AssertionError(f"Unexpected Meta API route: {method} {url}")

    def head(self, url, *, timeout=None, allow_redirects=None):
        self.calls.append(("HEAD", urlparse(url).path, {}, {}, {}))
        size = self.video_size
        return FakeResponse(status_code=200, headers={"Content-Length": str(size), "Content-Type": "video/mp4"})

    def get(self, url, **kwargs):
        raise AssertionError("The public URL HEAD check should not need a fallback GET.")


class FakeR2Client:
    def __init__(self, video_size):
        self.video_size = video_size
        self.uploads = []
        self.head_bucket_calls = 0

    def head_bucket(self, **kwargs):
        self.head_bucket_calls += 1

    def upload_file(self, filename, bucket, key, ExtraArgs):
        self.uploads.append((filename, bucket, key, ExtraArgs))

    def head_object(self, **kwargs):
        return {"ContentLength": self.video_size}


class FakeCloudinarySession(FakeMetaSession):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.uploads = []
        self.upload_response_url = None

    def post(self, url, *, data, files, timeout):
        file_tuple = files["file"]
        video_size = len(file_tuple[1].read())
        self.video_size = video_size
        self.uploads.append((url, data.copy(), timeout, video_size))
        public_id = data["public_id"]
        return FakeResponse({
            "secure_url": self.upload_response_url or (
                f"https://res.cloudinary.com/demo-cloud/video/upload/v1/{public_id}.mp4"
            ),
            "bytes": video_size,
        })


@pytest.fixture
def configs():
    return (
        InstagramConfig(
            app_id="app-id",
            app_secret="app-secret",
            access_token="access-token",
            expected_username="curiostickfacts",
        ),
        R2Config(
            account_id="account-id",
            access_key_id="r2-access",
            secret_access_key="r2-secret",
            bucket="curiostick",
            public_base_url="https://cdn.example.test/videos/",
        ),
    )


@pytest.fixture
def cloudinary_config():
    return CloudinaryConfig(
        cloud_name="demo-cloud",
        api_key="cloudinary-key",
        api_secret="cloudinary-secret",
    )


@pytest.fixture
def video(tmp_path, monkeypatch):
    path = tmp_path / "approved-reel.mp4"
    path.write_bytes(b"mocked mp4 content")
    monkeypatch.setattr(
        "purffle_shorts.ffmpeg.probe",
        lambda _path: {"has_video": True, "width": 1080, "height": 1920, "duration": 30.0},
    )
    return path


def build_publisher(configs, session, s3, **kwargs):
    config, r2 = configs
    session.video_size = len(b"mocked mp4 content")
    sleep = kwargs.pop("sleep", lambda _delay: None)
    return InstagramPublisher(config, r2, session=session, s3_client=s3, sleep=sleep, **kwargs)


def build_cloudinary_publisher(configs, cloudinary_config, session, **kwargs):
    config, r2 = configs
    session.video_size = len(b"mocked mp4 content")
    return InstagramPublisher(
        config,
        r2,
        video_host="cloudinary",
        cloudinary_config=cloudinary_config,
        session=session,
        sleep=lambda _delay: None,
        **kwargs,
    )


def test_cloudinary_signed_upload_provides_public_https_reel_url(configs, cloudinary_config, video, tmp_path):
    session = FakeCloudinarySession()
    r2 = FakeR2Client(video.stat().st_size)
    publisher = build_cloudinary_publisher(configs, cloudinary_config, session)

    outcome = publisher.publish(None, Result(ok=True, title="Test Reel", folder=tmp_path, video=video))

    assert outcome.ok
    upload_url, data, timeout, size = session.uploads[0]
    assert upload_url == "https://api.cloudinary.com/v1_1/demo-cloud/video/upload"
    assert timeout == (15, 300)
    assert size == video.stat().st_size
    assert data["api_key"] == cloudinary_config.api_key
    assert cloudinary_config.api_secret not in data.values()
    signed = {key: value for key, value in data.items() if key not in {"api_key", "signature"}}
    canonical = "&".join(f"{key}={signed[key]}" for key in sorted(signed))
    expected_signature = hashlib.sha1(f"{canonical}{cloudinary_config.api_secret}".encode()).hexdigest()
    assert data["signature"] == expected_signature
    container_call = next(call for call in session.calls if call[1].endswith("/ig-id/media"))
    assert container_call[3]["video_url"].startswith("https://res.cloudinary.com/")
    assert r2.uploads == []


def test_cloudinary_needs_no_r2_configuration(configs, cloudinary_config, video):
    config, _ = configs
    session = FakeCloudinarySession()
    no_r2 = R2Config(None, None, None, None, None)
    publisher = InstagramPublisher(
        config,
        no_r2,
        video_host="cloudinary",
        cloudinary_config=cloudinary_config,
        session=session,
        sleep=lambda _delay: None,
    )

    outcome = publisher.publish(None, Result(ok=True, video=video))

    assert outcome.ok
    assert session.uploads


def test_cloudinary_rejects_non_https_delivery_url(configs, cloudinary_config, video):
    session = FakeCloudinarySession()
    session.upload_response_url = "http://res.cloudinary.com/demo/video.mp4"

    with pytest.raises(InstagramError, match="Cloudinary secure URL must use HTTPS"):
        build_cloudinary_publisher(configs, cloudinary_config, session).publish(
            None, Result(ok=True, video=video)
        )

    assert not any(call[1].endswith("/ig-id/media") for call in session.calls)


def test_cloudinary_errors_do_not_include_api_secret(configs, cloudinary_config, video, monkeypatch):
    session = FakeCloudinarySession()

    def rejected_upload(*args, **kwargs):
        return FakeResponse({"error": {"message": cloudinary_config.api_secret}}, status_code=401)

    monkeypatch.setattr(session, "post", rejected_upload)
    with pytest.raises(InstagramError) as raised:
        build_cloudinary_publisher(configs, cloudinary_config, session).publish(
            None, Result(ok=True, video=video)
        )

    assert cloudinary_config.api_secret not in str(raised.value)


def test_readiness_checks_token_permissions_account_page_and_r2(configs):
    config, r2 = configs
    session = FakeMetaSession()
    session.video_size = 100
    s3 = FakeR2Client(100)

    checks = InstagramPublisher(config, r2, session=session, s3_client=s3).readiness()

    assert all(check.ok is not False for check in checks)
    assert any("curiostickfacts" in check.detail for check in checks)
    assert s3.head_bucket_calls == 1
    debug_call = next(call for call in session.calls if call[1].endswith("/debug_token"))
    assert debug_call[2] == {"input_token": "access-token"}
    assert debug_call[4]["Authorization"] == "Bearer app-id|app-secret"
    assert "access-token" not in debug_call[1]


def test_readiness_reports_missing_permissions_and_account_mismatch(configs):
    config, r2 = configs
    session = FakeMetaSession(permissions=[{"permission": "instagram_basic", "status": "granted"}])
    session.pages[0]["instagram_business_account"]["username"] = "other_account"
    session.video_size = 100
    checks = InstagramPublisher(config, r2, session=session, s3_client=FakeR2Client(100)).readiness()

    assert not all(check.ok for check in checks)
    assert any(check.name == "Publishing permissions" and not check.ok for check in checks)
    assert any(check.name == "Instagram account and Facebook Page" and not check.ok for check in checks)


def test_readiness_rejects_expired_or_invalid_token(configs):
    config, r2 = configs
    session = FakeMetaSession(
        debug={
            "is_valid": True,
            "app_id": "app-id",
            "expires_at": 1,
        }
    )
    session.video_size = 100
    checks = InstagramPublisher(config, r2, session=session, s3_client=FakeR2Client(100)).readiness()

    assert any(check.name == "Token expiry" and not check.ok for check in checks)


def test_readiness_blocks_when_meta_publishing_quota_is_exhausted(configs):
    config, r2 = configs
    session = FakeMetaSession()
    session.quota["data"][0]["quota_usage"] = 50
    session.video_size = 100

    checks = InstagramPublisher(config, r2, session=session, s3_client=FakeR2Client(100)).readiness()

    limit = next(check for check in checks if check.name == "Publishing rate limit")
    assert not limit.ok
    assert "50 of 50" in limit.detail


def test_graph_get_retries_are_bounded(configs):
    config, r2 = configs
    session = FakeMetaSession()
    session.debug_failures = 2
    session.video_size = 100

    checks = InstagramPublisher(
        config, r2, session=session, s3_client=FakeR2Client(100), sleep=lambda _delay: None
    ).readiness()

    assert all(check.ok is not False for check in checks)
    assert sum(call[1].endswith("/debug_token") for call in session.calls) == 3


def test_publish_uploads_and_creates_reels_only_then_records_confirmation(configs, video, tmp_path):
    session = FakeMetaSession()
    s3 = FakeR2Client(video.stat().st_size)
    publisher = build_publisher(configs, session, s3)
    result = Result(ok=True, title="CurioStick Fact", folder=tmp_path, video=video)
    (tmp_path / "metadata.json").write_text(
        json.dumps({"title": "CurioStick Fact", "description": "A verified fact.", "tags": ["#facts"]}),
        encoding="utf-8",
    )

    outcome = publisher.publish(None, result)

    assert outcome.ok is True
    assert outcome.media_id == "published-media-id"
    assert outcome.permalink == "https://instagram.com/reel/example/"
    assert s3.uploads[0][1] == "curiostick"
    assert s3.uploads[0][2].startswith("reels/")
    container_call = next(call for call in session.calls if call[0] == "POST" and call[1].endswith("/ig-id/media"))
    assert container_call[3]["media_type"] == "REELS"
    assert container_call[3]["share_to_feed"] == "false"
    assert container_call[3]["video_url"].startswith("https://cdn.example.test/videos/reels/")
    assert "CurioStick Fact" in container_call[3]["caption"]
    assert session.publish_calls == 1
    state = json.loads(video.with_suffix(".mp4.instagram.json").read_text(encoding="utf-8"))
    assert state["status"] == "published"
    assert state["media_id"] == "published-media-id"
    assert state["permalink"] == "https://instagram.com/reel/example/"
    assert not any("/feed" in call[1] or "/stories" in call[1] for call in session.calls)


def test_publish_reel_accepts_slot_publish_arguments(video, monkeypatch):
    from purffle_shorts.instagram import PublishResult, publish_reel

    calls = {}

    class FakePublisher:
        def __init__(self, _config, _r2_config, **_kwargs):
            pass

        def publish(self, settings, result, *, publish_at, state_key, state_store):
            calls.update(
                settings=settings,
                result=result,
                publish_at=publish_at,
                state_key=state_key,
                state_store=state_store,
            )
            return PublishResult(True, media_id="instagram-id")

    monkeypatch.setattr("purffle_shorts.instagram.InstagramPublisher", FakePublisher)
    target = datetime(2026, 12, 2, 8, 30, tzinfo=timezone.utc)
    settings = Settings()
    result = Result(ok=True, video=video)
    state_store = object()

    assert publish_reel(
        settings,
        result,
        publish_at=target,
        state_key="2026-12-02-slot-2",
        state_store=state_store,
    )
    assert calls == {
        "settings": settings,
        "result": result,
        "publish_at": target,
        "state_key": "2026-12-02-slot-2",
        "state_store": state_store,
    }


def test_confirmed_publication_is_idempotent(configs, video):
    session = FakeMetaSession()
    s3 = FakeR2Client(video.stat().st_size)
    publisher = build_publisher(configs, session, s3)
    result = Result(ok=True, video=video)
    assert publisher.publish(None, result).ok
    publish_calls = session.publish_calls

    again = build_publisher(configs, session, s3).publish(None, result)

    assert again.media_id == "published-media-id"
    assert session.publish_calls == publish_calls == 1


def test_ambiguous_publish_is_not_retried(configs, video):
    session = FakeMetaSession()
    session.publish_exception = requests.Timeout("request timed out")
    publisher = build_publisher(configs, session, FakeR2Client(video.stat().st_size))
    result = Result(ok=True, video=video)

    with pytest.raises(InstagramError, match="network failure"):
        publisher.publish(None, result)
    with pytest.raises(InstagramError, match="ambiguous"):
        publisher.publish(None, result)

    assert session.publish_calls == 1
    state = json.loads(video.with_suffix(".mp4.instagram.json").read_text(encoding="utf-8"))
    assert state["status"] == "publish_unknown"


def test_meta_rate_limit_is_reported_without_automatic_publish_retry(configs, video):
    session = FakeMetaSession(publish=FakeResponse({"error": {"message": "Rate limit", "code": 4}}, status_code=429))
    publisher = build_publisher(configs, session, FakeR2Client(video.stat().st_size))

    with pytest.raises(InstagramError, match="HTTP 429, code 4"):
        publisher.publish(None, Result(ok=True, video=video))

    assert session.publish_calls == 1
    state = json.loads(video.with_suffix(".mp4.instagram.json").read_text(encoding="utf-8"))
    assert state["status"] == "ready"


def test_invalid_video_is_rejected_before_upload_or_api_calls(configs, video, monkeypatch):
    monkeypatch.setattr(
        "purffle_shorts.ffmpeg.probe",
        lambda _path: {"has_video": False, "width": 0, "height": 0, "duration": 0},
    )
    session = FakeMetaSession()
    s3 = FakeR2Client(video.stat().st_size)

    with pytest.raises(InstagramError, match="no decodable video stream"):
        build_publisher(configs, session, s3).publish(None, Result(ok=True, video=video))

    assert s3.uploads == []
    assert session.calls == []


def test_ambiguous_container_status_never_triggers_publish(configs, video):
    session = FakeMetaSession(statuses=[{"status_code": "PUBLISHED"}])
    s3 = FakeR2Client(video.stat().st_size)

    with pytest.raises(InstagramError, match="already published"):
        build_publisher(configs, session, s3).publish(None, Result(ok=True, video=video))

    assert session.publish_calls == 0
    state = json.loads(video.with_suffix(".mp4.instagram.json").read_text(encoding="utf-8"))
    assert state["status"] == "published_unreconciled"


def test_interrupted_processing_resumes_existing_container(configs, video):
    session = FakeMetaSession(statuses=[{"status_code": "IN_PROGRESS"}])
    s3 = FakeR2Client(video.stat().st_size)
    result = Result(ok=True, video=video)

    with pytest.raises(InstagramError, match="processing timed out"):
        build_publisher(configs, session, s3, processing_timeout=0).publish(None, result)

    resumed_session = FakeMetaSession(statuses=[{"status_code": "FINISHED"}])
    resumed = build_publisher(configs, resumed_session, s3).publish(None, result)

    assert resumed.ok
    assert len(s3.uploads) == 1
    assert not any(call[0] == "POST" and call[1].endswith("/ig-id/media") for call in resumed_session.calls)
    assert resumed_session.publish_calls == 1


def test_scheduled_reel_waits_until_publish_time(configs, video):
    session = FakeMetaSession()
    s3 = FakeR2Client(video.stat().st_size)
    clock = [1_900_000_000.0]
    target = datetime.fromtimestamp(clock[0] + 120, timezone.utc)
    session.clock = lambda: clock[0]

    def advance(seconds):
        clock[0] += seconds

    publisher = build_publisher(
        configs,
        session,
        s3,
        wall_clock=lambda: clock[0],
        sleep=advance,
    )
    outcome = publisher.publish(None, Result(ok=True, video=video), publish_at=target)

    assert outcome.ok
    assert session.publish_timestamps[0] >= target.timestamp()


def test_scheduled_reel_never_waits_past_safe_action_budget(configs, video):
    session = FakeMetaSession()
    s3 = FakeR2Client(video.stat().st_size)
    now = [1_900_000_000.0]
    target = datetime.fromtimestamp(now[0] + 120, timezone.utc)
    publisher = build_publisher(
        configs,
        session,
        s3,
        wall_clock=lambda: now[0],
        max_schedule_wait=60,
    )

    with pytest.raises(InstagramError, match="retry at or after the target"):
        publisher.publish(None, Result(ok=True, video=video), publish_at=target)

    assert session.publish_calls == 0
    state = json.loads(video.with_suffix(".mp4.instagram.json").read_text(encoding="utf-8"))
    assert state["status"] == "ready"


def test_persisted_container_recovers_without_reupload(configs, video, tmp_path):
    from purffle_shorts.history import History

    history = History(tmp_path / "history.db")
    key = "2026-11-30-slot-1"
    history.record_slot(key, "2026-11-30", 1, "2026-11-30T03:30:00Z", "scheduled")
    first_session = FakeMetaSession(statuses=[{"status_code": "IN_PROGRESS"}])
    s3 = FakeR2Client(video.stat().st_size)
    first = build_publisher(
        configs,
        first_session,
        s3,
        processing_timeout=0,
    )

    with pytest.raises(InstagramError, match="processing timed out"):
        first.publish(None, Result(ok=True, video=video), state_key=key, state_store=history)
    assert history.get_slot_instagram_state(key)["status"] == "processing"

    retry_session = FakeMetaSession(statuses=[{"status_code": "FINISHED"}])
    resumed = build_publisher(configs, retry_session, s3).resume(
        Settings(data_dir=str(tmp_path / "data")),
        state_key=key,
        state_store=history,
    )

    assert resumed.ok
    assert s3.uploads and len(s3.uploads) == 1
    assert not any(call[0] == "POST" and call[1].endswith("/ig-id/media") for call in retry_session.calls)
    assert retry_session.publish_calls == 1


def test_resume_reel_accepts_slot_recovery_arguments_without_local_mp4(tmp_path, monkeypatch):
    from purffle_shorts.history import History
    from purffle_shorts.instagram import PublishResult, resume_reel

    history = History(tmp_path / "history.db")
    key = "2026-12-02-slot-2"
    history.record_slot(key, "2026-12-02", 2, "2026-12-02T08:30:00Z", "scheduled")
    history.save_slot_instagram_state(
        key, {"status": "ready", "container_id": "existing-container"}
    )
    target = datetime(2026, 12, 2, 8, 30, tzinfo=timezone.utc)
    calls = {}

    class FakePublisher:
        def resume(self, settings, *, state_key, state_store, publish_at):
            calls.update(
                settings=settings,
                state_key=state_key,
                state_store=state_store,
                publish_at=publish_at,
            )
            return PublishResult(True, media_id="instagram-id")

    settings = Settings(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(
        "purffle_shorts.instagram._publisher_for_settings", lambda _settings: FakePublisher()
    )

    assert resume_reel(
        settings,
        state_key=key,
        state_store=history,
        publish_at=target,
    )
    assert calls == {
        "settings": settings,
        "state_key": key,
        "state_store": history,
        "publish_at": target,
    }


def test_r2_upload_failure_is_reported_without_meta_container(configs, video):
    class BrokenR2(FakeR2Client):
        def upload_file(self, *args, **kwargs):
            raise OSError("network down")

    session = FakeMetaSession()
    with pytest.raises(InstagramError, match="R2 video upload failed"):
        build_publisher(configs, session, BrokenR2(video.stat().st_size)).publish(None, Result(ok=True, video=video))

    assert not any(call[0] == "POST" and call[1].endswith("/ig-id/media") for call in session.calls)
    state = json.loads(video.with_suffix(".mp4.instagram.json").read_text(encoding="utf-8"))
    assert state["status"] == "upload_failed"


def test_public_video_url_must_be_https(configs):
    config, r2 = configs
    invalid_r2 = R2Config(
        account_id=r2.account_id,
        access_key_id=r2.access_key_id,
        secret_access_key=r2.secret_access_key,
        bucket=r2.bucket,
        public_base_url="http://cdn.example.test/videos",
    )
    session = FakeMetaSession()
    session.video_size = 10
    checks = InstagramPublisher(config, invalid_r2, session=session, s3_client=FakeR2Client(10)).readiness()

    assert any(check.name == "Cloudflare R2" and not check.ok for check in checks)


def test_r2_config_reads_existing_application_environment_names(monkeypatch):
    monkeypatch.setenv("R2_ENDPOINT", "https://account.r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_BUCKET", "curiostick")
    monkeypatch.setenv("R2_ACCESS_KEY", "r2-access")
    monkeypatch.setenv("R2_SECRET_KEY", "r2-secret")
    monkeypatch.setenv("R2_PUBLIC_URL", "https://cdn.example.test")

    config = R2Config.from_env()

    assert config.endpoint == "https://account.r2.cloudflarestorage.com"
    assert config.bucket == "curiostick"
    assert config.access_key_id == "r2-access"
    assert config.secret_access_key == "r2-secret"
    assert config.public_base_url == "https://cdn.example.test"
    assert config.missing_variables() == []


def test_readiness_check_can_report_meta_ppa_limitations_as_information():
    check = ReadinessCheck(
        "Page Publishing Authorization",
        None,
        "Meta does not expose a read-only PPA status check.",
    )

    assert check.ok is None
