#!/usr/bin/env python3
"""Deterministic PDF + OpenStreetMap -> GTFS generator for MHD Poprad.

Fetches the official SAD Poprad MHD timetable index (`https://sadpp.sk/doprava/mhd/mhdpoprad/`),
discovers and parses the 10 active TransData line PDFs (`/wp-content/uploads/2026/12/1.pdf` ..
`10.pdf`), resolves all stop coordinates and street-accurate shapes from OpenStreetMap via
Overpass API (or committed `config/poprad_mhd_osm_cache.json.gz`), and emits a deterministic
GTFS ZIP package verifiable with MobilityData `gtfs-validator`.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import html as html_lib
import json
import logging
import re
import sys
import tempfile
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pymupdf
import requests

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mhd_gtfs_common import (
    AGENCY_LANG,
    AGENCY_TIMEZONE,
    BASE_DOW_SYMBOLS,
    DEFAULT_OVERPASS_URLS,
    FEED_LANG,
    ParsedStopTime,
    ParsedTimetableBook,
    ParsedTrip,
    PdfSpan,
    ResolvedStop,
    _read_osm_cache,
    _write_osm_cache,
    browser_headers,
    build_gtfs_calendars,
    download_pdf,
    extract_page_spans,
    format_gtfs_time,
    format_slovak_route_title,
    route_visual_style,
    run_gtfs_validator,
    write_gtfs_zip,
)
from mhd_gtfs_common import (
    build_osm_shapes_for_trips as _common_build_osm_shapes_for_trips,
)
from mhd_gtfs_common import fetch_osm_bundle as _common_fetch_osm_bundle
from mhd_gtfs_common import resolve_stops_from_osm as _common_resolve_stops_from_osm

DEFAULT_INDEX_URL = "https://sadpp.sk/doprava/mhd/mhdpoprad/"
DEFAULT_OSM_CACHE_PATH = SCRIPT_DIR.parent / "config" / "poprad_mhd_osm_cache.json.gz"

# Tight bounding box covering Poprad municipality and all MHD endpoints
# (Veľká, Spišská Sobota, Matejovce, Stráže, Kvetnica/Juh, Letisko Poprad-Tatry).
POPRAD_MHD_BBOX: dict[str, float] = {
    "min_lat": 49.010,
    "min_lon": 20.220,
    "max_lat": 49.100,
    "max_lon": 20.380,
}

AGENCY_ID = "SAD_POPRAD_MHD"
AGENCY_NAME = "MHD Poprad (SAD Poprad, a.s.)"
AGENCY_URL = "https://sadpp.sk/doprava/mhd/mhdpoprad/"
AGENCY_PHONE = "+421 52 776 2555"

FEED_PUBLISHER_NAME = "Spojka Transit Data Pipeline (SAD Poprad CP + OpenStreetMap)"
FEED_PUBLISHER_URL = "https://sadpp.sk/doprava/mhd/mhdpoprad/"
FEED_CONTACT_URL = "https://sadpp.sk/kontakt/"

ACTIVE_PDF_URL_RE = re.compile(r"/wp-content/uploads/2026/12/\d+\.pdf(?:\?|$)")
DEFAULT_VALID_TO = dt.date(2027, 12, 11)

# Known OSM naming aliases where the MHD timetable name differs from the OSM stop/feature name.
OSM_STOP_ALIASES: dict[str, str] = {
    "juh nemocnica": "nemocnica krizovatka",
    "sos remesiel": "__feature_sos_remesiel__",
    "letisko poprad tatry": "__feature_letisko_poprad_tatry__",
}

POPRAD_EXTRA_FEATURE_KEYS: dict[str, str] = {
    "Stredná odborná škola remesiel a služieb": "__feature_sos_remesiel__",
    "Terminál": "__feature_letisko_poprad_tatry__",
}

# Canonical TransData PUA/symbol -> mhd_gtfs_common calendar symbol mapping.
_TRANSDATA_SYMBOL_TO_CANONICAL: dict[str, str] = {
    "…": "X",   # Workdays (Mon-Fri excluding public holidays)
    "±": "6",   # Saturday
    "»": "+",   # Sunday and public holidays
    "®": "4",   # Thursday
    "µ": "7",   # Sunday only
}

logger = logging.getLogger(__name__)


def discover_poprad_pdf_urls(
    html_text: str,
    base_url: str = DEFAULT_INDEX_URL,
) -> list[str]:
    """Discover the 10 active MHD Poprad line PDF URLs from the SAD Poprad index page.

    Strictly keeps ONLY URLs matching `/wp-content/uploads/2026/12/<line>.pdf` and
    rejects older timetables (`2026/06/074006.pdf`, `2026/10/074010.pdf`), schemas
    (`Orientacna_schema*`), tariffs (`Tarifa*`), and procurement PDFs (`Nakup_*`).
    """
    unescaped = html_lib.unescape(html_text).replace(r"\/", "/")
    hrefs = re.findall(r"""href\s*=\s*["']([^"']+)["']""", unescaped, flags=re.IGNORECASE)

    matched: dict[str, int] = {}
    for raw_href in hrefs:
        abs_url = urllib.parse.urljoin(base_url, raw_href.strip())
        parsed = urllib.parse.urlparse(abs_url)
        if not ACTIVE_PDF_URL_RE.search(parsed.path + (f"?{parsed.query}" if parsed.query else "")):
            continue
        stem = Path(parsed.path).stem
        if not stem.isdigit():
            continue
        matched[abs_url] = int(stem)

    return [url for url, _ in sorted(matched.items(), key=lambda kv: (kv[1], kv[0]))]


def _extract_poprad_legends(
    all_pages_spans: Sequence[Sequence[PdfSpan]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Extract raw TransData legend definitions (including wrapped multi-line entries).

    Returns `(raw_legend_defs, canonical_calendar_legends)`.
    """
    raw_defs: dict[str, str] = {}

    for spans in all_pages_spans:
        td_spans = [s for s in spans if "TransData" in s.text]
        if not td_spans:
            continue
        bottom_td_y = max(s.y1 for s in td_spans)
        leg_spans = [s for s in spans if s.y0 > bottom_td_y]
        if not leg_spans:
            continue

        left_col = sorted([s for s in leg_spans if s.x0 < 300.0], key=lambda s: s.y0)
        right_col = sorted([s for s in leg_spans if s.x0 >= 300.0], key=lambda s: s.y0)

        for col in (left_col, right_col):
            joined_entries: list[str] = []
            for sp in col:
                if re.match(r"^[^-\s]{1,4}-", sp.text):
                    joined_entries.append(sp.text)
                elif joined_entries:
                    joined_entries[-1] = f"{joined_entries[-1]} {sp.text}"
                else:
                    joined_entries.append(sp.text)

            for entry in joined_entries:
                if "-" not in entry:
                    continue
                sym, desc = entry.split("-", 1)
                sym = sym.strip()
                desc_clean = " ".join(desc.split())
                if sym and len(desc_clean) >= len(raw_defs.get(sym, "")):
                    raw_defs[sym] = desc_clean

    canonical_cal_defs: dict[str, str] = {}
    for sym, desc in raw_defs.items():
        if sym == "ş" or re.fullmatch(r"p\d+", sym):
            continue
        if sym in _TRANSDATA_SYMBOL_TO_CANONICAL:
            continue
        canonical_cal_defs[sym] = desc

    return raw_defs, canonical_cal_defs


