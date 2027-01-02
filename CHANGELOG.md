# Changelog

All notable changes to **Transit Data Pipeline** (`transit-data-pipeline`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.8.8] - 2027-01-02

### Fixed
- **100% MHD Trenčín road-snapped shapes coverage (`scripts/mhd_gtfs_common.py`):** keep public `highway=service, service=driveway` segments in `_OsmRoadRouter` with a deterrent weight (`2.4x`) instead of dropping them, while still excluding `parking_aisle` and `access=private|no` ways (unless bus/PSV allowed). Previously unrouted stop `Biskupice, SOŠ LT` now snaps cleanly onto the road network, raising MHD Trenčín shape coverage from 1,405/1,409 to **1,409/1,409 (100%)** (`MHD_TN_2_7`, `MHD_TN_P5_3`, `MHD_TN_P5_8`, `MHD_TN_P5_10`, all max stop distances `9.6–94.5 m <= 98 m`).
- **Strip sentinel & out-of-range GTFS `shapes.txt` coordinates (`scripts/gtfs_to_sqlite.py`):** `_load_shapes` now rejects out-of-range WGS84 coordinates and sentinel placeholders (`abs(lat) <= 1.0` or `abs(lon) <= 1.0`), permanently removing 2,084 `(-1.0, -1.0)` sentinel points from SAD Trenčín (`f1_shp_*`) and protecting all 16 regions.

## [0.8.7] - 2027-01-02

### Added
- **Automatic MHD Trenčín PDF discovery (`generate_trencin_mhd_gtfs.py`, `build_pipeline.py`, `config/regions.json`):** added `discover_trencin_pdf_url()` scraping `https://trencin.transdev.sk/cestovny-poriadok/` for the latest `Trencin-YYYY*.pdf` timetable book with automatic fallback to `pdf_url`.

## [0.8.6] - 2027-01-02

### Fixed
- **Slovak National Rail (`sk_national_rail`) 2026/2027 timetable:** switched `sk_national_rail` from the stale `transiq.xhyrom.dev/gtfs/sk/zssk.zip` mirror (expired `2026-12-12`) to the official `data.slovensko.sk` ŽSR/ZSSK open-data dataset (`ebeeedf1-aca2-451a-bdc0-35d536714888`, valid `2026-12-13` – `2027-12-11`), with automatic dynamic `downloadUrl` resolution via `resolve_slovensko_sk_gtfs_url()` and removed `allow_expired: true`.

## [0.8.5] - 2027-01-01

### Added
- **Offline end-to-end tests for the city MHD generators** (`tests/test_nitra_generate_end_to_end.py`, `tests/test_mhd_generators_end_to_end.py`): Nitra, Trenčín, Trnava, Banská Bystrica and Poprad now run the full `generate_*_mhd_gtfs()` orchestration (calendars → OSM stop resolution from the committed Overpass snapshots → shapes → deterministic GTFS ZIP → SQLite build → `validate_database`) and their CLI (`main()`, including `--validator-jar` exit codes) with the PDF parser replaced by synthetic timetables. Also covers the Overpass fetch / cache / fallback paths and PDF download.
- **Validator safety-gate tests** (`tests/test_validate_db_guards.py`): missing/empty/corrupt DBs, gzip handling, expired feeds (`allow_expired`), invalid-coordinate quality gate, FTS smoke-test failures and CLI exit codes.
- Coverage of `scripts/` rose from 71 % to 80 % (Nitra 29 → 96 %, Trenčín 29 → 87 %, Trnava 61 → 80 %, Poprad 56 → 77 %, Banská Bystrica 53 → 68 %, `validate_db.py` 76 → 89 %); 104 tests.

## [0.8.4] - 2027-01-01

### Changed
- **Code quality tooling:** added `ruff.toml` (pyflakes `F`, pycodestyle `E4/E7/E9`, isort `I`, pyupgrade `UP`, stale-`noqa` `RUF100`) and a `ruff check scripts tests` step to CI; CI now also reports `pytest-cov` coverage (`ruff`, `pytest-cov` added to `requirements-dev.txt`).
- Cleaned up 70+ findings across `scripts/` and `tests/` with safe auto-fixes only: unused imports, import ordering, deprecated `typing` imports (`collections.abc`), `datetime.UTC`, quoted annotations and redundant `.encode("utf-8")`. No behavior change (75 tests pass, 72 % coverage).
- The deliberate `sys.path` bootstrap (`E402`) and the generators' helper re-exports (`F401`) are documented as per-file ignores instead of scattered `# noqa` comments.

