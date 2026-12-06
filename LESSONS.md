# Lessons learned

## 2026-10-02 — R2 media storage (v1.16.0)

- `app/storage.py` ports bookhunt's `src/storage.js` pattern (local|r2 behind one interface, lazy SDK import, in-memory ListObjectsV2 index, fail-fast config). Callers pass their *own* module's `AUDIO_DIR`/`THUMBNAIL_DIR` into `storage.media_ref(...)` so the many existing tests that monkeypatch `downloader.AUDIO_DIR` / `main.THUMBNAIL_DIR` / `feed.THUMBNAIL_DIR` keep working. Don't move the roots into the storage module, and don't remove those module globals (monkeypatch raises if they vanish).
- Always `storage.get()` per operation; never capture the driver at import time — tests swap drivers per test.
- Tests: `tests/conftest.py` pins `STORAGE=local` and pops `R2_*` *before any app import* (`app.main` initialises storage at import), and an autouse fixture patches `storage._build_client` to raise, so no test can ever build a real S3 client. `.env` holds production R2 creds. Use the `fake_r2` fixture (`tests/fake_s3.py`) for r2 behaviour.
- The unloaded index fails *closed* for download/delete decisions (`StorageUnavailable`), and `poll_all` skips the run if it can't load. Returning "missing" on a list failure would re-download the whole library. Only cosmetic checks (channel art) swallow `StorageError`.
- Index thread-safety: hold `_lock` only for dict ops, never across network calls; `_refresh_lock` serialises refreshes; puts/deletes made while a list is in flight are queued in `_pending` and replayed onto the new index, or the older list result would erase them.
- Serving in r2 mode is a 302 to a presigned URL. HEAD needs a `head_object` presign — a presigned GET signature is invalid for HEAD. `Cache-Control: private, no-store` so nothing caches the redirect past expiry. Local mode still delegates to `StaticFiles` (Range/304 unchanged).
- botocore error messages can embed the endpoint URL (= account id). Every client call is wrapped and re-raised as a scrubbed `StorageError ... from None`. boto3 `Config` must set `connect_timeout`/`read_timeout` (v1.10.0 lesson) and `request_checksum_calculation`/`response_checksum_validation="when_required"` (R2 rejects the new default CRC headers).
- No TestClient in CI (no httpx): serving tests drive `main.app` as raw ASGI with `asyncio.run`.
- Deploy gotcha: compose defaults `STORAGE=${STORAGE:-r2}`, so `.env` must set `STORAGE=local` before the first deploy of this version, until `scripts/migrate_to_r2.py --apply` has run clean. Flipping to r2 early makes every episode look missing and polls re-download them.
- Pre-existing race (kept for parity, not fixed): `download_single` / `redownload_episode` don't take the per-channel poll lock, so a concurrent sweep of the same channel can delete a just-stored file before its DB row is written — in both modes.
- Rollout (2026-10-02/03): deployed v1.16.0 with `STORAGE=local` → `migrate_to_r2.py --apply` in the container (205 files / 5.1 GB, 0 mismatches) → re-ran it to catch episodes polled meanwhile (uploaded 2) → flipped `.env` to `STORAGE=r2` + `docker compose up -d`. First r2 poll: "0 new" on every channel, i.e. nothing looked missing. Local `data/audio` + `data/thumbnails` kept as a cold copy until explicitly deleted.
- Deploy gotcha: sentinel's `/api/deploy` (CI "Deploy to lab") refuses to pull when the real checkout has *any* untracked file — the `.claude/plans/` brief/plan from plan-build-test-deploy did it. Now gitignored; if CI deploy reports `pullStatus: refused`, check `git status` in `~/projects/slipcast`.
- R2 token: `slipcast-media` has its own bucket-scoped token (verified refused on `bookhunt-library`) — don't widen another app's token to cover it.

## 2026-10-02 — R2 redirects blocked by the UI's CSP (v1.16.1)
v1.16.0 made /audio and /thumbnails 302 to presigned R2 URLs; the dashboard CSP
(`img-src 'self'`, audio via `default-src 'self'`) silently blocked them because
CSP is enforced on **redirect targets**, not just the original URL. Server logs
showed clean 302s and the R2 objects returned 200 — the failure is only visible
in the browser console. Fix: `driver.media_origin` added to img-src + media-src.
Gotcha: when moving bytes off-origin, re-check the CSP; a test now pins both modes.

## 2026-10-17 — base image 3.12 → 3.14

- Moved to `python:3.14-slim-trixie` (CI on 3.14 as well); all 413 tests passed. 3.15.0 (released
  that day) failed: `brotli`, pulled in by `yt-dlp[default]`, had no 3.15 wheel, and slim has no
  gcc. Retry 3.15 once brotli ships wheels.
- To test a new base image, run `pip install -r requirements.txt` in a throwaway `python:<tag>`
  container. Don't use `--only-binary=:all:` here: `feedgen` is sdist-only (pure Python), so
  that flag fails for a reason unrelated to the new Python.

## 2026-10-17 — runtime-editable settings (v1.18.0)

- The Settings dialog stores overrides in the `settings` table (`config:<NAME>`) and applies them by
  assigning to `app.config` attributes. Every reader therefore has to use `config.NAME`. A
  `from app.config import NAME` freezes the env value and silently ignores the dialog;
  `tests/test_settings.py::test_no_module_freezes_an_editable_setting` guards against that. Tests
  monkeypatch `config.NAME`, not `downloader.NAME`/`feed.NAME`/`main.NAME`.
- Saving the env default deletes the override instead of storing a copy, so a later `.env` change
  still takes effect.
- Two settings have side effects beyond the attribute: POLL_INTERVAL_HOURS calls `reschedule_job`
  (job id `poll_all`; the countdown restarts), and POLL_CONCURRENCY swaps in a new ThreadPoolExecutor
  under a lock because pools can't be resized. Submissions go through `_submit_poll`.

## 2026-12-06 — non-root + app-wide failed-login attack mode
- Container now runs `user: 1000:1000`, `cap_drop: ALL`, `HOME=/tmp` (yt-dlp/node cache). It only needed root's DAC_OVERRIDE because `./data` was root-owned: fixed with `docker run --rm -v "$PWD/data":/d node:26-alpine chown -R 1000:1000 /d` (no sudo needed). If a root `docker run` re-roots `./data`, re-run that.
- The per-IP limiter (10/min) did nothing against a distributed guesser. Added attack mode: >=30 failures across all IPs in 10 min drops every IP to 3 failures/10 min. Only failures count, so correct creds from a clean IP still work (no lockout-DoS).
- `.venv` here is broken (points at the old `youtube-rss` path); run tests with `docker run --rm -v "$PWD":/w -w /w python:3.14-slim-trixie bash -c "pip install -r requirements.txt pytest && pytest"`.
