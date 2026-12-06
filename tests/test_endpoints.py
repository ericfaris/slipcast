"""Tests for the cookie-upload validation and test-email endpoints.

These call the route handlers directly so we don't boot the scheduler/app.
"""
import asyncio
import html
import io
import os
import time

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.requests import Request

from app import __version__, config, database as db, downloader, feed, main, notify, storage


def _req(method="GET", path="/", headers=None, client=("8.8.8.8", 1234)):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http", "method": method, "path": path, "headers": raw,
        "query_string": b"", "client": client, "scheme": "https",
        "server": ("slipcast.example", 443),
    }
    return Request(scope)

VALID = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t9999999999\tSID\tabc\n"


def _upload(content: bytes):
    headers = Headers({"content-type": "text/plain"})
    return StarletteUploadFile(
        file=io.BytesIO(content), size=len(content),
        filename="cookies.txt", headers=headers,
    )


def test_upload_valid_cookies_saved(tmp_path, monkeypatch):
    dest = tmp_path / "cookies.txt"
    monkeypatch.setattr(main, "COOKIES_FILE", str(dest))
    resp = asyncio.run(main.upload_cookies(_upload(VALID)))
    assert resp.status_code == 200  # JSON {ok: true} consumed by the dashboard
    assert dest.read_bytes() == VALID


def test_upload_empty_cookies_rejected(tmp_path, monkeypatch):
    dest = tmp_path / "cookies.txt"
    monkeypatch.setattr(main, "COOKIES_FILE", str(dest))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main.upload_cookies(_upload(b"")))
    assert exc.value.status_code == 400
    assert not dest.exists()  # nothing written


def test_upload_invalid_does_not_clobber_existing(tmp_path, monkeypatch):
    dest = tmp_path / "cookies.txt"
    dest.write_bytes(VALID)  # a previously-working file
    monkeypatch.setattr(main, "COOKIES_FILE", str(dest))
    with pytest.raises(HTTPException):
        asyncio.run(main.upload_cookies(_upload(b"garbage, not cookies")))
    assert dest.read_bytes() == VALID  # original preserved
    assert not (tmp_path / "cookies.txt.upload").exists()  # temp cleaned up


def test_test_email_unconfigured_returns_400(monkeypatch):
    monkeypatch.setattr(notify, "_smtp_configured", lambda: False)
    with pytest.raises(HTTPException) as exc:
        main.test_email()
    assert exc.value.status_code == 400


def test_test_email_sends_when_configured(monkeypatch):
    monkeypatch.setattr(notify, "_smtp_configured", lambda: True)
    sent = {}
    monkeypatch.setattr(notify, "send_cookie_alert", lambda force=False: sent.setdefault("f", force) or True)
    resp = main.test_email()
    assert resp.status_code == 200  # JSON {ok: true}
    assert sent["f"] is True  # forced past the cooldown


def _health_body(resp):
    import json
    return json.loads(bytes(resp.body))


def test_health_reports_version_when_healthy(monkeypatch):
    # No channels configured -> polling check is a trivial pass; scheduler up;
    # cookies valid — every check should pass and report 200/"ok".
    db.init_db()
    monkeypatch.setattr(db, "get_channels", lambda: [])

    class _FakeSched:
        running = True
    monkeypatch.setattr(main, "_scheduler", _FakeSched())
    monkeypatch.setattr(main, "cookies_status", lambda: {"present": True, "expired": False})

    resp = main.health()
    body = _health_body(resp)
    assert resp.status_code == 200
    assert body["status"] == "ok"
    assert body["version"] == main.VERSION
    assert body["checks"]["scheduler"] == "running"


def test_health_degraded_when_scheduler_missing(monkeypatch):
    db.init_db()
    monkeypatch.setattr(db, "get_channels", lambda: [])
    monkeypatch.setattr(main, "_scheduler", None)
    monkeypatch.setattr(main, "cookies_status", lambda: {"present": True, "expired": False})

    resp = main.health()
    body = _health_body(resp)
    assert resp.status_code == 503
    assert body["status"] == "degraded"
    assert "scheduler is not running" in body["problems"]


def test_health_degraded_when_cookies_missing(monkeypatch):
    db.init_db()
    monkeypatch.setattr(db, "get_channels", lambda: [])

    class _FakeSched:
        running = True
    monkeypatch.setattr(main, "_scheduler", _FakeSched())
    monkeypatch.setattr(main, "cookies_status", lambda: {"present": False, "expired": False})

    resp = main.health()
    body = _health_body(resp)
    assert resp.status_code == 503
    assert body["status"] == "degraded"
    assert any("cookies" in p for p in body["problems"])


def test_health_not_degraded_before_first_poll_grace_period(monkeypatch):
    # A channel is configured but no poll_runs row exists yet, and the process
    # "just started" — must not report degraded before the first poll can run.
    monkeypatch.setattr(db, "get_channels", lambda: [{"url": "https://x", "channel_id": None}])
    monkeypatch.setattr(db, "get_recent_poll_runs", lambda limit=1: [])

    class _FakeSched:
        running = True
    monkeypatch.setattr(main, "_scheduler", _FakeSched())
    monkeypatch.setattr(main, "cookies_status", lambda: {"present": True, "expired": False})
    monkeypatch.setattr(main, "_STARTED_MONOTONIC", time.monotonic())

    resp = main.health()
    body = _health_body(resp)
    assert resp.status_code == 200
    assert body["checks"]["polling"] == "starting up"