## [0.8.3] - 2027-01-01

### Fixed
- Restored `CHANGELOG.md` diacritics/emoji that the `0.8.2` release commit had accidentally re-encoded (mojibake such as `TrenÄŤÃ­n`); file is back to clean UTF-8 without BOM.

## [0.8.2] - 2027-01-01

### Changed
- Removed unused `_COMMA_NO_SPACE_RE` regex from `scripts/gtfs_to_sqlite.py` (code-review cleanup; no behavior change).

## [0.8.1] - 2027-01-01

### Fixed
- **MHD Martin / Vrútky Snapshot Fallback for CI Runners (`config/martin_mhd_timetables.json.gz`, `config/regions.json`, `scripts/build_pipeline.py`):**
  - Committed official DPMM `timetables.json` snapshot (`config/martin_mhd_timetables.json.gz`, `mtime=0`, `364,830 B` raw / `63,759 B` gzipped) and wired `"fallback_source_path"` on `sk_zilina_zsk` so GitHub Actions runners that receive `403 Forbidden` from `mhdmt.sk` seamlessly fall back to the verified snapshot while preferring live downloads when reachable and computing identical decompressed `source_sha256` (plus `Referer: https://www.dpmmartin.sk/` header).
- **Atomic Post-Validation GTFS Artifact Promotion (`scripts/build_pipeline.py`):**
  - Promoted `out/mhd_*_gtfs.zip` artifacts atomically only after `validate_database(...)` passes (alongside `region_*.db.gz`) so failed regional validations never leave unvalidated GTFS ZIPs in `out/`.
- **Košice Region Coordinate Threshold (`config/regions.json`):**
  - Configured `"min_valid_coords_pct": 80.0` on `sk_kosice_ksk` to accommodate upstream `transiq` `eurobus`/`arriva-michalovce` feeds (`85.12%` valid coords).
- **Pipeline Regression Tests (`tests/test_pipeline.py`):**
  - Added regression coverage for `.json.gz` `fallback_source_path` handling on HTTP `403` and post-validation `artifact_filename` non-promotion on failed validation (75 total passing pytest tests).

## [0.8.0] - 2027-01-01

### Added
- **Shared Slovak MHD/OSM Infrastructure (`scripts/mhd_gtfs_common.py`, `scripts/generate_trencin_mhd_gtfs.py`):**
  - Extracted reusable PDF/OSM GTFS infrastructure (Slovak holiday & 4-digit year date parser, `isybus` spaced-caron repair, Overpass `bus`/`trolleybus` fetcher, stop clustering, OSM relation matcher + Dijkstra road router, deterministic GTFS ZIP writer, MobilityData `gtfs-validator` runner, and WAF-compatible `browser_headers`) while keeping `scripts/generate_trencin_mhd_gtfs.py` 100% backwards compatible.
- **5 New Deterministic Official-Source + OpenStreetMap → GTFS Generators & Committed Overpass Caches:**
  - **MHD Nitra** (`scripts/generate_nitra_mhd_gtfs.py`, `config/nitra_mhd_osm_cache.json.gz`): Parses official TD Transport `Nitra-2026.pdf` (29 lines, 233 stops, 2,391 trips, 41,354 `stop_times`, 78,618 shape points, 100% OSM shape coverage).
  - **MHD Banská Bystrica** (`scripts/generate_banska_bystrica_mhd_gtfs.py`, `config/banska_bystrica_mhd_osm_cache.json.gz`): Discovers and parses all 30 official SAD Zvolen / DPMBB line PDFs (`route_type=11` trolleybuses `1–8` + `isybus` buses `20–100`), emitting dual-agency GTFS (30 lines, 152 stops, 2,141 trips, 32,907 `stop_times`, 155 unique shapes / 65,116 points).
  - **MHD Trnava** (`scripts/generate_trnava_mhd_gtfs.py`, `config/trnava_mhd_osm_cache.json.gz`): Discovers and parses all 9 official ARRIVA Trnava 2027 line PDFs (`Timetable` PUA glyph decoding + `24.12.2026–3.1.2027` free-day regime override), emitting 9 lines, 84 stops, 948 trips, 17,054 `stop_times`, 74 shapes / 35,334 points.
  - **MHD Martin / Vrútky** (`scripts/generate_martin_mhd_gtfs.py`, `config/martin_mhd_osm_cache.json.gz`): Parses official DPMM `mhdmt.sk/uploads/timetables.json` with transitive `dayTypeRef` resolution, mark-aware trip-chain reconstruction, terminal arrival inference, and `minedu.sk` Žilinský kraj school holidays (29 lines, 98 stops, 1,135 trips, 22,655 `stop_times`, 89 shapes / 32,516 points).
  - **MHD Poprad** (`scripts/generate_poprad_mhd_gtfs.py`, `config/poprad_mhd_osm_cache.json.gz`): Discovers and parses all 10 official SAD Poprad TransData line PDFs with wrapped-legend date parsing (10 lines, 63 stops, 452 trips, 7,330 `stop_times`, 32,938 shape points).
