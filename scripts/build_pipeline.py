#!/usr/bin/env python3
"""GTFS-to-SQLite pipeline orchestrator.

Features:
- Declarative region list from config/regions.json
- HTTP HEAD Smart Skip (ETag / Last-Modified)
- Streaming GTFS ZIP download + source SHA-256 Smart Skip
- Build via gtfs_to_sqlite.py + safety-gate check via validate_db.py
- Corrupt/unreachable upstream fallback to previous manifest entry
- Atomic output of out/manifest.json and updated out/*.db.gz files
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import requests

# Support running both as `python scripts/build_pipeline.py` and `import scripts.build_pipeline`
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from gtfs_to_sqlite import SCHEMA_VERSION, build_gtfs_sqlite  # noqa: E402
from validate_db import _parse_yyyymmdd, validate_database  # noqa: E402

USER_AGENT = "SpojTransitDataPipeline/1.0 (+https://github.com/spoj-transit/transit-data-pipeline)"
DOWNLOAD_CHUNK_SIZE = 256 * 1024  # 256 KiB

logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json_file(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_previous_manifest(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    try:
        data = load_json_file(path)
        if not isinstance(data, dict) or not isinstance(data.get("regions"), dict):
            logger.warning("Previous manifest %s has unexpected format; ignoring.", path)
            return None
        return data
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read previous manifest %s: %s", path, exc)
        return None


def _normalize_header(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def head_check(
    url: str,
    session: requests.Session,
    timeout: int = 30,
) -> tuple[str | None, str | None]:
    """Perform HTTP HEAD to fetch ETag and Last-Modified headers."""
    try:
        resp = session.head(url, allow_redirects=True, timeout=timeout)
        if resp.status_code == 405:
            logger.info("HEAD not allowed (405) for %s; falling back to GET + SHA-256.", url)
            return None, None
        resp.raise_for_status()
        etag = _normalize_header(resp.headers.get("ETag"))
        last_mod = _normalize_header(resp.headers.get("Last-Modified"))
        return etag, last_mod
    except requests.RequestException as exc:
        logger.warning("HTTP HEAD failed for %s: %s", url, exc)
        return None, None


def is_entry_valid_for_skip(
    prev_entry: dict[str, Any] | None,
    prev_manifest_schema: int | None,
    allow_expired: bool,
    reference_date: dt.date,
) -> bool:
    if not prev_entry:
        return False
    if prev_manifest_schema != SCHEMA_VERSION:
        return False
    if not prev_entry.get("db_url") or not prev_entry.get("db_sha256"):
        return False
    valid_to_date = _parse_yyyymmdd(prev_entry.get("valid_to"))
    if valid_to_date is None:
        return False
    if not allow_expired and valid_to_date < reference_date:
        return False
    return True


def is_unchanged_by_headers(
    prev_entry: dict[str, Any],
    etag: str | None,
    last_modified: str | None,
) -> bool:
    prev_etag = _normalize_header(prev_entry.get("source_etag"))
    prev_last_mod = _normalize_header(prev_entry.get("source_last_modified"))

    if etag and prev_etag:
        return etag == prev_etag
    if not etag and last_modified and prev_last_mod:
        return last_modified == prev_last_mod
    return False


def download_gtfs(
    url: str,
    dest_path: Path,
    session: requests.Session,
    timeout: int = 120,
) -> tuple[str, str | None, str | None]:
    """Stream-download GTFS ZIP to disk while computing SHA-256."""
    hasher = hashlib.sha256()
    with session.get(url, stream=True, allow_redirects=True, timeout=timeout) as resp:
        resp.raise_for_status()
        etag = _normalize_header(resp.headers.get("ETag"))
        last_mod = _normalize_header(resp.headers.get("Last-Modified"))
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with dest_path.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE):
                if chunk:
                    hasher.update(chunk)
                    fh.write(chunk)
    return hasher.hexdigest(), etag, last_mod


def _make_version_string(feed_version: str, valid_from: str, source_sha256: str) -> str:
    if feed_version:
        return feed_version
    date_part = valid_from or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    return f"{date_part}-{source_sha256[:8]}"


def _build_db_url(release_base_url: str, db_filename: str) -> str:
    base = release_base_url.rstrip("/")
    return f"{base}/{db_filename}"


def process_region(
    region_cfg: dict[str, Any],
    prev_entry: dict[str, Any] | None,
    prev_manifest_schema: int | None,
    out_dir: Path,
    release_base_url: str,
    session: requests.Session,
    force_rebuild: bool = False,
    allow_expired: bool = False,
    reference_date: dt.date | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Process a single region: Smart Skip -> download -> build -> validate -> fallback."""
    region_id = region_cfg["id"]
    gtfs_url = region_cfg["gtfs_url"]
    db_filename = region_cfg.get("db_filename") or f"region_{region_id}.db.gz"
    smoke_stop = region_cfg.get("smoke_test_stop")
    ref_date = reference_date or dt.datetime.now(dt.timezone.utc).date()

    can_skip = (not force_rebuild) and is_entry_valid_for_skip(
        prev_entry, prev_manifest_schema, allow_expired, ref_date
    )

    # 1. HTTP HEAD Smart Skip
    head_etag: str | None = None
    head_last_mod: str | None = None
    if can_skip and prev_entry is not None:
        head_etag, head_last_mod = head_check(gtfs_url, session)
        if is_unchanged_by_headers(prev_entry, head_etag, head_last_mod):
            logger.info(
                "[%s] Smart Skip via HTTP HEAD (ETag=%s, Last-Modified=%s).",
                region_id,
                head_etag,
                head_last_mod,
            )
            return dict(prev_entry), "skipped_head"

    # 2. Download + Build + Validate inside isolated temp directory
    with tempfile.TemporaryDirectory(prefix=f"gtfs_build_{region_id}_") as tmp_str:
        tmp_dir = Path(tmp_str)
        zip_path = tmp_dir / f"{region_id}.zip"
        db_path = tmp_dir / f"region_{region_id}.db"
        gz_path = tmp_dir / db_filename

        try:
            source_sha256, get_etag, get_last_mod = download_gtfs(gtfs_url, zip_path, session)
        except Exception as exc:
            logger.error("[%s] Upstream download failed (%s): %s", region_id, gtfs_url, exc)
            if prev_entry is not None:
                logger.warning("[%s] Falling back to previous manifest entry.", region_id)
                return dict(prev_entry), "fallback_previous"
            return None, "failed_no_previous"

        effective_etag = get_etag or head_etag
        effective_last_mod = get_last_mod or head_last_mod

        # 3. Source SHA-256 Smart Skip
        if (
            can_skip
            and prev_entry is not None
            and prev_entry.get("source_sha256") == source_sha256
        ):
            logger.info(
                "[%s] Smart Skip via source SHA-256 (%s).",
                region_id,
                source_sha256[:12],
            )
            updated_prev = dict(prev_entry)
            if effective_etag:
                updated_prev["source_etag"] = effective_etag
            if effective_last_mod:
                updated_prev["source_last_modified"] = effective_last_mod
            return updated_prev, "skipped_sha256"

        # 4. Build SQLite + gzip
        try:
            build_result = build_gtfs_sqlite(
                gtfs_zip_path=zip_path,
                output_db_path=db_path,
                region_id=region_id,
                timezone=region_cfg.get("timezone", ""),
                output_gz_path=gz_path,
            )
        except Exception as exc:
            logger.error("[%s] GTFS-to-SQLite build failed: %s", region_id, exc)
            if prev_entry is not None:
                logger.warning("[%s] Falling back to previous manifest entry.", region_id)
                return dict(prev_entry), "fallback_previous"
            return None, "failed_no_previous"

        # 5. Validate built DB safety gate
        validation = validate_database(
            db_path=db_path,
            smoke_test_stop=smoke_stop,
            allow_expired=allow_expired,
            reference_date=ref_date,
        )
        if not validation.ok:
            logger.error(
                "[%s] Validation failed: %s", region_id, "; ".join(validation.errors)
            )
            if prev_entry is not None:
                logger.warning("[%s] Falling back to previous manifest entry.", region_id)
                return dict(prev_entry), "fallback_previous"
            return None, "failed_no_previous"

        # 6. Atomically promote .db.gz to out_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        final_gz_path = out_dir / db_filename
        staging_gz_path = out_dir / f".{db_filename}.tmp"
        shutil.copy2(gz_path, staging_gz_path)
        os.replace(staging_gz_path, final_gz_path)

        version_str = _make_version_string(
            build_result.feed_version, build_result.valid_from, source_sha256
        )
        entry: dict[str, Any] = {
            "id": region_id,
            "country": region_cfg["country"],
            "name": region_cfg["name"],
            "timezone": build_result.timezone or region_cfg.get("timezone", ""),
            "bbox": region_cfg.get("bbox"),
            "version": version_str,
            "source_etag": effective_etag,
            "source_last_modified": effective_last_mod,
            "source_sha256": source_sha256,
            "db_url": _build_db_url(release_base_url, db_filename),
            "db_sha256": build_result.gz_sha256,
            "db_uncompressed_sha256": build_result.db_sha256,
            "compressed_size_bytes": build_result.compressed_size_bytes,
            "uncompressed_size_bytes": build_result.uncompressed_size_bytes,
            "valid_from": build_result.valid_from,
            "valid_to": build_result.valid_to,
            "updated_at": build_result.built_at,
        }
        logger.info(
            "[%s] Built & validated successfully: stops=%d trips=%d stop_times=%d "
            "size=%dB -> %dB gz (%.2fs)",
            region_id,
            build_result.counts.get("stops", 0),
            build_result.counts.get("trips", 0),
            build_result.counts.get("stop_times", 0),
            build_result.uncompressed_size_bytes,
            build_result.compressed_size_bytes or 0,
            build_result.elapsed_seconds,
        )
        return entry, "rebuilt"