def test_health_degraded_when_no_poll_ever_completed_past_grace(monkeypatch):
    monkeypatch.setattr(db, "get_channels", lambda: [{"url": "https://x", "channel_id": None}])
    monkeypatch.setattr(db, "get_recent_poll_runs", lambda limit=1: [])
    monkeypatch.setattr(config, "POLL_INTERVAL_HOURS", 1)

    class _FakeSched:
        running = True
    monkeypatch.setattr(main, "_scheduler", _FakeSched())
    monkeypatch.setattr(main, "cookies_status", lambda: {"present": True, "expired": False})
    # Well past the 3x POLL_INTERVAL_HOURS grace period.
    monkeypatch.setattr(main, "_STARTED_MONOTONIC", time.monotonic() - 999999)

    resp = main.health()
    body = _health_body(resp)
    assert resp.status_code == 503
    assert "no poll has completed since startup" in body["problems"]


def test_served_version_matches_package():
    # Guards against the package __version__ drifting from what /health serves
    # (VERSION may have a "+<gitsha>" suffix appended locally).
    assert main.VERSION.split("+", 1)[0] == __version__


def test_app_title_is_slipcast():
    assert main.app.title == "Slipcast"


def test_ui_shows_slipcast_branding():
    # The dashboard is a static shell hydrated client-side from /api/state.
    html = main._PAGE
    assert "<title>Slipcast</title>" in html
    assert 'class="brand-name">Slipcast<' in html


def test_api_state_shape():
    db.init_db()
    resp = main.api_state()
    import json
    data = json.loads(resp.body)
    for key in ("channels", "unsubscribed", "orphans", "total_bytes", "cookies",
                "email", "next_poll", "jobs", "version"):
        assert key in data


def test_api_state_reports_storage(tmp_path, monkeypatch):
    """/api/state's byte figures must reflect real files on disk, per-channel
    and in total."""
    import json
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setattr(downloader, "AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setattr(downloader, "THUMBNAIL_DIR", str(tmp_path / "thumb"))
    db.init_db()

    cid = "UCstorage1234567890123456"
    url = "https://www.youtube.com/@Storage"
    db.add_channel(url)
    db.update_channel_meta(url, cid, "Storage Chan")

    audio_dir = downloader._audio_dir_for(cid)
    thumb_dir = downloader._thumbnail_dir_for(cid)
    with open(os.path.join(audio_dir, "v001.mp3"), "wb") as f:
        f.write(b"a" * 1000)
    with open(os.path.join(thumb_dir, "v001.jpg"), "wb") as f:
        f.write(b"t" * 500)

    resp = main.api_state()
    data = json.loads(resp.body)
    ch = next(c for c in data["channels"] if c["channel_id"] == cid)
    assert ch["bytes"] == 1500
    assert data["total_bytes"] == 1500


def test_api_channel_episodes_rejects_bad_id():
    with pytest.raises(HTTPException) as exc:
        main.api_channel_episodes("../etc/passwd")
    assert exc.value.status_code == 400


def test_api_channel_episodes_shape(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "ep.db"))
    db.init_db()
    cid = "UCabc12345678901234567890"
    db.upsert_episode({
        "id": "vid1", "channel_id": cid, "channel_name": "C", "title": "Hello",
        "description": "", "published": "2026-06-20T00:00:00+00:00", "duration": 185,
        "filename": "vid1.mp3", "filesize": 5_000_000, "thumbnail": None,
    })
    data = json.loads(main.api_channel_episodes(cid).body)
    assert data["channel_id"] == cid
    assert len(data["episodes"]) == 1
    ep = data["episodes"][0]
    for key in ("title", "published", "duration", "filesize", "audio_url"):
        assert key in ep
    assert ep["audio_url"].endswith(f"/audio/{cid}/vid1.mp3")


# --- header has no duplicate "Poll all" button ------------------------------

def test_header_has_no_poll_all_button():
    # The header "Poll all" button was removed as a duplicate of the polling
    # dashboard's "Poll all now"; guard against it creeping back.
    assert 'id="poll-all"' not in main._PAGE


def test_dashboard_poll_now_button_kept():
    # The dashboard's own poll button must remain (it took over the function).
    assert 'id="poll-now"' in main._PAGE


# --- in-browser asset URLs are same-origin (CSP img-src 'self') -------------
# Channel/episode thumbnails and the modal's audio are loaded into <img>/<audio>
# in the browser. They must be relative so they work under any host (e.g. via
# localhost while BASE_URL points at the public domain) and satisfy the
# default-src/img-src 'self' CSP. Only the feed URL (copied into podcast apps)
# stays absolute.

def test_thumb_url_is_relative_when_present(tmp_path, monkeypatch):
    cid = "UCabc12345678901234567890"
    tdir = tmp_path / cid
    tdir.mkdir(parents=True)
    (tdir / "channel.jpg").write_bytes(b"jpegbytes")
    monkeypatch.setattr(main, "THUMBNAIL_DIR", str(tmp_path))
    url = main._thumb_url(cid)
    assert url == f"/thumbnails/{cid}/channel.jpg"
    assert url.startswith("/")                  # same-origin, relative
    assert not url.startswith("//")             # not protocol-relative either