- **Pipeline Integration & Per-Region Coordinate Guard (`config/regions.json`, `scripts/build_pipeline.py`, `scripts/validate_db.py`):**
  - Wired all 5 new generators into `config/regions.json` (`sk_nitra_nsk`, `sk_banska_bystrica_bbsk`, `sk_trnava_ttsk`, `sk_zilina_zsk`, `sk_presov_psk`) and `scripts/build_pipeline.py` via declarative `GENERATOR_REGISTRY`, `browser_headers()` WAF protection, single-pass multi-PDF HTML index discovery + `HEAD`/SHA-256 Smart Skip, and atomic `out/mhd_*_gtfs.zip` artifact promotion.
  - Added configurable per-region `min_valid_coords_pct` in `scripts/validate_db.py` and `config/regions.json` (`80.0` for Nitra, `75.0` for Trnava, `65.0` for Banská Bystrica, `60.0` for Prešov, default `90.0` elsewhere) to accommodate upstream `(-1.0, -1.0)` sentinel coordinates in `transiq` regional feeds while keeping below-90% warnings visible.
- **Verification & Automated Test Suites (`tests/test_*_mhd_gtfs.py`, `tests/test_pipeline.py`):**
  - Verified all 6 standalone MHD GTFS feeds pass MobilityData `gtfs-validator` with **0 errors**, all 5 merged regional DBs pass `validate_db.py` with cross-feed pedestrian transfers, and all **73 pytest tests** pass.

## [0.7.0] - 2027-01-01

### Added
- **Cross-Feed Pedestrian Transfer Generation (`scripts/gtfs_to_sqlite.py`):**
  - Multi-ZIP regional builds (e.g. `sk_trencin_tsk`, `sk_presov_psk`, `sk_bratislava_idsbk`, `sk_kosice_ksk`, `sk_zilina_zsk`, `sk_banska_bystrica_bbsk`, `sk_nitra_nsk`, `sk_trnava_ttsk`) now automatically generate bidirectional `transfers` (`transfer_type = 2`, realistic walking time) between stops from different carriers within `<= 200 m`, enabling seamless MHD ↔ regional bus routing in RAPTOR.
- **Stop Name / Headsign Cleanup & Missing Headsign Backfill (`scripts/gtfs_to_sqlite.py`):**
  - Added deterministic `clean_display_name()` normalization (fixing missing spaces after commas like `Praha,Obora` → `Praha, Obora`, stray spaces before commas, and double spaces).
  - Automatically backfills empty `trip_headsign` values from each trip's terminal stop name.
- **Expanded OSM Route Shapes Enrichment (`config/regions.json`):**
  - Enabled `"enrich_osm_shapes": true` for **`cz_plzen_pmdp`** (Plzeň trams, trolleybuses, buses) and **`sk_national_rail`** (Slovak railway tracks).
- **Data Quality Metrics & Coordinate Sanity Guard (`scripts/validate_db.py`, `tests/test_pipeline.py`):**
  - Added `stats.quality` (`valid_coords_pct`, `headsign_coverage_pct`, `shapes_coverage_pct`, `transfers_count`) and a `>= 90%` valid CZ/SK coordinate safety gate to prevent corrupt upstream feeds from overwriting healthy `data-v1` databases.

## [0.6.0] - 2027-01-01