def run_pipeline(
    config_path: Path,
    out_dir: Path,
    previous_manifest_path: Path | None = None,
    region_id_filter: str | None = None,
    force_rebuild: bool = False,
    release_base_url: str | None = None,
    allow_expired: bool = False,
    reference_date: dt.date | None = None,
    session: requests.Session | None = None,
) -> tuple[dict[str, Any], dict[str, str], int]:
    """Run the full pipeline and write out/manifest.json.

    Returns (manifest_dict, statuses_by_region, exit_code).
    """
    config = load_json_file(config_path)
    release_tag = config.get("release_tag", "data-v1")
    if not release_base_url:
        gh_repo = os.environ.get("GITHUB_REPOSITORY", "spoj-transit/transit-data-pipeline")
        release_base_url = f"https://github.com/{gh_repo}/releases/download/{release_tag}"

    prev_manifest = load_previous_manifest(previous_manifest_path)
    prev_regions: dict[str, Any] = prev_manifest.get("regions", {}) if prev_manifest else {}
    prev_schema = prev_manifest.get("schema_version") if prev_manifest else None

    all_regions: list[dict[str, Any]] = config.get("regions", [])
    enabled_regions = [r for r in all_regions if r.get("enabled", False)]

    if region_id_filter:
        selected = [r for r in all_regions if r["id"] == region_id_filter]
        if not selected:
            raise ValueError(f"Unknown region_id: {region_id_filter!r}")
    else:
        selected = enabled_regions

    selected_ids = {r["id"] for r in selected}

    # Start with previous enabled entries for regions not targeted by a single-region run
    new_regions: dict[str, Any] = {}
    if region_id_filter:
        enabled_ids = {r["id"] for r in enabled_regions}
        for rid, entry in prev_regions.items():
            if rid in enabled_ids and rid not in selected_ids:
                new_regions[rid] = entry

    own_session = session is None
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)

    statuses: dict[str, str] = {}
    hard_failures = 0
    try:
        for region_cfg in selected:
            rid = region_cfg["id"]
            entry, status = process_region(
                region_cfg=region_cfg,
                prev_entry=prev_regions.get(rid),
                prev_manifest_schema=prev_schema,
                out_dir=out_dir,
                release_base_url=release_base_url,
                session=http,
                force_rebuild=force_rebuild,
                allow_expired=allow_expired,
                reference_date=reference_date,
            )
            statuses[rid] = status
            if entry is not None:
                new_regions[rid] = entry
            else:
                hard_failures += 1
    finally:
        if own_session:
            http.close()

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "regions": new_regions,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    staging_manifest = out_dir / ".manifest.json.tmp"
    with staging_manifest.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(staging_manifest, manifest_path)

    exit_code = 1 if hard_failures > 0 else 0
    return manifest, statuses, exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build and validate GTFS SQLite databases and emit manifest.json."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/regions.json"),
        help="Path to regions.json config",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("out"),
        help="Output directory for *.db.gz and manifest.json",
    )
    parser.add_argument(
        "--previous-manifest",
        type=Path,
        default=None,
        help="Optional path to previous manifest.json for Smart Skip and fallback",
    )
    parser.add_argument(
        "--region-id",
        default=None,
        help="Optional single region ID to process",
    )
    parser.add_argument(
        "--force-rebuild",
        action="store_true",
        help="Bypass HTTP HEAD / SHA-256 Smart Skip and rebuild",
    )
    parser.add_argument(
        "--release-base-url",
        default=None,
        help="Base URL for db_url links in manifest.json",
    )
    parser.add_argument(
        "--allow-expired",
        action="store_true",
        help="Allow expired valid_to dates during validation",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    _, statuses, exit_code = run_pipeline(
        config_path=args.config,
        out_dir=args.out_dir,
        previous_manifest_path=args.previous_manifest,
        region_id_filter=args.region_id or None,
        force_rebuild=args.force_rebuild,
        release_base_url=args.release_base_url,
        allow_expired=args.allow_expired,
    )
    print(json.dumps({"statuses": statuses, "exit_code": exit_code}, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