def test_thumb_url_none_when_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "THUMBNAIL_DIR", str(tmp_path))
    assert main._thumb_url("UCabc12345678901234567890") is None


def test_episode_assets_are_relative(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "ep.db"))
    db.init_db()
    cid = "UCabc12345678901234567890"
    db.upsert_episode({
        "id": "vid1", "channel_id": cid, "channel_name": "C", "title": "Hello",
        "description": "", "published": "2026-06-20T00:00:00+00:00", "duration": 185,
        "filename": "vid1.mp3", "filesize": 5_000_000, "thumbnail": "vid1.jpg",
    })
    ep = json.loads(main.api_channel_episodes(cid).body)["episodes"][0]
    assert ep["audio_url"] == f"/audio/{cid}/vid1.mp3"
    assert ep["thumbnail"] == f"/thumbnails/{cid}/vid1.jpg"
    # same-origin relative, not absolute and not protocol-relative
    for u in (ep["audio_url"], ep["thumbnail"]):
        assert u.startswith("/") and not u.startswith("//")


def test_episode_unsafe_filenames_yield_null_urls(tmp_path, monkeypatch):
    # Defense in depth: a traversal-shaped filename/thumbnail must never be
    # interpolated into a path — the endpoint emits null instead.
    import json
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "ep.db"))
    db.init_db()
    cid = "UCabc12345678901234567890"
    db.upsert_episode({
        "id": "vid1", "channel_id": cid, "channel_name": "C", "title": "Hello",
        "description": "", "published": "2026-06-20T00:00:00+00:00", "duration": 1,
        "filename": "../../../etc/passwd", "filesize": 1, "thumbnail": "../secret.jpg",
    })
    ep = json.loads(main.api_channel_episodes(cid).body)["episodes"][0]
    assert ep["audio_url"] is None
    assert ep["thumbnail"] is None


def test_feed_url_stays_absolute():
    # Copied/shared into podcast apps — must keep the full BASE_URL.
    url = main._feed_url("UCabc12345678901234567890")
    assert url.startswith(main.BASE_URL)
    assert url.endswith(".xml")


def _csp_directives():
    csp = main.index().headers["Content-Security-Policy"]
    return dict((d.split()[0], d.split()[1:]) for d in csp.split(";") if d.strip())


def test_csp_img_src_is_self_only():
    # Local storage: the relative-URL choice above depends on the CSP staying
    # same-origin for images/media (no remote hosts allowed).
    storage._set_driver(storage.LocalDriver())
    d = _csp_directives()
    assert d["default-src"] == ["'self'"]
    assert d["img-src"] == ["'self'", "data:"]
    assert d["media-src"] == ["'self'"]


def test_csp_allows_r2_origin_for_redirected_media(fake_r2):
    # R2: /thumbnails and /audio 302 to presigned R2 URLs and CSP is enforced on
    # redirect targets — without the origin, thumbnails and the player break.
    drv, _ = fake_r2
    origin = "https://acct-test.r2.cloudflarestorage.com"
    assert drv.media_origin == origin
    d = _csp_directives()
    assert origin in d["img-src"] and origin in d["media-src"]
    assert d["default-src"] == ["'self'"]
    assert d["script-src"] == ["'self'"]


# --- CSRF -------------------------------------------------------------------

def test_state_changing_detection():
    assert main._is_state_changing(_req("POST", "/channels/add"))
    assert main._is_state_changing(_req("GET", "/add"))       # mutating shareable link
    assert main._is_state_changing(_req("GET", "/download"))
    assert not main._is_state_changing(_req("GET", "/feed/UC123.xml"))
    assert not main._is_state_changing(_req("GET", "/"))


def test_csrf_post_fails_closed_without_origin():
    # A POST with no Origin/Referer is rejected (CSRF fail-closed).
    assert not main._csrf_ok(_req("POST", "/channels/add", {"Host": "slipcast.example"}))


def test_csrf_post_allows_matching_origin():
    assert main._csrf_ok(_req("POST", "/channels/add", {
        "Host": "slipcast.example", "Origin": "https://slipcast.example",
    }))


def test_csrf_post_blocks_cross_origin():
    assert not main._csrf_ok(_req("POST", "/channels/add", {
        "Host": "slipcast.example", "Origin": "https://evil.example",
    }))


def test_csrf_get_link_allows_no_referer_but_blocks_cross_site():
    # Top-level navigation / bookmark (no Referer) is allowed for GET links...
    assert main._csrf_ok(_req("GET", "/add", {"Host": "slipcast.example"}))
    # ...but an embedded cross-site request carrying a foreign Referer is blocked.
    assert not main._csrf_ok(_req("GET", "/add", {
        "Host": "slipcast.example", "Referer": "https://evil.example/page",
    }))


# --- Client IP / rate-limit spoofing ----------------------------------------