### Added
- **Complete CZ & SK Open-Data Transit Coverage (10 → 16 Enabled Regions in `config/regions.json`):**
  - **Czech Republic (+3 missing standalone GTFS systems excluded from `cz-jdf-filtered-gtfs.zip`):**
    - `cz_zlin_idzk`: Zlínský kraj (IDZK + MHD Zlín-Otrokovice / DSZO) via official KOVED DataHub (`https://datahub.idzk.cz/IDZK_GTFS.zip`).
    - `cz_plzen_pmdp`: Plzeň MHD (PMDP) via `https://jizdnirady.pmdp.cz/jr/gtfs`.
    - `cz_olomouc_dpmo`: Olomouc MHD (DPMO) via `https://www.dpmo.cz/doc/dpmo-olomouc-cz.zip`.
  - **Slovakia (+3 remaining Slovak regions — now covering all 8 Slovak Kraje):**
    - `sk_banska_bystrica_bbsk`: Banskobystrický kraj (IDS BBSK — `sad-zvolen-as.zip` + `sad-lucenec-as.zip`).
    - `sk_nitra_nsk`: Nitriansky kraj (`arriva-nitra-as.zip` + `arriva-nove-zamky-as.zip`).
    - `sk_trnava_ttsk`: Trnavský kraj (`arriva-trnava-as.zip` + `sad-dunajska-streda-as.zip` + Kompa Vojka–Kyselica `kompa-vojka/gtfs.zip`).
- **Enriched Existing Slovak Multi-ZIP Regions:**
  - `sk_trencin_tsk`: Added official `gtfs.transdata.sk/SADPD/gtfs.zip` (SAD Prievidza — Horná Nitra, Prievidza, Partizánske, Bánovce n. B. + MHD Bánovce).
  - `sk_presov_psk`: Added `sad-poprad-as.zip` (Poprad, Vysoké Tatry, Kežmarok, Stará Ľubovňa) and `sad-humenne-as.zip` (Humenné, Vranov n. T., Snina).
  - `sk_bratislava_idsbk`: Added `slovak-lines-express-as.zip` (Bratislava ↔ Vienna Airport).
- Updated `tests/test_pipeline.py` (`test_regions_json_phase3_enabled_regions`) for all 16 enabled CZ/SK regions.

### Documentation
- Updated `README.md` with full documentation and CLI usage for the deterministic MHD Trenčín PDF + OSM → GTFS generator (`scripts/generate_trencin_mhd_gtfs.py`), standalone `data-v1/mhd_trencin_gtfs.zip` publishing, and `generated_gtfs` pipeline support.

## [0.5.0] - 2026-12-31

### Added
- **Deterministic MHD Trenčín PDF + OpenStreetMap → GTFS Generator (`scripts/generate_trencin_mhd_gtfs.py`, `config/trencin_mhd_osm_cache.json.gz`):**
  - Parses the official vector timetable book `Trencin-2027.pdf` (`13.12.2026 – 11.12.2027`) published by TD Transport, s. r. o. (Transdev Slovensko) using PyMuPDF exact span coordinates, dynamic `"Zoznam zastávok"` table segmentation (single, vertically stacked, side-by-side `"opačný smer"`, and `"TČ"` tariff-column tables), and `TimeTable_nove_SK` glyph legend extraction.
  - Evaluates all 13 Slovak service calendar combinations (`X`, `+`, `1..7`, `ba`, `fb`, `fc`, `fd`, `fe`, `ff`, `ec`, `ed`, `ee`, `eg`, `eh`, `ei`), statutory Slovak public holidays (`dni pracovného pokoja`), school vacations, year-end special schedules (`23.12. – 8.1.`), transfer-hub `prích`/`odch` dwell merging, request-stop flags (`D`), wheelchair accessibility (`H`), and post-midnight (`>= 24:00:00`) trip rollovers across all **24 MHD Trenčín lines** (`1, 2, 3, 4, 6, 7, 8, 11, 16, 23, 24, 25, P5, P6, P7, A–F, N1–N3`), **90 active stops**, **1,409 trips**, and **21,477 `stop_times`**.
  - Resolves all stop coordinates from OpenStreetMap via Overpass API and builds street-accurate `shapes.txt` (`34,726` points across `1,405 / 1,409` trips = `99.7%`) by combining verified `<= 98 m` OSM bus route relations with a deterministic Dijkstra road-network bus router over Trenčín's OSM highway graph.
  - Verified against the official **MobilityData `gtfs-validator` v9.0.1 CLI** with **0 errors** (`"errors": []`) and **0 structural/speed/shape/calendar warnings**.
