# Transit Data Pipeline (`transit-data-pipeline`)

Zero-cost, nightly GitHub Actions + Python GTFS-to-SQLite data pipeline for **Spojka** ([`SomPanSveta/spojka-android`](https://github.com/SomPanSveta/spojka-android), `dev.spojka.transit`), producing compact, read-only-optimized SQLite databases (`schema_version = 1`) and a rolling `manifest.json` hosted via GitHub Releases (`data-v1`).

## Enabled CZ/SK Regions (`config/regions.json`)

All 10 regions are built automatically and served from the rolling `data-v1` release:

| Region ID | Country | Coverage | Source Type |
| :--- | :---: | :--- | :--- |
| `cz_brno_jmk` | CZ | Brno a Jihomoravský kraj (IDS JMK / DPMB) | Single GTFS ZIP |
| `sk_trencin_tsk` | SK | Trenčín a Trenčiansky kraj (MHD Trenčín + SAD Trenčín) | Multi-ZIP merge (`Trencin-2027.pdf` + OSM generator + `sad-trencin-as`) |
| `cz_praha_pid` | CZ | Praha a Středočeský kraj (PID) | Single GTFS ZIP |
| `cz_national_rail` | CZ | Česká republika — vlaky (SŽ / CZPTT) | Single GTFS ZIP |
| `cz_national_bus` | CZ | Česká republika — celostátní autobusy (CIS JŘ / JDF) | Single GTFS ZIP |
| `sk_national_rail` | SK | Slovensko — vlaky (ŽSR / ZSSK) | Single GTFS ZIP |
| `sk_bratislava_idsbk` | SK | Bratislava a Bratislavský kraj (IDS BK / DPB) | Multi-ZIP merge (`dpb` + `ids-bk`) |
| `sk_kosice_ksk` | SK | Košice a Košický kraj (IDS Východ — eurobus / ARRIVA) | Multi-ZIP merge |
| `sk_zilina_zsk` | SK | Žilina a Žilinský kraj (IDS ŽSK — SAD Žilina / ARRIVA) | Multi-ZIP merge |
| `sk_presov_psk` | SK | Prešov a Prešovský kraj (DPMP / SAD Prešov) | Multi-ZIP merge |

## Architecture

1. **Declarative Region Registry** ([`config/regions.json`](config/regions.json))
   - Supports both single `gtfs_url` and multi-archive `gtfs_urls` (automatic feed-index ID prefixing `f0_`, `f1_`, … to prevent primary/foreign-key collisions when merging urban MHD + regional feeds).
2. **Streaming GTFS → SQLite Builder** ([`scripts/gtfs_to_sqlite.py`](scripts/gtfs_to_sqlite.py))
   - Streams CSVs directly from GTFS `.zip` archives (handles UTF-8 BOM, nested folders, and post-midnight `>= 24:00:00` times stored as integer seconds).
   - Uses canonical `schema_version = 1`: `PRAGMA page_size = 4096`, `PRAGMA user_version = 1`, `WITHOUT ROWID` on `stop_times` and `shapes`, stock-Android-compatible **FTS4** `stops_fts` (`notindexed=stop_id, tokenize=unicode61`), post-load secondary indexes, `PRAGMA journal_mode = DELETE`, `ANALYZE`, `VACUUM`.
   - Compresses to deterministic `.db.gz` (level 9) and computes SHA-256 checksums for both compressed (`.db.gz`) and uncompressed (`.db`) files.
   - **Automatic OSM Route `shapes` Enricher** ([`scripts/osm_shapes_enricher.py`](scripts/osm_shapes_enricher.py)): When a region sets `"enrich_osm_shapes": true` (enabled for `cz_brno_jmk`) and its GTFS archive has `0` rows in `shapes.txt`, queries OpenStreetMap Overpass mirrors for `type=route` transit relations, stitches member ways smoothly, matches trip stop patterns with monotonic forward progression & terminal trimming, and populates `shapes` + `trips.shape_id` offline (non-fatal fallback if Overpass is unreachable).
3. **Safety-Gate Validator** ([`scripts/validate_db.py`](scripts/validate_db.py))
   - Verifies `user_version == 1`, `PRAGMA integrity_check == ok`, non-empty core tables, valid non-expired `valid_to` date (unless `allow_expired: true` is configured per region), and ASCII FTS4 smoke-test query matches.
4. **Smart-Skip & Fallback Orchestrator** ([`scripts/build_pipeline.py`](scripts/build_pipeline.py))
   - Checks HTTP `HEAD` (`ETag` / `Last-Modified`) and source ZIP SHA-256 against the previous `manifest.json` to skip unchanged feeds.
   - If an upstream feed is unreachable, corrupt, or fails validation, falls back to the previous known-good manifest entry so Spojka users are never served broken data.
5. **Automated Nightly Publishing** ([`.github/workflows/build-gtfs.yml`](.github/workflows/build-gtfs.yml))
   - Runs nightly at `02:00 UTC` (plus manual `workflow_dispatch` with `region_id` and `force_rebuild`).
   - Uploads updated `out/*.db.gz` and `out/manifest.json` to the rolling GitHub Release `data-v1`.

## Local Setup & Tests

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
python -m pytest -v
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
  --smoke-test-stop "Hlavni nadrazi"
```

Run the full orchestrator for all enabled regions (or a single region):

```powershell
python scripts/build_pipeline.py --config config/regions.json --out-dir out --force-rebuild
python scripts/build_pipeline.py --config config/regions.json --out-dir out --region-id cz_brno_jmk
```

## Manifest Contract (`manifest.json`)

Published at `https://github.com/SomPanSveta/transit-data-pipeline/releases/download/data-v1/manifest.json`:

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