def _tokenize_f3_cell(text: str, known_symbols: Sequence[str], pdf_name: str) -> list[str]:
    """Tokenize concatenated TransData `F3` symbols (e.g. `±»`, `®µ`, `ÇÂ`) longest-first."""
    tokens: list[str] = []
    idx = 0
    while idx < len(text):
        matched: str | None = None
        for cand in known_symbols:
            if text.startswith(cand, idx):
                matched = cand
                break
        if matched is None:
            raise ValueError(
                f"{pdf_name}: unrecognized F3 symbol in {text!r} at offset {idx} "
                f"(known={list(known_symbols)})"
            )
        tokens.append(matched)
        idx += len(matched)
    return tokens


def _infer_valid_to(valid_from: dt.date, raw_legends: dict[str, str]) -> dt.date:
    """Infer feed validity end date from school-calendar legends, defaulting to 2027-12-11."""
    max_explicit: dt.date | None = None
    for sym, desc in raw_legends.items():
        if re.fullmatch(r"p\d+", sym) or sym == "ş":
            continue
        for m in re.finditer(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", desc):
            d, mo, y = (int(g) for g in m.groups())
            try:
                cand = dt.date(y, mo, d)
            except ValueError:
                continue
            if cand > valid_from and (max_explicit is None or cand > max_explicit):
                max_explicit = cand

    if max_explicit is not None and (max_explicit - valid_from).days >= 180:
        return max_explicit
    if valid_from == dt.date(2026, 12, 13):
        return DEFAULT_VALID_TO
    return dt.date(valid_from.year + 1, valid_from.month, valid_from.day) - dt.timedelta(days=2)


def parse_poprad_line_pdf(
    pdf_path: Path,
) -> tuple[dt.date, dt.date, str, str, dict[str, str], list[ParsedTrip], set[str], str]:
    """Parse one SAD Poprad TransData line PDF (`1.pdf..10.pdf`)."""
    pdf_bytes = pdf_path.read_bytes()
    pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    all_pages_spans: list[list[PdfSpan]] = [extract_page_spans(page) for page in doc]
    if not all_pages_spans:
        raise ValueError(f"{pdf_path.name}: PDF has 0 pages")

    p1_header = " ".join(s.text for s in all_pages_spans[0] if s.y0 < 40.0)
    m_title = re.search(
        r"074(\d{3})\s+(.+?)\s+Plat[íi]\s+od:\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})",
        p1_header,
        flags=re.IGNORECASE,
    )
    if not m_title:
        raise ValueError(f"{pdf_path.name}: could not parse line header/validity: {p1_header!r}")

    route_short = str(int(m_title.group(1)))
    route_long = format_slovak_route_title(
        m_title.group(2),
        extra_preserved_tokens=("NC",),
    )
    valid_from = dt.date(int(m_title.group(5)), int(m_title.group(4)), int(m_title.group(3)))

    raw_legends, canonical_cal_legends = _extract_poprad_legends(all_pages_spans)
    valid_to = _infer_valid_to(valid_from, raw_legends)
    known_f3_symbols = tuple(sorted(raw_legends.keys(), key=len, reverse=True))

    trips: list[ParsedTrip] = []
    seen_dedup_keys: set[tuple[Any, ...]] = set()
    stop_names: set[str] = set()

    for pno, spans in enumerate(all_pages_spans, 1):
        zonas = sorted([s for s in spans if s.text == "zóna"], key=lambda s: s.y0)
        if not zonas:
            continue

        for zi, z_span in enumerate(zonas):
            y_top = z_span.y0 - 2.0
            y_bot = zonas[zi + 1].y0 - 10.0 if zi + 1 < len(zonas) else 595.0
            table_tds = [s for s in spans if "TransData" in s.text and z_span.y0 < s.y0 < y_bot]
            if table_tds:
                y_bot = min(y_bot, table_tds[0].y0)

            tspans = [s for s in spans if y_top <= s.y0 < y_bot]
            tc_spans = [s for s in tspans if s.text == "Tč" and abs(s.y0 - z_span.y0) <= 3.0]
            if not tc_spans:
                raise ValueError(f"{pdf_path.name} P{pno} T{zi + 1}: missing 'Tč' header")
            tc_x0 = tc_spans[0].x0

            trip_cols = sorted(
                [
                    s
                    for s in tspans
                    if abs(s.y0 - z_span.y0) <= 3.0
                    and s.x0 > 220.0
                    and s.font == "F1"
                    and s.text.isdigit()
                ],
                key=lambda s: s.xc,
            )
            if not trip_cols:
                raise ValueError(f"{pdf_path.name} P{pno} T{zi + 1}: no trip columns found")

            stop_spans = sorted(
                [
                    s
                    for s in tspans
                    if s.y0 > z_span.y1
                    and (tc_x0 + 20.0) <= s.x0 < 220.0
                    and s.font in ("F1", "F2")
                    and not (set(s.text) <= {"."})
                ],
                key=lambda s: s.y0,
            )
            if not stop_spans:
                raise ValueError(f"{pdf_path.name} P{pno} T{zi + 1}: no stop rows found")

            stop_rows: list[dict[str, Any]] = []
            for st_sp in stop_spans:
                clean_name = st_sp.text.rstrip(". ").strip()
                if not clean_name:
                    continue
                ry = st_sp.yc
                is_req = any(
                    s.font == "F3"
                    and s.text == "ş"
                    and abs(s.yc - ry) <= 3.8
                    and s.x0 < st_sp.x0
                    for s in tspans
                )
                stop_rows.append({"name": clean_name, "yc": ry, "req": is_req})
                stop_names.add(clean_name)

            for ci, col in enumerate(trip_cols):
                t_no = col.text
                direction_id = 0 if (int(t_no) % 2 == 1) else 1

                x_lo = (
                    max(col.xc - 11.0, 0.5 * (trip_cols[ci - 1].xc + col.xc))
                    if ci > 0
                    else (col.xc - 11.0)
                )
                x_hi = (
                    min(col.xc + 11.0, 0.5 * (col.xc + trip_cols[ci + 1].xc))
                    if ci + 1 < len(trip_cols)
                    else (col.xc + 11.0)
                )

                f3_spans = [
                    s
                    for s in tspans
                    if s.font == "F3" and s.y0 > z_span.y0 and x_lo <= s.xc <= x_hi
                ]
                raw_tokens: list[str] = []
                for f3_sp in f3_spans:
                    raw_tokens.extend(_tokenize_f3_cell(f3_sp.text, known_f3_symbols, pdf_path.name))

                cal_symbols_set: set[str] = set()
                for tok in raw_tokens:
                    if tok == "ş" or re.fullmatch(r"p\d+", tok):
                        continue
                    cal_symbols_set.add(_TRANSDATA_SYMBOL_TO_CANONICAL.get(tok, tok))

                # Empty calendar header in TransData Poprad timetables means runs daily (every day).
                if not cal_symbols_set:
                    cal_symbols: tuple[str, ...] = ("+", "6", "X")
                elif not any(s in BASE_DOW_SYMBOLS for s in cal_symbols_set):
                    cal_symbols = tuple(sorted(cal_symbols_set | {"+", "6", "X"}))
                else:
                    cal_symbols = tuple(sorted(cal_symbols_set))

                merged_stops: list[ParsedStopTime] = []
                for sr in stop_rows:
                    cell_digits = sorted(
                        [
                            s
                            for s in tspans
                            if s.font != "F3"
                            and s.text.isdigit()
                            and abs(s.yc - sr["yc"]) <= 3.8
                            and x_lo <= s.xc <= x_hi
                        ],
                        key=lambda s: s.x0,
                    )
                    if not cell_digits:
                        continue
                    if len(cell_digits) != 2:
                        raise ValueError(
                            f"{pdf_path.name} P{pno} T{zi + 1} trip {t_no} stop {sr['name']!r}: "
                            f"expected HH+MM spans, got {[(s.x0, s.text) for s in cell_digits]}"
                        )
                    hh_s, mm_s = cell_digits[0].text, cell_digits[1].text
                    if len(mm_s) != 2:
                        raise ValueError(
                            f"{pdf_path.name} P{pno} T{zi + 1} trip {t_no} stop {sr['name']!r}: "
                            f"invalid minute span {mm_s!r}"
                        )
                    hh, mm = int(hh_s), int(mm_s)
                    if not (0 <= hh < 24 and 0 <= mm < 60):
                        raise ValueError(
                            f"{pdf_path.name} P{pno} T{zi + 1} trip {t_no}: invalid clock {hh}:{mm}"
                        )
                    total_min = hh * 60 + mm

                    if merged_stops and merged_stops[-1].stop_name == sr["name"]:
                        merged_stops[-1].departure_min = total_min
                    else:
                        merged_stops.append(
                            ParsedStopTime(
                                stop_name=sr["name"],
                                arrival_min=total_min,
                                departure_min=total_min,
                                is_request_stop=bool(sr["req"]),
                            )
                        )

                if len(merged_stops) < 2:
                    raise ValueError(
                        f"{pdf_path.name} P{pno} T{zi + 1} trip {t_no}: fewer than 2 stops"
                    )

                day_offset = 0
                prev_t: int | None = None
                for pst in merged_stops:
                    arr = pst.arrival_min + day_offset
                    if prev_t is not None and arr < prev_t:
                        if (prev_t - arr) >= 12 * 60:
                            day_offset += 1440
                            arr += 1440
                        else:
                            raise ValueError(
                                f"{pdf_path.name} P{pno} trip {t_no}: non-monotonic time at "
                                f"{pst.stop_name!r} ({prev_t} -> {arr})"
                            )
                    pst.arrival_min = arr
                    prev_t = arr

                    dep = pst.departure_min + day_offset
                    if dep < prev_t:
                        if (prev_t - dep) >= 12 * 60:
                            day_offset += 1440
                            dep += 1440
                        else:
                            raise ValueError(
                                f"{pdf_path.name} P{pno} trip {t_no}: departure < arrival at "
                                f"{pst.stop_name!r} ({prev_t} -> {dep})"
                            )
                    pst.departure_min = dep
                    prev_t = dep

                dedup_key = (
                    route_short,
                    t_no,
                    cal_symbols,
                    tuple((s.stop_name, s.arrival_min, s.departure_min) for s in merged_stops),
                )
                if dedup_key in seen_dedup_keys:
                    continue
                seen_dedup_keys.add(dedup_key)

                trips.append(
                    ParsedTrip(
                        route_short_name=route_short,
                        trip_number=t_no,
                        direction_id=direction_id,
                        calendar_symbols=cal_symbols,
                        wheelchair_accessible=0,
                        stop_times=tuple(merged_stops),
                        headsign=merged_stops[-1].stop_name,
                        route_type=3,
                        agency_id=AGENCY_ID,
                    )
                )

    return (
        valid_from,
        valid_to,
        route_short,
        route_long,
        canonical_cal_legends,
        trips,
        stop_names,
        pdf_sha256,
    )


def parse_timetable_pdfs(pdf_paths: Sequence[Path]) -> ParsedTimetableBook:
    """Parse all active SAD Poprad line PDFs into a unified `ParsedTimetableBook`."""
    if not pdf_paths:
        raise ValueError("No Poprad PDF paths supplied")

    ordered_paths = sorted(
        (Path(p) for p in pdf_paths),
        key=lambda p: (int(p.stem) if p.stem.isdigit() else 9999, p.name),
    )

    valid_froms: list[dt.date] = []
    valid_tos: list[dt.date] = []
    routes: dict[str, str] = {}
    legend_defs: dict[str, str] = {}
    all_trips: list[ParsedTrip] = []
    all_stop_names: set[str] = set()
    sha_parts: list[str] = []

    for pdf_path in ordered_paths:
        vf, vt, r_short, r_long, cal_legs, trips, s_names, sha = parse_poprad_line_pdf(pdf_path)
        valid_froms.append(vf)
        valid_tos.append(vt)
        routes[r_short] = r_long
        for sym, desc in cal_legs.items():
            if len(desc) >= len(legend_defs.get(sym, "")):
                legend_defs[sym] = desc
        all_trips.extend(trips)
        all_stop_names.update(s_names)
        sha_parts.append(f"{pdf_path.name}:{sha}")

    valid_from = min(valid_froms)
    valid_to = max(valid_tos)
    combined_sha = hashlib.sha256("|".join(sorted(sha_parts)).encode("utf-8")).hexdigest()

    sorted_routes = dict(
        sorted(routes.items(), key=lambda kv: (int(kv[0]) if kv[0].isdigit() else 9999, kv[0]))
    )

    return ParsedTimetableBook(
        valid_from=valid_from,
        valid_to=valid_to,
        pdf_sha256=combined_sha,
        routes=sorted_routes,
        legend_definitions=legend_defs,
        route_wheelchair_all={},
        route_wheelchair_trips={},
        trips=all_trips,
        stop_names=tuple(sorted(all_stop_names)),
    )


def fetch_osm_bundle(
    bbox: dict[str, float] = POPRAD_MHD_BBOX,
    *,
    extra_feature_names: Sequence[str] = (
        "Stredná odborná škola remesiel a služieb",
        "Terminál",
    ),
    route_modes: Sequence[str] = ("bus",),
    overpass_urls: Sequence[str] = DEFAULT_OVERPASS_URLS,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """Fetch Poprad stops, auxiliary landmarks, bus route relations, and streets from Overpass."""
    return _common_fetch_osm_bundle(
        bbox,
        extra_feature_names=extra_feature_names,
        route_modes=route_modes,
        overpass_urls=overpass_urls,
        timeout_sec=timeout_sec,
    )


def resolve_stops_from_osm(
    stop_names: Sequence[str],
    osm_payload: dict[str, Any],
    *,
    stop_id_prefix: str = "pp_",
    city_prefixes: Sequence[str] = ("poprad",),
    stop_aliases: dict[str, str] | None = None,
    extra_feature_keys: dict[str, str] | None = None,
) -> dict[str, ResolvedStop]:
    """Deterministically resolve every Poprad PDF stop name to OSM coordinates."""
    return _common_resolve_stops_from_osm(
        stop_names,
        osm_payload,
        stop_id_prefix=stop_id_prefix,
        city_prefixes=city_prefixes,
        stop_aliases=OSM_STOP_ALIASES if stop_aliases is None else stop_aliases,
        extra_feature_keys=(
            POPRAD_EXTRA_FEATURE_KEYS if extra_feature_keys is None else extra_feature_keys
        ),
    )


def build_osm_shapes_for_trips(
    trips: Sequence[ParsedTrip],
    stops_by_name: dict[str, ResolvedStop],
    osm_payload: dict[str, Any],
    max_validator_stop_dist_m: float = 98.0,
    *,
    shape_prefix: str = "shp_pp_",
    route_types: dict[str, int] | None = None,
) -> tuple[dict[int, str], list[dict[str, Any]]]:
    """Build street-accurate `shapes.txt` from OSM route relations + OSM highway router."""
    return _common_build_osm_shapes_for_trips(
        trips,
        stops_by_name,
        osm_payload,
        shape_prefix=shape_prefix,
        route_types=route_types,
        max_validator_stop_dist_m=max_validator_stop_dist_m,
    )


def _load_local_pdfs_from_dir(source_dir: Path) -> list[Path]:
    pdfs = [p for p in Path(source_dir).glob("*.pdf") if p.stem.isdigit()]
    pdfs.sort(key=lambda p: (int(p.stem), p.name))
    if not pdfs:
        raise FileNotFoundError(f"No numbered line PDFs found in {source_dir}")
    return pdfs


def generate_poprad_mhd_gtfs(
    output_zip_path: Path,
    *,
    source_paths: Sequence[Path] | None = None,
    source_dir: Path | None = None,
    source_url: str = DEFAULT_INDEX_URL,
    osm_cache_path: Path | None = DEFAULT_OSM_CACHE_PATH,
    refresh_osm_cache: bool = False,
) -> dict[str, Any]:
    """End-to-end deterministic build of `mhd_poprad_gtfs.zip`."""
    with tempfile.TemporaryDirectory(prefix="poprad_mhd_pdf_") as tmp_str:
        if source_paths is not None:
            local_pdfs = [Path(p) for p in source_paths]
        elif source_dir is not None:
            local_pdfs = _load_local_pdfs_from_dir(Path(source_dir))
        else:
            logger.info("Fetching official MHD Poprad index page from %s", source_url)
            resp = requests.get(
                source_url,
                headers=browser_headers("text/html,*/*"),
                timeout=30,
            )
            resp.raise_for_status()
            pdf_urls = discover_poprad_pdf_urls(resp.text, source_url)
            if not pdf_urls:
                raise RuntimeError(f"No active line PDFs discovered at {source_url}")
            local_pdfs = []
            tmp_dir = Path(tmp_str)
            for url in pdf_urls:
                fname = Path(urllib.parse.urlparse(url).path).name
                dest = tmp_dir / fname
                logger.info("Downloading %s", url)
                download_pdf(url, dest)
                local_pdfs.append(dest)

        book = parse_timetable_pdfs(local_pdfs)

    if osm_cache_path is not None and osm_cache_path.exists() and not refresh_osm_cache:
        logger.info("Loading cached OSM Overpass snapshot from %s", osm_cache_path)
        osm_payload = _read_osm_cache(osm_cache_path)
    else:
        try:
            osm_payload = fetch_osm_bundle(POPRAD_MHD_BBOX)
            if osm_cache_path is not None:
                _write_osm_cache(osm_cache_path, osm_payload)
        except Exception as exc:
            if osm_cache_path is not None and osm_cache_path.exists():
                logger.warning(
                    "Live Overpass query failed (%s); falling back to cached snapshot %s",
                    exc,
                    osm_cache_path,
                )
                osm_payload = _read_osm_cache(osm_cache_path)
            else:
                raise

    stops_by_name = resolve_stops_from_osm(book.stop_names, osm_payload)
    combo_to_service_id, calendar_rows, calendar_date_rows = build_gtfs_calendars(book)
    trip_shapes, shape_rows = build_osm_shapes_for_trips(book.trips, stops_by_name, osm_payload)

    agency_rows = [
        {
            "agency_id": AGENCY_ID,
            "agency_name": AGENCY_NAME,
            "agency_url": AGENCY_URL,
            "agency_timezone": AGENCY_TIMEZONE,
            "agency_lang": AGENCY_LANG,
            "agency_phone": AGENCY_PHONE,
        }
    ]

    feed_version = f"{book.valid_from.strftime('%Y%m%d')}-{book.pdf_sha256[:8]}"
    feed_info_rows = [
        {
            "feed_publisher_name": FEED_PUBLISHER_NAME,
            "feed_publisher_url": FEED_PUBLISHER_URL,
            "feed_lang": FEED_LANG,
            "default_lang": FEED_LANG,
            "feed_start_date": book.valid_from.strftime("%Y%m%d"),
            "feed_end_date": book.valid_to.strftime("%Y%m%d"),
            "feed_version": feed_version,
            "feed_contact_url": FEED_CONTACT_URL,
        }
    ]

    route_rows: list[dict[str, Any]] = []
    for idx, (r_short, r_long) in enumerate(book.routes.items(), 1):
        r_color, r_text_color = route_visual_style(r_short, route_type=3)
        route_rows.append(
            {
                "route_id": f"MHD_PP_{r_short}",
                "agency_id": AGENCY_ID,
                "route_short_name": r_short,
                "route_long_name": r_long,
                "route_type": 3,
                "route_color": r_color,
                "route_text_color": r_text_color,
                "route_sort_order": idx,
            }
        )

    trip_rows: list[dict[str, Any]] = []
    stop_time_rows: list[dict[str, Any]] = []
    used_trip_ids: dict[str, int] = collections.Counter()
    referenced_stop_ids: set[str] = set()

    for t_idx, trip in enumerate(book.trips):
        base_tid = f"MHD_PP_{trip.route_short_name}_{trip.trip_number}"
        used_trip_ids[base_tid] += 1
        trip_id = (
            base_tid
            if used_trip_ids[base_tid] == 1
            else f"{base_tid}_v{used_trip_ids[base_tid]}"
        )
        service_id = combo_to_service_id[trip.calendar_symbols]
        shape_id = trip_shapes.get(t_idx, "")

        trip_rows.append(
            {
                "route_id": f"MHD_PP_{trip.route_short_name}",
                "service_id": service_id,
                "trip_id": trip_id,
                "trip_headsign": trip.headsign,
                "trip_short_name": trip.trip_number,
                "direction_id": trip.direction_id,
                "shape_id": shape_id,
                "wheelchair_accessible": trip.wheelchair_accessible,
            }
        )

        last_seq = len(trip.stop_times)
        for seq, pst in enumerate(trip.stop_times, 1):
            st_obj = stops_by_name[pst.stop_name]
            referenced_stop_ids.add(st_obj.stop_id)
            pickup = 1 if seq == last_seq else (3 if pst.is_request_stop else 0)
            dropoff = 1 if seq == 1 else (3 if pst.is_request_stop else 0)
            stop_time_rows.append(
                {
                    "trip_id": trip_id,
                    "arrival_time": format_gtfs_time(pst.arrival_min),
                    "departure_time": format_gtfs_time(pst.departure_min),
                    "stop_id": st_obj.stop_id,
                    "stop_sequence": seq,
                    "pickup_type": pickup,
                    "drop_off_type": dropoff,
                }
            )

    stop_rows: list[dict[str, Any]] = []
    for sname in sorted(stops_by_name, key=lambda n: stops_by_name[n].stop_id):
        st = stops_by_name[sname]
        if st.stop_id not in referenced_stop_ids:
            continue
        stop_rows.append(
            {
                "stop_id": st.stop_id,
                "stop_name": st.stop_name,
                "stop_lat": f"{st.stop_lat:.6f}",
                "stop_lon": f"{st.stop_lon:.6f}",
                "location_type": 0,
                "wheelchair_boarding": st.wheelchair_boarding,
            }
        )

    tables: list[tuple[str, Sequence[str], Sequence[dict[str, Any]]]] = [
        (
            "agency.txt",
            ["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang", "agency_phone"],
            agency_rows,
        ),
        (
            "feed_info.txt",
            [
                "feed_publisher_name",
                "feed_publisher_url",
                "feed_lang",
                "default_lang",
                "feed_start_date",
                "feed_end_date",
                "feed_version",
                "feed_contact_url",
            ],
            feed_info_rows,
        ),
        (
            "stops.txt",
            ["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "wheelchair_boarding"],
            stop_rows,
        ),
        (
            "routes.txt",
            [
                "route_id",
                "agency_id",
                "route_short_name",
                "route_long_name",
                "route_type",
                "route_color",
                "route_text_color",
                "route_sort_order",
            ],
            route_rows,
        ),
        (
            "calendar.txt",
            [
                "service_id",
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
                "sunday",
                "start_date",
                "end_date",
            ],
            calendar_rows,
        ),
        (
            "calendar_dates.txt",
            ["service_id", "date", "exception_type"],
            calendar_date_rows,
        ),
        (
            "trips.txt",
            [
                "route_id",
                "service_id",
                "trip_id",
                "trip_headsign",
                "trip_short_name",
                "direction_id",
                "shape_id",
                "wheelchair_accessible",
            ],
            trip_rows,
        ),
        (
            "stop_times.txt",
            [
                "trip_id",
                "arrival_time",
                "departure_time",
                "stop_id",
                "stop_sequence",
                "pickup_type",
                "drop_off_type",
            ],
            stop_time_rows,
        ),
    ]
    if shape_rows:
        tables.append(
            (
                "shapes.txt",
                ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
                shape_rows,
            )
        )

    output_zip_path = Path(output_zip_path)
    zip_sha256 = write_gtfs_zip(output_zip_path, tables)

    summary = {
        "output_zip": str(output_zip_path),
        "zip_size_bytes": output_zip_path.stat().st_size,
        "zip_sha256": zip_sha256,
        "feed_version": feed_version,
        "valid_from": book.valid_from.isoformat(),
        "valid_to": book.valid_to.isoformat(),
        "routes": len(route_rows),
        "stops": len(stop_rows),
        "services": len(combo_to_service_id),
        "calendar_rows": len(calendar_rows),
        "calendar_exceptions": len(calendar_date_rows),
        "trips": len(trip_rows),
        "stop_times": len(stop_time_rows),
        "trips_with_osm_shapes": len(trip_shapes),
        "shape_points": len(shape_rows),
    }
    logger.info("Generated MHD Poprad GTFS: %s", json.dumps(summary))
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate deterministic GTFS ZIP for MHD Poprad from official PDFs + OSM."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("out/mhd_poprad_gtfs.zip"),
        help="Destination GTFS ZIP path",
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=None,
        help="Optional local directory containing 1.pdf..10.pdf (downloads from official index if omitted)",
    )
    parser.add_argument(
        "--source-url",
        default=DEFAULT_INDEX_URL,
        help="Official SAD Poprad MHD timetable index URL",
    )
    parser.add_argument(
        "--osm-cache",
        type=Path,
        default=DEFAULT_OSM_CACHE_PATH,
        help="Gzipped JSON cache path for Overpass API payload",
    )
    parser.add_argument(
        "--refresh-osm-cache",
        action="store_true",
        help="Force fresh Overpass API fetch even when --osm-cache exists",
    )
    parser.add_argument(
        "--validator-jar",
        type=Path,
        default=None,
        help="Optional path to official MobilityData gtfs-validator-cli.jar",
    )
    parser.add_argument(
        "--validator-output",
        type=Path,
        default=None,
        help="Directory for gtfs-validator report.json / report.html",
    )
    parser.add_argument(
        "--java-bin",
        default="java",
        help="Java binary path for running gtfs-validator",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    summary = generate_poprad_mhd_gtfs(
        output_zip_path=args.output,
        source_dir=args.source_dir,
        source_url=args.source_url,
        osm_cache_path=args.osm_cache,
        refresh_osm_cache=args.refresh_osm_cache,
    )

    if args.validator_jar is not None:
        rep_dir = args.validator_output or (args.output.parent / "validator_report")
        val_summary = run_gtfs_validator(
            gtfs_zip_path=args.output,
            validator_jar_path=args.validator_jar,
            report_dir=rep_dir,
            java_bin=args.java_bin,
        )
        summary["validation"] = val_summary
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        if val_summary["errors"]:
            logger.error("gtfs-validator reported ERRORS: %s", val_summary["errors"])
            return 1
    else:
        print(json.dumps(summary, indent=2, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    sys.exit(main())