- **Declarative `generated_gtfs` Pipeline Support (`scripts/build_pipeline.py`, `config/regions.json`, `.github/workflows/build-gtfs.yml`):**
  - `sk_trencin_tsk` now automatically generates `out/mhd_trencin_gtfs.zip`, publishes it as a standalone downloadable GTFS asset in the rolling `data-v1` GitHub Release, and merges it with regional `sad-trencin-as.zip` into `region_sk_trencin_tsk.db.gz` with combined PDF + ZIP `ETag` / `Last-Modified` / SHA-256 Smart Skip.
- **MHD Trenčín Generator Test Suite (`tests/test_trencin_mhd_gtfs.py`):** Added 6 unit and integration tests covering Slovak mixed-case route title formatting, statutory holiday & year-end calendar evaluation, `calendar_dates`-only irregular services, OSM stop resolution, and OSM road-network shape routing (47 total pytest tests).

## [0.4.0] - 2026-12-31

### Added
- **Automatic OpenStreetMap Transit Route `shapes` Enricher (`scripts/osm_shapes_enricher.py`, `scripts/gtfs_to_sqlite.py`, `scripts/build_pipeline.py`):**
  - Regions in `config/regions.json` with `"enrich_osm_shapes": true` whose upstream GTFS feed omits `shapes.txt` (`0` rows in `shapes`) are now automatically enriched with precomputed offline route polylines from OpenStreetMap `type=route` transit relations (`tram`, `light_rail`, `trolleybus`, `bus`, `train`) before `ANALYZE`, `VACUUM`, and gzip compression. Feeds that already provide official `shapes.txt` keep theirs untouched.
  - Queries Overpass API with 3 fallback mirrors (`overpass-api.de`, `overpass.kumi.systems`, `maps.mail.ru`), polite `User-Agent`, 45s timeout, retry/backoff, and non-fatal savepoint rollback resilience so nightly `02:00 UTC` builds still succeed cleanly if Overpass is unreachable.
  - Clean endpoint-proximity way stitching (orienting reversed first/adjacent ways, filtering `platform*` / `stop*` members, healing out-of-order split ways, and splitting discontinuities to prevent multi-kilometer jump lines), extended GTFS mode matching (including `route_type = 800` for Brno trolleybuses and PTv1 bidirectional relations), dynamic-programming monotonic forward stop alignment (`median <= 180 m`), and exact first-to-last GTFS stop terminal trimming.
- **Enabled Offline OSM Shapes on Brno & IDS JMK (`config/regions.json`):** Set `"enrich_osm_shapes": true` on `cz_brno_jmk`, enriching 269 routes (11/12 trams, 14/14 trolleybuses, 25/28 trains, 219 buses) and 47,746 trips (`1,500` unique shapes / `770,196` points) with 0 ms offline SQLite `shapes`.
- **OSM Shapes Test Suite (`tests/test_osm_shapes.py`):** Added 14 unit and integration tests covering reversed-way stitching, split-way healing, forward vs. reverse direction matching, terminal loop & short-turn trimming, official `shapes.txt` preservation, Overpass mirror failover, and graceful non-fatal fallback (41 total pytest tests).

## [0.3.1] - 2026-12-31

### Fixed
- **Brno & IDS JMK (`cz_brno_jmk`) GTFS source:** Switched `gtfs_url` in `config/regions.json` from the stale ArcGIS mirror (`379d2e9a7907460c8ca7fda1f3e84328`, lagging behind live exports) to the official KORDIS JMK static feed (`https://kordis-jmk.cz/gtfs/gtfs.zip`), ensuring sequential `trip_id` values match the live `https://kordis-jmk.cz/gtfs/gtfsReal.dat` GTFS-RT feed 1:1.

### Documentation
- Updated `README.md` with the **Spojka** app name (`dev.spojka.transit`, `SomPanSveta/spojka-android`), full table of all 10 live CZ/SK regions, multi-ZIP `gtfs_urls` merging, and Android-compatible FTS4 documentation.

