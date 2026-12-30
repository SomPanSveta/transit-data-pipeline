# Transit Data Pipeline (`transit-data-pipeline`)

Zero-cost, nightly GitHub Actions + Python GTFS-to-SQLite data pipeline for **Spoj** (`dev.spoj.transit`), producing compact, read-only-optimized SQLite databases (`schema_version = 1`) and a rolling `manifest.json` hosted via GitHub Releases (`data-v1`).

## Architecture

1. **Declarative Region Registry** ([`config/regions.json`](config/regions.json))
   - Active (Phase 1): `cz_brno_jmk` (Brno / IDS JMK) and `sk_trencin_tsk` (Trenčín / MHD Trenčín / TSK).
   - Ready for Phase 2 (`enabled: false`): `cz_national` (CIS JŘ) and `sk_national` (NAP SR).
2. **Streaming GTFS → SQLite Builder** ([`scripts/gtfs_to_sqlite.py`](scripts/gtfs_to_sqlite.py))
   - Streams CSVs directly from GTFS `.zip` archives (handles UTF-8 BOM and nested folders cleanly).
   - Uses canonical `schema_version = 1` (`PRAGMA page_size = 4096`, `PRAGMA user_version = 1`, `WITHOUT ROWID` on `stop_times` and `shapes`, `FTS5` `stops_fts` with `unicode61 remove_diacritics 2`, post-load secondary indexes, `PRAGMA journal_mode = DELETE`, `ANALYZE`, `VACUUM`).
   - Compresses to deterministic `.db.gz` (level 9) and computes SHA-256 checksums for both `.db` and `.db.gz`.
3. **Safety-Gate Validator** ([`scripts/validate_db.py`](scripts/validate_db.py))
   - Verifies `user_version == 1`, `PRAGMA integrity_check == ok`, non-empty core tables, valid non-expired `valid_to` date, and ASCII FTS5 smoke-test query matches.
4. **Smart-Skip & Fallback Orchestrator** ([`scripts/build_pipeline.py`](scripts/build_pipeline.py))
   - Checks HTTP `HEAD` (`ETag` / `Last-Modified`) and source ZIP SHA-256 against the previous `manifest.json` to skip unchanged feeds.
   - If an upstream feed is unreachable, corrupt, or fails validation, falls back to the previous known-good manifest entry so users are never served broken data.
5. **Automated Nightly Publishing** ([`.github/workflows/build-gtfs.yml`](.github/workflows/build-gtfs.yml))
   - Runs nightly at `02:00 UTC` (plus manual `workflow_dispatch` with `region_id` and `force_rebuild`).
   - Uploads updated `out/*.db.gz` and `out/manifest.json` to the rolling GitHub Release `data-v1`.

## Local Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
```

## Running Tests

```powershell
pytest -v
```

## Building & Validating Locally

Build a single GTFS ZIP directly:

```powershell
python scripts/gtfs_to_sqlite.py `
  --gtfs path\to\gtfs.zip `
  --out-db out\region_cz_brno_jmk.db `
  --out-gz out\region_cz_brno_jmk.db.gz `
  --region-id cz_brno_jmk `
  --timezone Europe/Prague

python scripts/validate_db.py `
  --db out\region_cz_brno_jmk.db.gz `
  --smoke-test-stop ceska
```

Run the full orchestrator for all enabled regions (or one region):

```powershell
python scripts/build_pipeline.py --config config/regions.json --out-dir out --force-rebuild
python scripts/build_pipeline.py --config config/regions.json --out-dir out --region-id cz_brno_jmk
```

## Manifest Contract (`manifest.json`)

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-30T02:05:00Z",
  "regions": {
    "cz_brno_jmk": {
      "id": "cz_brno_jmk",
      "country": "CZ",
      "name": {
        "cs": "Brno a Jihomoravský kraj (IDS JMK)",
        "sk": "Brno a Juhomoravský kraj (IDS JMK)"
      },
      "timezone": "Europe/Prague",
      "bbox": {
        "min_lat": 48.61,
        "min_lon": 15.54,
        "max_lat": 49.64,
        "max_lon": 17.64
      },
      "version": "20261230-abcdef12",
      "source_etag": "\"abc123\"",
      "source_last_modified": "Tue, 30 Dec 2026 00:00:00 GMT",
      "source_sha256": "...",
      "db_url": "https://github.com/SomPanSveta/transit-data-pipeline/releases/download/data-v1/region_cz_brno_jmk.db.gz",
      "db_sha256": "...",
      "db_uncompressed_sha256": "...",
      "compressed_size_bytes": 1234567,
      "uncompressed_size_bytes": 4567890,
      "valid_from": "20261201",
      "valid_to": "20270630",
      "updated_at": "2026-12-30T02:05:00Z"
    }
  }
}
```