def test_trusted_proxy_classification():
    assert main._is_trusted_proxy("127.0.0.1")
    assert main._is_trusted_proxy("::1")
    assert main._is_trusted_proxy("172.21.0.1")  # docker bridge
    assert not main._is_trusted_proxy("8.8.8.8")
    assert not main._is_trusted_proxy("not-an-ip")


def test_client_ip_trusts_forwarded_only_from_private_peer():
    # Behind the tunnel: private peer, real client in CF-Connecting-IP.
    r = _req(client=("172.21.0.1", 5), headers={"CF-Connecting-IP": "203.0.113.9"})
    assert main._client_ip(r) == "203.0.113.9"
    # Direct public peer: forwarded header is NOT trusted (anti-spoofing).
    r = _req(client=("8.8.8.8", 5), headers={"X-Forwarded-For": "10.0.0.1"})
    assert main._client_ip(r) == "8.8.8.8"


# --- Failed-login limiter: per-IP + app-wide attack mode ----------------------

@pytest.fixture
def clean_limiter():
    main._failed_attempts.clear()
    main._global_failures.clear()
    yield
    main._failed_attempts.clear()
    main._global_failures.clear()


def test_limiter_per_ip_normal_mode(clean_limiter):
    for _ in range(main._RATE_LIMIT_MAX - 1):
        main._record_failure("203.0.113.1")
    assert not main._check_rate_limit("203.0.113.1")
    main._record_failure("203.0.113.1")
    assert main._check_rate_limit("203.0.113.1")
    assert not main._check_rate_limit("203.0.113.2")  # other IPs unaffected


def test_limiter_attack_mode_tightens_every_ip(clean_limiter):
    # A distributed guesser: many IPs, a couple of failures each.
    for i in range(main._ATTACK_GLOBAL_MAX // 2):
        main._record_failure(f"198.51.100.{i}")
        main._record_failure(f"198.51.100.{i}")
    # A bystander IP with a few failures is now limited (3 allowed), though it
    # would be fine under the normal 10/minute allowance.
    for _ in range(main._ATTACK_IP_MAX):
        main._record_failure("203.0.113.50")
    assert main._check_rate_limit("203.0.113.50")


def test_limiter_attack_mode_does_not_lock_out_clean_ips(clean_limiter):
    for i in range(main._ATTACK_GLOBAL_MAX):
        main._record_failure(f"198.51.100.{i}")
    assert not main._check_rate_limit("203.0.113.99")  # no failures of its own


def test_limiter_attack_mode_expires(clean_limiter, monkeypatch):
    for i in range(main._ATTACK_GLOBAL_MAX):
        main._record_failure(f"198.51.100.{i}")
    for _ in range(main._ATTACK_IP_MAX):
        main._record_failure("203.0.113.50")
    assert main._check_rate_limit("203.0.113.50")
    real = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + main._ATTACK_GLOBAL_WINDOW + 5)
    assert not main._check_rate_limit("203.0.113.50")


# --- SSRF / thumbnail URL allowlist -----------------------------------------

@pytest.mark.parametrize("url", [
    "https://i.ytimg.com/vi/abc/hqdefault.jpg",
    "https://yt3.ggpht.com/abc=s900",
    "https://lh3.googleusercontent.com/abc",
])
def test_thumbnail_allows_youtube_hosts(url):
    assert downloader._allowed_thumbnail_url(url)


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",   # cloud metadata SSRF
    "file:///etc/passwd",                         # local file read
    "https://evil.example/x.jpg",                 # arbitrary host
    "https://evilytimg.com/x.jpg",                # suffix-confusion
    "https://i.ytimg.com.evil.example/x.jpg",     # subdomain-confusion
])
def test_thumbnail_blocks_disallowed_urls(url):
    assert not downloader._allowed_thumbnail_url(url)


# --- video_id path-traversal guard ------------------------------------------

@pytest.mark.parametrize("vid,ok", [
    ("dQw4w9WgXcQ", True),
    ("abc-_123456", True),
    ("../../etc/passwd", False),
    ("abc/def", False),
    ("a b", False),
])
def test_video_id_validation(vid, ok):
    assert bool(downloader._VIDEO_ID_RE.match(vid)) is ok


# --- orphaned channel data / removal endpoints -------------------------------

CID = "UCabc12345678901234567890"


def _ep(i, cid=CID):
    return {
        "id": f"v{i:03d}", "channel_id": cid, "channel_name": "C",
        "title": f"t{i}", "description": "",
        "published": f"2026-06-{(i % 28) + 1:02d}T00:00:00+00:00",
        "duration": 1, "filename": f"v{i:03d}.mp3", "filesize": 1, "thumbnail": None,
    }


