# Transit Data Pipeline (`transit-data-pipeline`)

Zero-cost, nightly GitHub Actions + Python GTFS-to-SQLite data pipeline for **Spojka** ([`SomPanSveta/spojka-android`](https://github.com/SomPanSveta/spojka-android), `dev.spojka.transit`), producing compact, read-only-optimized SQLite databases (`schema_version = 1`), standalone generated GTFS packages (`mhd_trencin_gtfs.zip`), and a rolling `manifest.json` hosted via GitHub Releases (`data-v1`).

## Enabled CZ/SK Regions (`config/regions.json`)

All 10 regions are built automatically and served from the rolling `data-v1` release:

| Region ID | Country | Coverage | Source Type |
| :--- | :---: | :--- | :--- |
| `cz_brno_jmk` | CZ | Brno a Jihomoravský kraj (IDS JMK / DPMB) | Single GTFS ZIP + automatic OSM `shapes` enricher |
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
   - Supports single `gtfs_url`, multi-archive `gtfs_urls` (automatic feed-index ID prefixing `f0_`, `f1_`, … to prevent primary/foreign-key collisions when merging urban MHD + regional feeds), and declarative `generated_gtfs` sources.
2. **Deterministic MHD Trenčín PDF + OSM → GTFS Generator** ([`scripts/generate_trencin_mhd_gtfs.py`](scripts/generate_trencin_mhd_gtfs.py))
   - Parses the official vector timetable book `Trencin-2027.pdf` (TD Transport / Transdev Slovensko) using **PyMuPDF** exact span coordinates, `TimeTable_nove_SK` legend extraction, Slovak holiday/vacation calendar evaluation (all 13 operating service rules), `prích`/`odch` dwell merging, and `K`/`J` detour filtering across all **24 MHD Trenčín lines**, **90 active stops**, **1,409 trips**, and **21,477 `stop_times`**.
   - Resolves stop coordinates from OpenStreetMap (Overpass API + compact fallback snapshot [`config/trencin_mhd_osm_cache.json.gz`](config/trencin_mhd_osm_cache.json.gz)) and builds street-accurate `shapes.txt` (`34,726` points covering `99.7%` of trips) via verified OSM route relations + a deterministic Dijkstra router over Trenčín's OSM highway graph.
   - Verified with **0 errors** against the official **MobilityData `gtfs-validator` CLI (`v9.0.1`)** and published as a standalone asset [`mhd_trencin_gtfs.zip`](https://github.com/SomPanSveta/transit-data-pipeline/releases/download/data-v1/mhd_trencin_gtfs.zip) alongside the merged `region_sk_trencin_tsk.db.gz`.
3. **Streaming GTFS → SQLite Builder** ([`scripts/gtfs_to_sqlite.py`](scripts/gtfs_to_sqlite.py))
   - Streams CSVs directly from GTFS `.zip` archives (handles UTF-8 BOM, nested folders, and post-midnight `>= 24:00:00` times stored as integer seconds).
   - Uses canonical `schema_version = 1`: `PRAGMA page_size = 4096`, `PRAGMA user_version = 1`, `WITHOUT ROWID` on `stop_times` and `shapes`, stock-Android-compatible **FTS4** `stops_fts` (`notindexed=stop_id, tokenize=unicode61`), post-load secondary indexes, `PRAGMA journal_mode = DELETE`, `ANALYZE`, `VACUUM`.
   - Compresses to deterministic `.db.gz` (level 9) and computes SHA-256 checksums for both compressed (`.db.gz`) and uncompressed (`.db`) files.
   - **Automatic OSM Route `shapes` Enricher** ([`scripts/osm_shapes_enricher.py`](scripts/osm_shapes_enricher.py)): When a region sets `"enrich_osm_shapes": true` (enabled for `cz_brno_jmk`) and its GTFS archive has `0` rows in `shapes.txt`, queries OpenStreetMap Overpass mirrors for `type=route` transit relations, stitches member ways smoothly, matches trip stop patterns with monotonic forward progression & terminal trimming, and populates `shapes` + `trips.shape_id` offline (non-fatal fallback if Overpass is unreachable).
4. **Safety-Gate Validator** ([`scripts/validate_db.py`](scripts/validate_db.py))
   - Verifies `user_version == 1`, `PRAGMA integrity_check == ok`, non-empty core tables, valid non-expired `valid_to` date (unless `allow_expired: true` is configured per region), and ASCII FTS4 smoke-test query matches.
5. **Smart-Skip & Fallback Orchestrator** ([`scripts/build_pipeline.py`](scripts/build_pipeline.py))
   - Checks HTTP `HEAD` (`ETag` / `Last-Modified`) and source SHA-256 across all upstream ZIPs and PDFs against the previous `manifest.json` to skip unchanged feeds.
   - If an upstream feed is unreachable, corrupt, or fails validation, falls back to the previous known-good manifest entry so Spojka users are never served broken data.
6. **Automated Nightly Publishing** ([`.github/workflows/build-gtfs.yml`](.github/workflows/build-gtfs.yml))
   - Runs nightly at `02:00 UTC` (plus manual `workflow_dispatch` with `region_id` and `force_rebuild`).
   - Uploads updated `out/*.db.gz`, `out/*_gtfs.zip`, and `out/manifest.json` to the rolling GitHub Release `data-v1`.

## Local Setup & Tests

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
python -m pytest -v
```

## Building & Validating Locally

Generate and validate the standalone MHD Trenčín GTFS package:

```powershell
python scripts/generate_trencin_mhd_gtfs.py `
  --osm-cache config/trencin_mhd_osm_cache.json.gz `
  --output out/mhd_trencin_gtfs.zip `
  --validator-jar path\to\gtfs-validator-cli.jar
```

Build a single GTFS ZIP directly to SQLite:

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
python scripts/build_pipeline.py --config config/regions.json --out-dir out --region-id sk_trencin_tsk
```

## Manifest Contract (`manifest.json`)

Published at `https://github.com/SomPanSveta/transit-data-pipeline/releases/download/data-v1/manifest.json`:

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-31T15:31:48Z",
  "regions": {
    "sk_trencin_tsk": {
      "id": "sk_trencin_tsk",
      "country": "SK",
      "name": {
        "cs": "Trenčín a Trenčínský kraj (MHD Trenčín + SAD Trenčín)",
        "sk": "Trenčín a Trenčiansky kraj (MHD Trenčín + SAD Trenčín)"
      },
      "timezone": "Europe/Bratislava",
      "bbox": {
        "min_lat": 48.47,
        "min_lon": 17.34,
        "max_lat": 49.33,
        "max_lon": 18.82
      },
      "version": "20261213-7bcb2ab6",
      "source_etag": "W/\"55ff13-6627c3b05ea44\"|\"6b35e4f3-491b6f\"",
      "source_last_modified": "Sun, 13 Dec 2026 04:19:25 GMT|Thu, 31 Dec 2026 05:15:31 GMT",
      "source_sha256": "...",
      "db_url": "https://github.com/SomPanSveta/transit-data-pipeline/releases/download/data-v1/region_sk_trencin_tsk.db.gz",
      "db_sha256": "...",
      "db_uncompressed_sha256": "...",
      "compressed_size_bytes": 8835134,
      "uncompressed_size_bytes": 32268288,
      "valid_from": "20250714",
      "valid_to": "20290714",
      "updated_at": "2026-12-31T15:31:48Z"
    }
  }
}
```
