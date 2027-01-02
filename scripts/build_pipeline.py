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
import dataclasses
import datetime as dt
import gzip
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

# Support running both as `python scripts/build_pipeline.py` and `import scripts.build_pipeline`
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from generate_banska_bystrica_mhd_gtfs import DEFAULT_INDEX_URL as BB_DEFAULT_INDEX_URL
from generate_banska_bystrica_mhd_gtfs import (
    discover_banska_bystrica_pdf_urls,
    generate_banska_bystrica_mhd_gtfs,
)
from generate_martin_mhd_gtfs import DEFAULT_SOURCE_URL as MARTIN_DEFAULT_SOURCE_URL
from generate_martin_mhd_gtfs import generate_martin_mhd_gtfs
from generate_nitra_mhd_gtfs import DEFAULT_PDF_URL as NITRA_DEFAULT_PDF_URL
from generate_nitra_mhd_gtfs import generate_nitra_mhd_gtfs
from generate_poprad_mhd_gtfs import DEFAULT_INDEX_URL as POPRAD_DEFAULT_INDEX_URL
from generate_poprad_mhd_gtfs import (
    discover_poprad_pdf_urls,
    generate_poprad_mhd_gtfs,
)
from generate_trencin_mhd_gtfs import DEFAULT_PDF_URL as TRENCIN_DEFAULT_PDF_URL
from generate_trencin_mhd_gtfs import (
    discover_trencin_pdf_url,
    generate_trencin_mhd_gtfs,
)
from generate_trnava_mhd_gtfs import DEFAULT_INDEX_URL as TRNAVA_DEFAULT_INDEX_URL
from generate_trnava_mhd_gtfs import (
    discover_trnava_pdf_urls,
    generate_trnava_mhd_gtfs,
)
from gtfs_to_sqlite import SCHEMA_VERSION, build_gtfs_sqlite
from mhd_gtfs_common import PDF_USER_AGENT, browser_headers
from validate_db import _parse_yyyymmdd, validate_database

REPO_ROOT = SCRIPT_DIR.parent

USER_AGENT = "SpojTransitDataPipeline/1.0 (+https://github.com/spoj-transit/transit-data-pipeline)"
DOWNLOAD_CHUNK_SIZE = 256 * 1024  # 256 KiB

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class GeneratorSpec:
    kind: str  # "single_file" | "multi_pdf_index"
    default_url: str
    accept: str
    fn: Callable[..., dict[str, Any]]
    fn_name: str
    path_kwarg: str
    url_kwarg: str
    file_ext: str = ".pdf"
    discover_fn: Callable[[str, str], list[str]] | None = None
    discover_name: str | None = None


GENERATOR_REGISTRY: dict[str, GeneratorSpec] = {
    "trencin_mhd_pdf_osm": GeneratorSpec(
        kind="single_file",
        default_url=TRENCIN_DEFAULT_PDF_URL,
        accept="application/pdf,*/*",
        fn=generate_trencin_mhd_gtfs,
        fn_name="generate_trencin_mhd_gtfs",
        path_kwarg="pdf_path",
        url_kwarg="pdf_url",
        file_ext=".pdf",
        discover_fn=lambda html, base: (
            [u] if (u := discover_trencin_pdf_url(html, base)) else []
        ),
    ),
    "nitra_mhd_pdf_osm": GeneratorSpec(
        kind="single_file",
        default_url=NITRA_DEFAULT_PDF_URL,
        accept="application/pdf,*/*",
        fn=generate_nitra_mhd_gtfs,
        fn_name="generate_nitra_mhd_gtfs",
        path_kwarg="pdf_path",
        url_kwarg="pdf_url",
        file_ext=".pdf",
    ),
    "martin_mhd_json_osm": GeneratorSpec(
        kind="single_file",
        default_url=MARTIN_DEFAULT_SOURCE_URL,
        accept="application/json,*/*",
        fn=generate_martin_mhd_gtfs,
        fn_name="generate_martin_mhd_gtfs",
        path_kwarg="source_path",
        url_kwarg="source_url",
        file_ext=".json",
    ),
    "banska_bystrica_mhd_pdf_osm": GeneratorSpec(
        kind="multi_pdf_index",
        default_url=BB_DEFAULT_INDEX_URL,
        accept="application/pdf,*/*",
        fn=generate_banska_bystrica_mhd_gtfs,
        fn_name="generate_banska_bystrica_mhd_gtfs",
        path_kwarg="source_paths",
        url_kwarg="source_url",
        discover_fn=discover_banska_bystrica_pdf_urls,
        discover_name="discover_banska_bystrica_pdf_urls",
    ),
    "trnava_mhd_pdf_osm": GeneratorSpec(
        kind="multi_pdf_index",
        default_url=TRNAVA_DEFAULT_INDEX_URL,
        accept="application/pdf,*/*",
        fn=generate_trnava_mhd_gtfs,
        fn_name="generate_trnava_mhd_gtfs",
        path_kwarg="source_paths",
        url_kwarg="source_url",
        discover_fn=discover_trnava_pdf_urls,
        discover_name="discover_trnava_pdf_urls",
    ),
    "poprad_mhd_pdf_osm": GeneratorSpec(
        kind="multi_pdf_index",
        default_url=POPRAD_DEFAULT_INDEX_URL,
        accept="application/pdf,*/*",
        fn=generate_poprad_mhd_gtfs,
        fn_name="generate_poprad_mhd_gtfs",
        path_kwarg="source_paths",
        url_kwarg="source_url",
        discover_fn=discover_poprad_pdf_urls,
        discover_name="discover_poprad_pdf_urls",
    ),
}


def utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    extra_headers: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Perform HTTP HEAD to fetch ETag and Last-Modified headers."""
    try:
        resp = session.head(url, headers=extra_headers, allow_redirects=True, timeout=timeout)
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
    extra_headers: dict[str, str] | None = None,
) -> tuple[str, str | None, str | None]:
    """Stream-download file (GTFS ZIP or timetable PDF) to disk while computing SHA-256."""
    hasher = hashlib.sha256()
    with session.get(url, headers=extra_headers, stream=True, allow_redirects=True, timeout=timeout) as resp:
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
    date_part = valid_from or dt.datetime.now(dt.UTC).strftime("%Y%m%d")
    return f"{date_part}-{source_sha256[:8]}"


def _build_db_url(release_base_url: str, db_filename: str) -> str:
    base = release_base_url.rstrip("/")
    return f"{base}/{db_filename}"


def _get_region_gtfs_urls(region_cfg: dict[str, Any]) -> list[str]:
    """Return list of GTFS ZIP URLs for a region (supports gtfs_url, gtfs_urls, or generated_gtfs)."""
    has_generated = bool(region_cfg.get("generated_gtfs"))
    raw_urls = region_cfg.get("gtfs_urls")
    if raw_urls is not None:
        if not isinstance(raw_urls, list) or (not raw_urls and not has_generated):
            raise ValueError(
                f"Region {region_cfg.get('id')!r} has invalid 'gtfs_urls' (must be non-empty list)"
            )
        urls = [str(u).strip() for u in raw_urls if str(u).strip()]
        if not urls and not has_generated:
            raise ValueError(
                f"Region {region_cfg.get('id')!r} has empty 'gtfs_urls'"
            )
        return urls

    single_url = region_cfg.get("gtfs_url")
    if single_url and str(single_url).strip():
        return [str(single_url).strip()]

    if has_generated:
        return []

    raise ValueError(
        f"Region {region_cfg.get('id')!r} must specify 'gtfs_url', 'gtfs_urls', or 'generated_gtfs'"
    )


def _combine_optional_headers(values: list[str | None]) -> str | None:
    """Combine per-feed HTTP header values into a single deterministic key.

    For single-feed regions returns the original header unchanged. For multi-feed
    regions returns a pipe-joined string only when EVERY feed returned a value.
    """
    if len(values) == 1:
        return values[0]
    if all(v is not None for v in values):
        return "|".join(v for v in values if v is not None)
    return None


def _combine_sha256_digests(digests: list[str]) -> str:
    """Return single digest unchanged, or SHA-256 of joined digests for multi-feed."""
    if len(digests) == 1:
        return digests[0]
    return hashlib.sha256(":".join(digests).encode("utf-8")).hexdigest()


def _resolve_spec_callable(
    default_fn: Callable[..., Any], attr_name: str | None
) -> Callable[..., Any]:
    if attr_name:
        current = globals().get(attr_name)
        if current is not None and current is not default_fn:
            return current
    return default_fn


def _read_response_text(resp: Any) -> str:
    text = getattr(resp, "text", None)
    if isinstance(text, str):
        return text
    raw_content = getattr(resp, "content", None)
    if isinstance(raw_content, (bytes, bytearray)):
        return bytes(raw_content).decode("utf-8", errors="replace")
    chunks = b"".join(resp.iter_content(chunk_size=65536))
    return chunks.decode("utf-8", errors="replace")


def _single_file_headers(src_url: str, accept: str) -> dict[str, str]:
    headers = browser_headers(accept)
    if "mhdmt.sk" in src_url.lower():
        headers["Referer"] = "https://www.dpmmartin.sk/"
    return headers


def _copy_fallback_snapshot(fallback_path: Path, dest_path: Path) -> str:
    """Copy (gunzipping if .gz) a committed fallback snapshot into dest_path, returning SHA-256."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    opener = gzip.open if fallback_path.suffix.lower() == ".gz" else open
    with opener(fallback_path, "rb") as src_fh, dest_path.open("wb") as dst_fh:
        while True:
            chunk = src_fh.read(DOWNLOAD_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
            dst_fh.write(chunk)
    return hasher.hexdigest()


def _discover_index_pdf_urls(
    index_url: str,
    discover_fn: Callable[[str, str], list[str]],
    session: requests.Session,
    timeout: int = 30,
) -> list[str]:
    """Fetch HTML index page once with browser headers and return sorted unique PDF URLs."""
    with session.get(
        index_url,
        headers=browser_headers("text/html,*/*"),
        allow_redirects=True,
        timeout=timeout,
    ) as resp:
        resp.raise_for_status()
        html_text = _read_response_text(resp)
        base_url = getattr(resp, "url", None) or index_url
    urls = discover_fn(html_text, base_url)
    if not urls:
        raise RuntimeError(f"No PDF URLs discovered from index {index_url}")
    return sorted(dict.fromkeys(urls))


def resolve_slovensko_sk_gtfs_url(
    dataset_id: str,
    session: requests.Session,
    timeout: int = 30,
) -> str | None:
    """Resolve the latest GTFS downloadUrl for a data.slovensko.sk open-data dataset."""
    try:
        resp = session.post(
            "https://data.slovensko.sk/datasets/search",
            json={
                "language": "sk",
                "page": 1,
                "pageSize": 1,
                "filters": {"id": [dataset_id]},
                "requiredFacets": [],
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        items = payload.get("items") or []
        distributions = (items[0].get("distributions") or []) if items else []
        download_url = str(distributions[0].get("downloadUrl") or "").strip() if distributions else ""
        return download_url or None
    except Exception as exc:
        logger.warning(
            "Failed to resolve data.slovensko.sk dataset %s: %s", dataset_id, exc
        )
        return None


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
    """Process a single region (1 or more GTFS feeds): Smart Skip -> download -> build -> validate -> fallback."""
    region_id = region_cfg["id"]
    gtfs_urls = _get_region_gtfs_urls(region_cfg)
    sk_dataset_id = str(region_cfg.get("slovensko_sk_dataset_id") or "").strip()
    if sk_dataset_id:
        resolved_url = resolve_slovensko_sk_gtfs_url(sk_dataset_id, session)
        if resolved_url:
            logger.info("[%s] Resolved data.slovensko.sk dataset %s -> %s", region_id, sk_dataset_id, resolved_url)
            gtfs_urls = [resolved_url]
    generated_specs: list[dict[str, Any]] = list(region_cfg.get("generated_gtfs") or [])
    db_filename = region_cfg.get("db_filename") or f"region_{region_id}.db.gz"
    smoke_stop = region_cfg.get("smoke_test_stop")
    ref_date = reference_date or dt.datetime.now(dt.UTC).date()
    region_allow_expired = bool(allow_expired or region_cfg.get("allow_expired", False))

    for g_spec in generated_specs:
        gen_type = str(g_spec.get("generator") or "").strip()
        if gen_type not in GENERATOR_REGISTRY:
            raise ValueError(f"[{region_id}] Unknown GTFS generator: {gen_type!r}")

    can_skip = (not force_rebuild) and is_entry_valid_for_skip(
        prev_entry, prev_manifest_schema, region_allow_expired, ref_date
    )

    total_sources = len(generated_specs) + len(gtfs_urls)

    # 1. HTTP HEAD Smart Skip (combined across generated upstream files/PDFs + feed URLs)
    head_etags: list[str | None] = [None] * total_sources
    head_last_mods: list[str | None] = [None] * total_sources
    discovered_urls_by_gen: dict[int, list[str]] = {}
    head_per_pdf_etags: dict[int, list[str | None]] = {}
    head_per_pdf_last_mods: dict[int, list[str | None]] = {}

    if can_skip and prev_entry is not None:
        for g_idx, g_spec in enumerate(generated_specs):
            gen_type = str(g_spec.get("generator") or "").strip()
            spec = GENERATOR_REGISTRY[gen_type]
            src_url = str(
                g_spec.get("source_url") or g_spec.get("pdf_url") or spec.default_url
            ).strip()
            if spec.kind == "single_file":
                disc_index = str(g_spec.get("discovery_index_url") or "").strip()
                if disc_index and spec.discover_fn is not None:
                    try:
                        found = _discover_index_pdf_urls(disc_index, spec.discover_fn, session)
                        if found:
                            src_url = found[0]
                            discovered_urls_by_gen[g_idx] = found
                    except Exception as exc:
                        logger.warning(
                            "[%s] Single-file PDF discovery failed (%s): %s; using %s",
                            region_id,
                            disc_index,
                            exc,
                            src_url,
                        )
                etag, last_mod = head_check(
                    src_url,
                    session,
                    extra_headers=_single_file_headers(src_url, spec.accept),
                )
                head_etags[g_idx] = etag
                head_last_mods[g_idx] = last_mod
            else:
                assert spec.discover_fn is not None
                discover_fn = _resolve_spec_callable(spec.discover_fn, spec.discover_name)
                try:
                    pdf_urls = _discover_index_pdf_urls(src_url, discover_fn, session)
                    discovered_urls_by_gen[g_idx] = pdf_urls
                    p_etags: list[str | None] = []
                    p_last_mods: list[str | None] = []
                    pdf_headers = browser_headers(spec.accept)
                    for pdf_url in pdf_urls:
                        p_etag, p_last_mod = head_check(
                            pdf_url, session, extra_headers=pdf_headers
                        )
                        p_etags.append(p_etag)
                        p_last_mods.append(p_last_mod)
                    head_per_pdf_etags[g_idx] = p_etags
                    head_per_pdf_last_mods[g_idx] = p_last_mods
                    head_etags[g_idx] = _combine_optional_headers(p_etags)
                    head_last_mods[g_idx] = _combine_optional_headers(p_last_mods)
                except Exception as exc:
                    logger.warning(
                        "[%s] Multi-PDF index discovery failed during HEAD check (%s): %s",
                        region_id,
                        src_url,
                        exc,
                    )
                    head_etags[g_idx] = None
                    head_last_mods[g_idx] = None

        for idx, url in enumerate(gtfs_urls):
            slot = len(generated_specs) + idx
            etag, last_mod = head_check(url, session)
            head_etags[slot] = etag
            head_last_mods[slot] = last_mod
        combined_head_etag = _combine_optional_headers(head_etags)
        combined_head_last_mod = _combine_optional_headers(head_last_mods)
        if is_unchanged_by_headers(prev_entry, combined_head_etag, combined_head_last_mod):
            logger.info(
                "[%s] Smart Skip via HTTP HEAD (ETag=%s, Last-Modified=%s).",
                region_id,
                combined_head_etag,
                combined_head_last_mod,
            )
            return dict(prev_entry), "skipped_head"

    # 2. Download upstream files -> SHA-256 Smart Skip -> Generate + Build + Validate
    with tempfile.TemporaryDirectory(prefix=f"gtfs_build_{region_id}_") as tmp_str:
        tmp_dir = Path(tmp_str)
        db_path = tmp_dir / f"region_{region_id}.db"
        gz_path = tmp_dir / db_filename

        feed_sha256s: list[str] = []
        eff_etags: list[str | None] = []
        eff_last_mods: list[str | None] = []
        pending_generators: list[
            tuple[int, dict[str, Any], GeneratorSpec, str, Path | list[Path], Path]
        ] = []
        regional_zip_paths: list[Path] = []

        for g_idx, g_spec in enumerate(generated_specs):
            gen_type = str(g_spec.get("generator") or "").strip()
            spec = GENERATOR_REGISTRY[gen_type]
            src_url = str(
                g_spec.get("source_url") or g_spec.get("pdf_url") or spec.default_url
            ).strip()
            gen_zip = tmp_dir / f"gen_{g_idx}.zip"
            try:
                if spec.kind == "single_file":
                    disc_index = str(g_spec.get("discovery_index_url") or "").strip()
                    if disc_index and spec.discover_fn is not None:
                        cached = discovered_urls_by_gen.get(g_idx)
                        if cached:
                            src_url = cached[0]
                        else:
                            try:
                                found = _discover_index_pdf_urls(
                                    disc_index, spec.discover_fn, session
                                )
                                if found:
                                    src_url = found[0]
                            except Exception as exc:
                                logger.warning(
                                    "[%s] Single-file PDF discovery failed (%s): %s; using %s",
                                    region_id,
                                    disc_index,
                                    exc,
                                    src_url,
                                )
                    src_tmp = tmp_dir / f"gen_{g_idx}_source{spec.file_ext}"
                    try:
                        src_sha256, get_etag, get_last_mod = download_gtfs(
                            src_url,
                            src_tmp,
                            session,
                            extra_headers=_single_file_headers(src_url, spec.accept),
                        )
                    except requests.RequestException as exc:
                        fallback_rel = str(g_spec.get("fallback_source_path") or "").strip()
                        fallback_path = (REPO_ROOT / fallback_rel) if fallback_rel else None
                        if fallback_path is not None and fallback_path.exists():
                            logger.warning(
                                "[%s] Live fetch failed for %s (%s); using committed snapshot %s.",
                                region_id,
                                src_url,
                                exc,
                                fallback_path,
                            )
                            src_sha256 = _copy_fallback_snapshot(fallback_path, src_tmp)
                            get_etag = None
                            get_last_mod = None
                        else:
                            raise
                    feed_sha256s.append(src_sha256)
                    eff_etags.append(get_etag or head_etags[g_idx])
                    eff_last_mods.append(get_last_mod or head_last_mods[g_idx])
                    pending_generators.append(
                        (g_idx, g_spec, spec, src_url, src_tmp, gen_zip)
                    )
                else:
                    assert spec.discover_fn is not None
                    discover_fn = _resolve_spec_callable(spec.discover_fn, spec.discover_name)
                    pdf_urls = discovered_urls_by_gen.get(g_idx)
                    if pdf_urls is None:
                        pdf_urls = _discover_index_pdf_urls(src_url, discover_fn, session)
                    pdf_dir = tmp_dir / f"gen_{g_idx}_pdfs"
                    pdf_dir.mkdir(parents=True, exist_ok=True)
                    local_pdfs: list[Path] = []
                    per_pdf_shas: list[str] = []
                    per_pdf_etags: list[str | None] = []
                    per_pdf_last_mods: list[str | None] = []
                    h_etags = head_per_pdf_etags.get(g_idx)
                    h_lmods = head_per_pdf_last_mods.get(g_idx)
                    pdf_headers = browser_headers(spec.accept)
                    for p_idx, pdf_url in enumerate(pdf_urls):
                        raw_name = (
                            Path(urllib.parse.urlparse(pdf_url).path).name
                            or f"part_{p_idx:03d}.pdf"
                        )
                        pdf_dest = pdf_dir / raw_name
                        if pdf_dest.exists():
                            pdf_dest = pdf_dir / f"{p_idx:03d}_{raw_name}"
                        p_sha, p_get_etag, p_get_last_mod = download_gtfs(
                            pdf_url,
                            pdf_dest,
                            session,
                            extra_headers=pdf_headers,
                        )
                        local_pdfs.append(pdf_dest)
                        per_pdf_shas.append(p_sha)
                        per_pdf_etags.append(
                            p_get_etag
                            or (h_etags[p_idx] if h_etags and p_idx < len(h_etags) else None)
                        )
                        per_pdf_last_mods.append(
                            p_get_last_mod
                            or (h_lmods[p_idx] if h_lmods and p_idx < len(h_lmods) else None)
                        )
                    feed_sha256s.append(_combine_sha256_digests(per_pdf_shas))
                    eff_etags.append(_combine_optional_headers(per_pdf_etags))
                    eff_last_mods.append(_combine_optional_headers(per_pdf_last_mods))
                    pending_generators.append(
                        (g_idx, g_spec, spec, src_url, local_pdfs, gen_zip)
                    )
            except Exception as exc:
                logger.error(
                    "[%s] Generated GTFS upstream fetch failed (%s): %s",
                    region_id,
                    gen_type,
                    exc,
                )
                if prev_entry is not None:
                    logger.warning("[%s] Falling back to previous manifest entry.", region_id)
                    return dict(prev_entry), "fallback_previous"
                return None, "failed_no_previous"

        for idx, url in enumerate(gtfs_urls):
            slot = len(generated_specs) + idx
            zname = f"{region_id}.zip" if total_sources == 1 else f"{region_id}_{slot}.zip"
            zip_path = tmp_dir / zname
            try:
                sha256, get_etag, get_last_mod = download_gtfs(url, zip_path, session)
            except Exception as exc:
                logger.error("[%s] Upstream download failed (%s): %s", region_id, url, exc)
                if prev_entry is not None:
                    logger.warning("[%s] Falling back to previous manifest entry.", region_id)
                    return dict(prev_entry), "fallback_previous"
                return None, "failed_no_previous"

            regional_zip_paths.append(zip_path)
            feed_sha256s.append(sha256)
            eff_etags.append(get_etag or head_etags[slot])
            eff_last_mods.append(get_last_mod or head_last_mods[slot])

        source_sha256 = _combine_sha256_digests(feed_sha256s)
        effective_etag = _combine_optional_headers(eff_etags)
        effective_last_mod = _combine_optional_headers(eff_last_mods)

        # 3. Source SHA-256 Smart Skip (combined across all feeds)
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

        # 3b. Run local GTFS generators from downloaded inputs (zero double-downloads)
        zip_paths: list[Path] = []
        generated_artifacts: list[tuple[Path, str]] = []
        for g_idx, g_spec, spec, src_url, local_input, gen_zip in pending_generators:
            gen_type = str(g_spec.get("generator") or "").strip()
            gen_fn = _resolve_spec_callable(spec.fn, spec.fn_name)
            raw_cache = g_spec.get("osm_cache")
            osm_cache = (REPO_ROOT / str(raw_cache)) if raw_cache else None
            gen_kwargs: dict[str, Any] = {
                "output_zip_path": gen_zip,
                spec.path_kwarg: local_input,
                spec.url_kwarg: src_url,
            }
            if osm_cache is not None:
                gen_kwargs["osm_cache_path"] = osm_cache
            try:
                gen_fn(**gen_kwargs)
            except Exception as exc:
                logger.error(
                    "[%s] Generated GTFS build failed (%s): %s", region_id, gen_type, exc
                )
                if prev_entry is not None:
                    logger.warning("[%s] Falling back to previous manifest entry.", region_id)
                    return dict(prev_entry), "fallback_previous"
                return None, "failed_no_previous"

            zip_paths.append(gen_zip)
            artifact_name = str(g_spec.get("artifact_filename") or "").strip()
            if artifact_name:
                generated_artifacts.append((gen_zip, artifact_name))

        zip_paths.extend(regional_zip_paths)

        # 4. Build SQLite + gzip (single ZIP or multi-ZIP merge)
        try:
            build_result = build_gtfs_sqlite(
                gtfs_zip_path=zip_paths[0] if len(zip_paths) == 1 else zip_paths,
                output_db_path=db_path,
                region_id=region_id,
                timezone=region_cfg.get("timezone", ""),
                output_gz_path=gz_path,
                enrich_osm_shapes=bool(region_cfg.get("enrich_osm_shapes", False)),
                bbox=region_cfg.get("bbox"),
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
            allow_expired=region_allow_expired,
            reference_date=ref_date,
            min_valid_coords_pct=float(region_cfg.get("min_valid_coords_pct", 90.0)),
        )
        if not validation.ok:
            logger.error(
                "[%s] Validation failed: %s", region_id, "; ".join(validation.errors)
            )
            if prev_entry is not None:
                logger.warning("[%s] Falling back to previous manifest entry.", region_id)
                return dict(prev_entry), "fallback_previous"
            return None, "failed_no_previous"

        # 6. Atomically promote .db.gz and generated standalone GTFS ZIPs after validation passes
        out_dir.mkdir(parents=True, exist_ok=True)
        final_gz_path = out_dir / db_filename
        staging_gz_path = out_dir / f".{db_filename}.tmp"
        shutil.copy2(gz_path, staging_gz_path)
        os.replace(staging_gz_path, final_gz_path)

        for src_gen_zip, artifact_name in generated_artifacts:
            final_art = out_dir / artifact_name
            staging_art = out_dir / f".{artifact_name}.tmp"
            shutil.copy2(src_gen_zip, staging_art)
            os.replace(staging_art, final_art)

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
            "[%s] Built & validated successfully: stops=%d trips=%d stop_times=%d shapes=%d "
            "size=%dB -> %dB gz (%.2fs)",
            region_id,
            build_result.counts.get("stops", 0),
            build_result.counts.get("trips", 0),
            build_result.counts.get("stop_times", 0),
            build_result.counts.get("shapes", 0),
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