def _setup_tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(main, "AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setattr(main, "THUMBNAIL_DIR", str(tmp_path / "thumb"))
    monkeypatch.setattr(downloader, "AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setattr(downloader, "THUMBNAIL_DIR", str(tmp_path / "thumb"))
    db.init_db()


def test_find_channel_row_exact_url_match(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    url = "https://www.youtube.com/@A"
    db.add_channel(url)
    db.update_channel_meta(url, CID, "A")
    row = main._find_channel_row(url)
    assert row["channel_id"] == CID and row["url"] == url


def test_find_channel_row_falls_back_to_normalized_match(tmp_path, monkeypatch):
    """Regression: a trailing-slash/tracking-query URL variant must still find
    the row stored at add-time."""
    _setup_tmp_db(tmp_path, monkeypatch)
    stored_url = "https://www.youtube.com/@A"
    db.add_channel(stored_url)
    db.update_channel_meta(stored_url, CID, "A")
    variant = "https://www.youtube.com/@A?si=trackingjunk"
    assert main._find_channel_row(variant)["channel_id"] == CID


def test_find_channel_row_returns_none_when_unresolvable(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    assert main._find_channel_row("https://www.youtube.com/@Ghost") is None


def test_remove_one_with_url_variant_removes_row_episodes_and_files(tmp_path, monkeypatch):
    """AC6: the v1.11.0 orphan scenario — removing by a URL variant takes the
    row, the episodes and the files together, leaving nothing orphaned."""
    _setup_tmp_db(tmp_path, monkeypatch)
    url = "https://www.youtube.com/@A"
    db.add_channel(url)
    db.update_channel_meta(url, CID, "A")
    db.upsert_episode(_ep(0))
    db.add_skip_video("vskip", CID, "members-only")
    audio_dir = downloader._audio_dir_for(CID)
    open(os.path.join(audio_dir, "v000.mp3"), "wb").close()

    main._remove_one("https://www.youtube.com/@A?si=trackingjunk")

    assert db.get_channels() == []
    assert db.get_episodes(CID) == []
    assert db.get_skip_video_ids(CID) == set()
    assert not os.path.exists(audio_dir)
    assert downloader.find_orphan_channels() == []


def test_remove_one_with_no_match_deletes_nothing(tmp_path, monkeypatch):
    """The other half of AC6, and the one that makes it structural rather than
    lucky: with no matching row there is no channel_id to cascade with, so
    nothing is touched. The old _remove_one could normalize its way to another
    channel's id and delete that channel's episodes and files while leaving its
    row in place."""
    _setup_tmp_db(tmp_path, monkeypatch)
    url = "https://www.youtube.com/@A"
    db.add_channel(url)
    db.update_channel_meta(url, CID, "A")
    db.upsert_episode(_ep(0))
    audio_dir = downloader._audio_dir_for(CID)
    open(os.path.join(audio_dir, "v000.mp3"), "wb").close()

    main._remove_one("https://www.youtube.com/@Ghost")

    assert len(db.get_channels()) == 1
    assert len(db.get_episodes(CID)) == 1
    assert os.path.exists(os.path.join(audio_dir, "v000.mp3"))


def test_remove_one_on_never_polled_channel_skips_the_cascade(tmp_path, monkeypatch):
    """AC6b: a pending channel has nothing keyed by a real channel_id, and its
    placeholder must never be handed to the filesystem helpers (they raise)."""
    _setup_tmp_db(tmp_path, monkeypatch)
    url = "https://www.youtube.com/@Unpolled"
    db.add_channel(url)
    seen = []
    monkeypatch.setattr(main, "remove_channel_data", lambda cid: seen.append(cid))

    main._remove_one(url)

    assert db.get_channels() == []
    assert seen == []


def test_api_state_masks_a_pending_channel_id(tmp_path, monkeypatch):
    """AC5/AC10: an unpolled channel's JSON is byte-identical to pre-1.15 —
    channel_id None, no feed URL, no thumbnail, no episodes."""
    import json
    _setup_tmp_db(tmp_path, monkeypatch)
    db.add_channel("https://www.youtube.com/@Unpolled")
    ch = json.loads(main.api_state().body)["channels"][0]
    assert ch["channel_id"] is None
    assert ch["feed_url"] is None and ch["thumbnail"] is None
    assert ch["episodes"] == 0 and ch["bytes"] == 0
    assert ch["last_poll"] is None


def test_remove_one_cleans_up_episodes_and_files(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    url = "https://www.youtube.com/@A"
    db.add_channel(url)
    db.update_channel_meta(url, CID, "A")
    db.upsert_episode(_ep(0))
    audio_dir = downloader._audio_dir_for(CID)
    open(os.path.join(audio_dir, "v000.mp3"), "wb").close()

    main._remove_one(url)

    assert db.get_channels() == []
    assert db.get_episodes(CID) == []
    assert not os.path.exists(audio_dir)


def test_remove_unsubscribed_endpoint(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    db.upsert_unsubscribed_channel(CID, "A")
    db.upsert_episode(_ep(0))
    audio_dir = downloader._audio_dir_for(CID)
    open(os.path.join(audio_dir, "v000.mp3"), "wb").close()

    resp = main.remove_unsubscribed_channel_endpoint(channel_id=CID)
    assert resp.status_code == 200
    assert db.get_unsubscribed_channels() == []
    assert db.get_episodes(CID) == []
    assert not os.path.exists(audio_dir)


def test_remove_unsubscribed_endpoint_rejects_bad_id():
    with pytest.raises(HTTPException) as exc:
        main.remove_unsubscribed_channel_endpoint(channel_id="../etc/passwd")
    assert exc.value.status_code == 400


def test_remove_orphan_endpoint(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    db.upsert_episode(_ep(0))  # orphan: no channels/unsubscribed row at all
    audio_dir = downloader._audio_dir_for(CID)
    open(os.path.join(audio_dir, "v000.mp3"), "wb").close()
    assert downloader.find_orphan_channels() != []

    resp = main.remove_orphan_channel(channel_id=CID)
    assert resp.status_code == 200
    assert db.get_episodes(CID) == []
    assert not os.path.exists(audio_dir)
    assert downloader.find_orphan_channels() == []


def test_remove_orphan_endpoint_rejects_bad_id():
    with pytest.raises(HTTPException) as exc:
        main.remove_orphan_channel(channel_id="../etc/passwd")
    assert exc.value.status_code == 400


def test_api_state_includes_orphans(tmp_path, monkeypatch):
    import json
    _setup_tmp_db(tmp_path, monkeypatch)
    db.upsert_episode(_ep(0))
    data = json.loads(main.api_state().body)
    assert any(o["channel_id"] == CID for o in data["orphans"])


# --- poll-all/poll-bulk use a bounded executor, not a thread per channel ----

def test_poll_all_now_submits_to_executor_not_raw_threads(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    db.add_channel("https://www.youtube.com/@A")
    db.add_channel("https://www.youtube.com/@B")

    submitted = []
    monkeypatch.setattr(main._poll_executor, "submit", lambda fn, *a: submitted.append((fn, a)))

    resp = main.poll_all_now()
    assert resp.status_code == 200
    assert len(submitted) == 2
    assert all(fn is main._run_poll for fn, _ in submitted)


# --- /health/live: the restart-fixable subset --------------------------------

def _live_ok_scheduler(monkeypatch):
    class _FakeSched:
        running = True
    monkeypatch.setattr(main, "_scheduler", _FakeSched())


def test_health_live_ignores_expired_cookies(monkeypatch):
    """The single most important property in the autoheal design.

    Expired cookies make /health degraded, but no restart fixes them — so
    /health/live must stay 200 or the host restarter loops the container
    every five minutes until its budget is spent.
    """
    db.init_db()
    monkeypatch.setattr(db, "get_channels", lambda: [])
    _live_ok_scheduler(monkeypatch)
    monkeypatch.setattr(main, "cookies_status", lambda: {"present": False, "expired": True})

    live = main.health_live()
    full = main.health()
    assert live.status_code == 200
    assert _health_body(live)["status"] == "ok"
    assert "cookies" not in _health_body(live)["checks"]
    assert full.status_code == 503  # the full report still says degraded


def test_health_live_degraded_when_scheduler_down(monkeypatch):
    db.init_db()
    monkeypatch.setattr(db, "get_channels", lambda: [])
    monkeypatch.setattr(main, "_scheduler", None)

    resp = main.health_live()
    assert resp.status_code == 503
    assert "scheduler is not running" in _health_body(resp)["problems"]


def test_health_live_degraded_when_polling_stalled(monkeypatch):
    db.init_db()
    monkeypatch.setattr(db, "get_channels", lambda: [{"url": "https://x", "channel_id": None}])
    monkeypatch.setattr(config, "POLL_INTERVAL_HOURS", 1)
    _live_ok_scheduler(monkeypatch)
    monkeypatch.setattr(main, "_STARTED_MONOTONIC", time.monotonic() - 999999)
    old = "2020-01-01T00:00:00+00:00"
    monkeypatch.setattr(db, "get_recent_poll_runs",
                        lambda limit=1: [{"finished_at": old, "started_at": old}])

    resp = main.health_live()
    assert resp.status_code == 503
    assert "polling appears stalled" in _health_body(resp)["problems"]


def test_health_live_ok_when_polling_recent(monkeypatch):
    from datetime import datetime, timezone
    db.init_db()
    monkeypatch.setattr(db, "get_channels", lambda: [{"url": "https://x", "channel_id": None}])
    _live_ok_scheduler(monkeypatch)
    monkeypatch.setattr(main, "cookies_status", lambda: {"present": False, "expired": True})
    now = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(db, "get_recent_poll_runs",
                        lambda limit=1: [{"finished_at": now, "started_at": now}])

    resp = main.health_live()
    assert resp.status_code == 200
    assert _health_body(resp)["checks"]["polling"] == "ok"


def test_health_live_is_public():
    """The Docker HEALTHCHECK and ops/autoheal.sh curl it without credentials."""
    assert "/health/live".startswith(main._PUBLIC_PREFIXES)


# ---------------------------------------------------------------------------
# Feed access tokens, combined feed, episode delete/re-download, feed settings
# ---------------------------------------------------------------------------

FCID = "UCfeed12345678901234567890"


def _seed_channel_with_episode(tmp_path, monkeypatch, cid=FCID):
    """A subscribed channel with one episode, on a throwaway DB + dirs."""
    _setup_tmp_db(tmp_path, monkeypatch)
    monkeypatch.setattr(feed, "BASE_URL", "https://example.test")
    monkeypatch.setattr(feed, "THUMBNAIL_DIR", str(tmp_path / "thumb"))
    url = f"https://www.youtube.com/channel/{cid}"
    db.add_channel(url)
    db.update_channel_meta(url, cid, "Feed Chan")
    db.upsert_episode({
        "id": "vid00000001", "channel_id": cid, "channel_name": "Feed Chan",
        "title": "Hello", "description": "", "published": "2026-06-20T00:00:00+00:00",
        "duration": 60, "filename": "vid00000001.mp3", "filesize": 10, "thumbnail": None,
    })
    return url


def test_feed_without_token_works_when_enforcement_off(tmp_path, monkeypatch):
    """AC1: the default (enforcement off) must not break token-less URLs."""
    _seed_channel_with_episode(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "REQUIRE_FEED_TOKENS", False)
    resp = main.get_feed(FCID)
    assert resp.media_type == "application/rss+xml"
    assert b"<item>" in resp.body


def test_feed_requires_token_when_enforcement_on(tmp_path, monkeypatch):
    """AC2: missing/wrong token 404s; the right one serves the feed."""
    _seed_channel_with_episode(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "REQUIRE_FEED_TOKENS", True)

    with pytest.raises(HTTPException) as exc:
        main.get_feed(FCID)
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        main.get_feed(FCID, token="not-the-token")
    assert exc.value.status_code == 404

    token = db.get_or_create_feed_token(FCID)
    assert token
    resp = main.get_feed(FCID, token=token)
    assert b"<item>" in resp.body


def test_feed_token_404s_when_channel_has_no_row(tmp_path, monkeypatch):
    """Fail closed: episodes with no owning channel row are not servable at all
    once enforcement is on, rather than servable by anyone."""
    _setup_tmp_db(tmp_path, monkeypatch)
    monkeypatch.setattr(feed, "BASE_URL", "https://example.test")
    monkeypatch.setattr(config, "REQUIRE_FEED_TOKENS", True)
    orphan = "UCorphan123456789012345678"
    db.upsert_episode({
        "id": "vid00000002", "channel_id": orphan, "channel_name": "Orphan",
        "title": "T", "description": "", "published": "2026-06-20T00:00:00+00:00",
        "duration": 60, "filename": "vid00000002.mp3", "filesize": 10, "thumbnail": None,
    })
    assert db.get_feed_token(orphan) is None
    with pytest.raises(HTTPException) as exc:
        main.get_feed(orphan)
    assert exc.value.status_code == 404


def test_token_ok_is_inert_while_enforcement_off(monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_FEED_TOKENS", False)
    assert main._token_ok(None, None) is True
    monkeypatch.setattr(config, "REQUIRE_FEED_TOKENS", True)
    # compare_digest would raise on a None; the guard must return False instead.
    assert main._token_ok(None, "x") is False
    assert main._token_ok("x", None) is False
    assert main._token_ok("x", "x") is True


def test_feed_url_includes_token(tmp_path, monkeypatch):
    _seed_channel_with_episode(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "BASE_URL", "https://example.test")
    url = main._feed_url(FCID)
    token = db.get_feed_token(FCID)
    assert url == f"https://example.test/feed/{FCID}.xml?token={token}"


def test_api_state_carries_all_feed_url_but_never_a_raw_token(tmp_path, monkeypatch):
    """The token may only appear inside a feed URL — never as its own field."""
    import json
    _seed_channel_with_episode(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "BASE_URL", "https://example.test")
    data = json.loads(main.api_state().body)
    assert data["all_feed_url"].startswith("https://example.test/feed/all.xml?token=")
    ch = next(c for c in data["channels"] if c["channel_id"] == FCID)
    assert "feed_token" not in ch
    assert ch["feed_settings"] == {"category": None, "language": None, "explicit": None}


def test_all_feed_route_is_not_swallowed_by_channel_route(tmp_path, monkeypatch):
    """AC3: /feed/all.xml must be registered BEFORE /feed/{channel_id}.xml.

    Starlette matches in registration order with no literal-over-parameter
    preference, so the wrong order silently routes "all" to get_feed as a
    channel_id and returns a plausible-looking "channel not found".

    Exercises the real Starlette router (Route.matches against a minimal ASGI
    scope) rather than starlette.testclient.TestClient — TestClient requires an
    optional httpx/httpx2 dependency this project doesn't otherwise need, and
    CI installs only requirements.txt + pytest, so a TestClient-based test here
    fails in CI even though it can pass locally against a dev environment that
    happens to have httpx installed. Route.matches() is the actual mechanism
    the ASGI server calls into and needs no client at all.
    """
    _setup_tmp_db(tmp_path, monkeypatch)
    paths = [getattr(r, "path", None) for r in main.app.router.routes]
    assert paths.index("/feed/all.xml") < paths.index("/feed/{channel_id}.xml")

    scope = {"type": "http", "method": "GET", "path": "/feed/all.xml"}
    for route in main.app.router.routes:
        match, _ = route.matches(scope)
        if match.value:  # Match.FULL or Match.PARTIAL
            resolved = route
            break
    else:
        pytest.fail("no route matched /feed/all.xml")
    assert resolved.endpoint is main.get_combined_feed


def test_combined_feed_requires_token_when_enforcement_on(tmp_path, monkeypatch):
    _seed_channel_with_episode(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "REQUIRE_FEED_TOKENS", True)
    with pytest.raises(HTTPException) as exc:
        main.get_combined_feed()
    assert exc.value.status_code == 404
    resp = main.get_combined_feed(token=db.get_or_create_all_feed_token())
    assert b"<item>" in resp.body


def test_delete_episode_removes_row_and_files(tmp_path, monkeypatch):
    """AC4: files + row gone, and deliberately NO skip_videos entry."""
    _setup_tmp_db(tmp_path, monkeypatch)
    audio = os.path.join(downloader._audio_dir_for(FCID), "vid00000001.mp3")
    thumb = os.path.join(downloader._thumbnail_dir_for(FCID), "vid00000001.jpg")
    for p in (audio, thumb):
        with open(p, "wb") as f:
            f.write(b"x")
    db.upsert_episode({
        "id": "vid00000001", "channel_id": FCID, "channel_name": "C", "title": "T",
        "description": "", "published": "2026-06-20T00:00:00+00:00", "duration": 1,
        "filename": "vid00000001.mp3", "filesize": 1, "thumbnail": "vid00000001.jpg",
    })

    resp = main.delete_episode_endpoint(episode_id="vid00000001")
    assert resp.status_code == 200
    assert not os.path.exists(audio)
    assert not os.path.exists(thumb)
    assert db.get_episode("vid00000001") is None
    # An explicit delete must stay re-downloadable — unlike a prune.
    assert db.get_skip_video_ids(FCID) == set()


def test_delete_episode_404s_for_unknown_id(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as exc:
        main.delete_episode_endpoint(episode_id="nope")
    assert exc.value.status_code == 404


def test_redownload_endpoint_404s_for_unknown_id(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as exc:
        main.redownload_episode_endpoint(episode_id="nope")
    assert exc.value.status_code == 404


def test_redownload_endpoint_starts_job(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    db.upsert_episode({
        "id": "vid00000001", "channel_id": FCID, "channel_name": "C", "title": "T",
        "description": "", "published": "2026-06-20T00:00:00+00:00", "duration": 1,
        "filename": "vid00000001.mp3", "filesize": 1, "thumbnail": None,
    })
    calls = []
    monkeypatch.setattr(main, "redownload_episode",
                        lambda *a: calls.append(a) or None)
    resp = main.redownload_episode_endpoint(episode_id="vid00000001")
    assert resp.status_code == 200
    # The work runs on a daemon thread; give it a moment to land.
    for _ in range(100):
        if calls:
            break
        time.sleep(0.01)
    assert calls == [("vid00000001", FCID, "C")]


def test_run_redownload_upserts_the_returned_row(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    row = {
        "id": "vid00000001", "channel_id": FCID, "channel_name": "C", "title": "Fresh",
        "description": "", "published": "2026-06-21T00:00:00+00:00", "duration": 2,
        "filename": "vid00000001.mp3", "filesize": 99, "thumbnail": None,
    }
    monkeypatch.setattr(main, "redownload_episode", lambda *a: row)
    main._run_redownload("vid00000001", FCID, "C", "T")
    assert db.get_episode("vid00000001")["title"] == "Fresh"


def test_feed_settings_saves_and_clears(tmp_path, monkeypatch):
    _seed_channel_with_episode(tmp_path, monkeypatch)
    main.set_feed_settings(channel_id=FCID, category="Comedy", language="es",
                           explicit="clean")
    row = db.get_channel_feed_settings(FCID)
    assert (row["itunes_category"], row["itunes_language"], row["itunes_explicit"]) \
        == ("Comedy", "es", "clean")
    # Blank means "use the default" — stores NULL so the value can be cleared.
    main.set_feed_settings(channel_id=FCID, category="", language="", explicit="")
    row = db.get_channel_feed_settings(FCID)
    assert (row["itunes_category"], row["itunes_language"], row["itunes_explicit"]) \
        == (None, None, None)


@pytest.mark.parametrize("overrides", [
    {"category": "Underwater Basketweaving"},
    {"explicit": "maybe"},
    {"language": "not a language tag"},
])
def test_feed_settings_rejects_bad_values(tmp_path, monkeypatch, overrides):
    _seed_channel_with_episode(tmp_path, monkeypatch)
    kwargs = {"category": "", "language": "", "explicit": "", **overrides}
    with pytest.raises(HTTPException) as exc:
        main.set_feed_settings(channel_id=FCID, **kwargs)
    assert exc.value.status_code == 400


def test_feed_settings_404s_for_unknown_channel(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as exc:
        main.set_feed_settings(channel_id="UCnope1234567890123456789",
                               category="Comedy", language="", explicit="")
    assert exc.value.status_code == 404


def test_feed_settings_rejects_bad_channel_id(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as exc:
        main.set_feed_settings(channel_id="../etc/passwd", category="",
                               language="", explicit="")
    assert exc.value.status_code == 400


def test_category_dropdown_matches_the_validated_list():
    """The rendered <select> must not offer a value the endpoint would reject."""
    for category in feed.ITUNES_CATEGORIES:
        assert f'<option value="{html.escape(category)}">' in main._PAGE


def test_new_mutating_endpoints_are_not_public():
    """They're normal authenticated dashboard mutations — Basic Auth + CSRF."""
    for path in ("/episodes/delete", "/episodes/redownload", "/channels/feed-settings"):
        assert not path.startswith(main._PUBLIC_PREFIXES)
        assert path not in main._MUTATING_GET_PATHS