## [0.3.0] - 2026-12-30

### Added
- **Phase 3 CZ/SK Regions Enabled (`config/regions.json`):** Verified HTTP 200 and enabled 5 additional live regions (bringing total enabled regions from 5 to 10):
  - `sk_bratislava_idsbk` (Bratislava a Bratislavský kraj — multi-ZIP merge of DPB urban MHD `dpb.zip` + IDS BK regional buses `ids-bk_regional.zip`, `smoke_test_stop: "Hlavna stanica"`)
  - `sk_kosice_ksk` (Košice a Košický kraj — IDS Východ regional multi-ZIP merge of `eurobus-as.zip` + `arriva-michalovce-as.zip`, `smoke_test_stop: "Kosice"`, ready to merge DPMK MHD once a public GTFS feed is published)
  - `sk_zilina_zsk` (Žilina a Žilinský kraj — IDS ŽSK regional multi-ZIP merge of `sad-zilina-as.zip` + `arriva-liorbus-as.zip`, `smoke_test_stop: "Zilina"`, ready to merge DPMŽ MHD once a public GTFS feed is published)
  - `sk_presov_psk` (Prešov a Prešovský kraj — multi-ZIP merge of DPMP urban MHD `dpmp.zip` + `sad-presov-sk.zip`, `smoke_test_stop: "Trojica"`)
  - `cz_national_bus` (Česká republika — celostátní autobusy CIS JŘ / JDF via `cz-jdf-filtered-gtfs.zip`, `smoke_test_stop: "Praha"`)
- **Phase 3 Region Registry Tests (`tests/test_pipeline.py`):** Updated registry assertions to validate all 10 enabled regions, bounding boxes, localized `cs`/`sk` names, `db_filename` conventions, and non-expired status for all new regions.

## [0.2.0] - 2026-12-30

### Added
- **Multi-ZIP Feed Merge (`gtfs_urls`):** Enhanced `scripts/gtfs_to_sqlite.py` and `scripts/build_pipeline.py` to accept either a single `gtfs_url` (100% backwards compatible) or a `gtfs_urls` list to merge multiple GTFS ZIP archives into a single regional SQLite database. When merging more than one feed, all feed-scoped IDs (`stop_id`, `parent_station`, `route_id`, `agency_id`, `trip_id`, `service_id`, `block_id`, `shape_id`) are prefixed by feed index (`f0_`, `f1_`, ...) to prevent primary/foreign-key collisions, and combined `ETag` / `Last-Modified` / SHA-256 digests power Smart Skip across all feeds.
- **Phase 2 CZ/SK Regions Enabled (`config/regions.json`):** Verified HTTP 200 and enabled 5 live regions:
  - `cz_brno_jmk` (Brno & IDS JMK)
  - `sk_trencin_tsk` (Trenčín & TSK — configured via `gtfs_urls` with `sad-trencin-as.zip`, ready to merge MHD Trenčín once a public feed is published)
  - `cz_praha_pid` (Praha a Středočeský kraj — PID, `smoke_test_stop: "Muzeum"`)
  - `sk_national_rail` (Slovensko vlaky — ŽSR / ZSSK, aligned with Android `RegionRegistry.REGION_SK_NATIONAL_RAIL`, `smoke_test_stop: "Bratislava"`, with per-region `allow_expired: true` while upstream transitions to 2026/27 timetable)
  - `cz_national_rail` (Česká republika vlaky — SŽ / CZPTT, `smoke_test_stop: "Praha"`)
- **Per-Region `allow_expired` Flag (`scripts/build_pipeline.py`):** Regions in `config/regions.json` can now declare `"allow_expired": true` to bypass expiry rejection during validation and Smart Skip without relaxing the global safety gate for other regions.
- **Multi-ZIP Unit Tests (`tests/test_pipeline.py`):** Added pytest tests covering multi-ZIP ID-collision prevention, cross-feed FTS4 stop search, combined Smart Skip (`ETag` & SHA-256), and Phase 2 region registry verification.

### Changed
- Set explicit `timeout-minutes: 45` on the `build-gtfs` job in `.github/workflows/build-gtfs.yml` to accommodate all 5 enabled regions.
- Retained `stops_fts` as **FTS4** (`notindexed=stop_id, tokenize=unicode61`) for universal stock Android SQLite compatibility.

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
