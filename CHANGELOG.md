# Changelog

All notable changes to **Transit Data Pipeline** (`transit-data-pipeline`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.2] - 2026-12-30

### Fixed
- Switched `stops_fts` virtual table from `fts5` to `fts4` (`notindexed=stop_id, tokenize=unicode61`) for universal compatibility with stock Android `SQLiteDatabase` across all Android devices (API 26–36), since AOSP SQLite is compiled with FTS4 rather than FTS5.

## [0.1.1] - 2026-12-30

### Fixed
- Run pytest via `python -m pytest -v` in `.github/workflows/ci.yml` so the repository root is on `sys.path` on Linux GitHub Actions runners.

## [0.1.0] - 2026-12-30

### Added
- **GitHub Actions Nightly Pipeline (`.github/workflows/build-gtfs.yml`):** Automated nightly cron (`02:00 UTC`) and manual `workflow_dispatch` (`region_id`, `force_rebuild`) publishing `manifest.json` and compressed `*.db.gz` databases to rolling GitHub Release `data-v1`.
- **Declarative Region Registry (`config/regions.json`):** Verified Phase 1 feeds for Brno / IDS JMK (`cz_brno_jmk`) and Trenčín / TSK (`sk_trencin_tsk`), plus Phase 2 placeholders (`cz_national`, `cz_national_rail`, `cz_praha_pid`, `sk_national`).
- **Streaming GTFS → SQLite Builder (`scripts/gtfs_to_sqlite.py`):** Builds `schema_version = 1` read-only SQLite databases (`WITHOUT ROWID` for `stop_times`/`shapes`, FTS5 `stops_fts` without diacritics, integer seconds supporting `>= 24:00:00`, 7 post-load indexes, `PRAGMA journal_mode = DELETE`, `ANALYZE`, `VACUUM`, deterministic gzip-9 + SHA-256).
- **Safety-Gate Validator (`scripts/validate_db.py`):** Validates `user_version == 1`, `PRAGMA integrity_check == ok`, non-empty core tables, expiry date (`valid_to`), and ASCII FTS5 smoke-test stop queries.
- **Smart-Skip & Fallback Orchestrator (`scripts/build_pipeline.py`):** Skips unchanged feeds via HTTP `HEAD` (`ETag`/`Last-Modified`) and source SHA-256, and falls back to the previous known-good release asset if an upstream feed fails or fails validation.
- **Automated Test Suite (`tests/test_pipeline.py` & `.github/workflows/ci.yml`):** 23 pytest unit & integration tests covering GTFS parsing, diacritics, midnight trips, validation, Smart Skip, and corrupt-feed fallback, executed automatically on every push and pull request.
