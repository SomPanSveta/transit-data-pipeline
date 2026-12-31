#!/usr/bin/env python3
"""Deterministic PDF + OpenStreetMap -> GTFS generator for MHD Trenčín.

Parses the official vector timetable book `Trencin-2027.pdf` published by
TD Transport, s. r. o. (Transdev Slovensko) using PyMuPDF exact span coordinates
and `TimeTable_nove_SK` glyph legends, resolves all stop coordinates and route
geometries from OpenStreetMap via Overpass API, and emits a clean, spec-compliant
GTFS ZIP package verifiable with the official MobilityData `gtfs-validator`.
"""

from __future__ import annotations

import argparse
import collections
import csv
import dataclasses
import datetime as dt
import gzip
import hashlib
import heapq
import io
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Sequence

import pymupdf
import requests
from unidecode import unidecode

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from osm_shapes_enricher import (  # noqa: E402
    DEFAULT_OVERPASS_URLS,
    OVERPASS_USER_AGENT,
    OsmRelationCandidate,
    _PreparedPolyline,
    extract_candidates_from_elements,
    haversine_m,
    match_pattern_to_candidates,
    normalize_route_ref,
)

DEFAULT_PDF_URL = "https://trencin.transdev.sk/wp-content/uploads/2026/12/Trencin-2027.pdf"
PDF_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Tight bounding box covering Trenčín municipality and all MHD suburban endpoints
# (Kubrá, Kubrica, Opatová, Záblatie, Zlatovce, Biskupice, Nozdrkovce).
TRENCIN_MHD_BBOX: dict[str, float] = {
    "min_lat": 48.840,
    "min_lon": 17.960,
    "max_lat": 48.945,
    "max_lon": 18.120,
}

AGENCY_ID = "TD_TRANSPORT"
AGENCY_NAME = "MHD Trenčín (TD Transport, s. r. o.)"
AGENCY_URL = "https://trencin.transdev.sk"
AGENCY_TIMEZONE = "Europe/Bratislava"
AGENCY_LANG = "sk"
AGENCY_PHONE = "+421 910 717 545"

FEED_PUBLISHER_NAME = "Spojka Transit Data Pipeline (TD Transport CP + OpenStreetMap)"
FEED_PUBLISHER_URL = "https://trencin.transdev.sk/cestovny-poriadok/"
FEED_CONTACT_URL = "https://trencin.transdev.sk/kontakty/"
FEED_LANG = "sk"

PRESERVED_UPPERCASE_TOKENS: frozenset[str] = frozenset(
    {"OC", "ZŠ", "ŽST", "SOŠ", "LT", "II", "III", "IV", "SAD", "MHD", "VOP", "LOT"}
)

# Known OSM naming aliases where the MHD timetable name differs from the OSM stop/feature name.
OSM_STOP_ALIASES: dict[str, str] = {
    "zablatie cintorin": "zablatie razc",
    "mestska plavaren": "__feature_mestska_plavaren__",
    "jana halasu": "__feature_jana_halasu__",
}

BASE_DOW_SYMBOLS: frozenset[str] = frozenset({"X", "+", "1", "2", "3", "4", "5", "6", "7"})
NON_CALENDAR_TT_SYMBOLS: frozenset[str] = frozenset({"D", "H", "J", "K", "w", "x"})

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class PdfSpan:
    y0: float
    x0: float
    x1: float
    y1: float
    font: str
    size: float
    text: str

    @property
    def xc(self) -> float:
        return 0.5 * (self.x0 + self.x1)

    @property
    def yc(self) -> float:
        return 0.5 * (self.y0 + self.y1)

    @property
    def is_timetable_font(self) -> bool:
        return "TimeTable" in self.font

    @property
    def is_italic(self) -> bool:
        return "Itali" in self.font


@dataclasses.dataclass
class ParsedStopTime:
    stop_name: str
    arrival_min: int
    departure_min: int
    is_request_stop: bool


@dataclasses.dataclass(frozen=True)
class ParsedTrip:
    route_short_name: str
    trip_number: str
    direction_id: int
    calendar_symbols: tuple[str, ...]
    wheelchair_accessible: int
    stop_times: tuple[ParsedStopTime, ...]
    headsign: str


@dataclasses.dataclass(frozen=True)
class ParsedTimetableBook:
    valid_from: dt.date
    valid_to: dt.date
    pdf_sha256: str
    routes: dict[str, str]  # route_short_name -> route_long_name
    legend_definitions: dict[str, str]  # TimeTable_nove_SK symbol -> Slovak text
    route_wheelchair_all: dict[str, bool]
    route_wheelchair_trips: dict[str, set[str]]
    trips: list[ParsedTrip]
    stop_names: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class ResolvedStop:
    stop_id: str
    stop_name: str
    stop_lat: float
    stop_lon: float
    wheelchair_boarding: int = 0


def normalize_stop_key(name: str) -> str:
    """Normalize a Slovak stop name for deterministic matching against OSM."""
    ascii_text = unidecode(name).lower()
    for ch in ",.-/()\"'":
        ascii_text = ascii_text.replace(ch, " ")
    return " ".join(ascii_text.split())


def make_stop_id(stop_name: str) -> str:
    """Create a clean deterministic GTFS `stop_id` from a stop name."""
    slug = re.sub(r"[^a-z0-9]+", "_", unidecode(stop_name).lower()).strip("_")
    return f"tn_{slug}"


def format_gtfs_time(total_minutes: int) -> str:
    """Format minutes since service midnight as GTFS `HH:MM:00` (supports >= 24:00:00)."""
    hours, mins = divmod(total_minutes, 60)
    return f"{hours:02d}:{mins:02d}:00"


# Tokens inside ALL-CAPS route headers that normally begin lowercase mid-phrase in Slovak
LOWERCASE_CONTINUATION_WORDS: frozenset[str] = frozenset(
    {"park", "stanica", "mestečko", "plaváreň"}
)


def normalize_route_long_name(raw_title: str) -> str:
    """Convert ALL-CAPS Slovak route titles to clean mixed-case while preserving acronyms."""
    cleaned = " ".join(raw_title.split()).replace(" - ", " – ")

    def _fix_word(match: re.Match[str]) -> str:
        word = match.group(0)
        if word in PRESERVED_UPPERCASE_TOKENS:
            return word
        # Only convert multi-letter words that are entirely uppercase
        if len(word) >= 2 and word.isupper():
            titled = word[0].upper() + word[1:].lower()
            return titled
        return word

    mixed = re.sub(r"[^\W\d_]+", _fix_word, cleaned, flags=re.UNICODE)
    # Polish multi-word common nouns like "Autobusová Stanica" -> "Autobusová stanica",
    # "Priemyselný Park" -> "Priemyselný park", "Detské Mestečko" -> "Detské mestečko",
    # while keeping proper brand "OC City Park".
    mixed = re.sub(
        r"\b(Autobusová|Priemyselný|Detské|Mestská)\s+(Stanica|Park|Mestečko|Plaváreň)\b",
        lambda m: f"{m.group(1)} {m.group(2).lower()}",
        mixed,
    )
    return mixed


def route_visual_style(route_short_name: str) -> tuple[str, str]:
    """Return high-contrast WCAG-compliant (route_color, route_text_color) hex pair."""
    if route_short_name.startswith("N"):
        return ("1A237E", "FFFFFF")  # Night lines (deep indigo)
    if route_short_name.startswith("P"):
        return ("00695C", "FFFFFF")  # Industrial park lines (teal)
    if route_short_name.isalpha():
        return ("AD1457", "FFFFFF")  # School / special lines A-F (burgundy)
    if route_short_name in {"1", "8", "24"}:
        return ("C62828", "FFFFFF")  # High-frequency trunk corridors (crimson)
    return ("1565C0", "FFFFFF")  # Standard municipal bus lines (blue)


def download_pdf(pdf_url: str, dest_path: Path, timeout: int = 45) -> Path:
    """Download `Trencin-2027.pdf` with standard HTTP headers."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": PDF_USER_AGENT, "Accept": "application/pdf,*/*"}
    with requests.get(pdf_url, headers=headers, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        with dest_path.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=128 * 1024):
                if chunk:
                    fh.write(chunk)
    return dest_path


def _extract_page_spans(page: pymupdf.Page) -> list[PdfSpan]:
    spans: list[PdfSpan] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for sp in line.get("spans", []):
                txt = str(sp.get("text") or "").strip()
                if not txt:
                    continue
                bbox = sp["bbox"]
                font_short = str(sp.get("font") or "").split("+")[-1]
                spans.append(
                    PdfSpan(
                        y0=float(bbox[1]),
                        x0=float(bbox[0]),
                        x1=float(bbox[2]),
                        y1=float(bbox[3]),
                        font=font_short,
                        size=round(float(sp.get("size") or 0.0), 1),
                        text=txt,
                    )
                )
    spans.sort(key=lambda s: (s.y0, s.x0))
    return spans


def _parse_validity_dates(all_pages_spans: Sequence[Sequence[PdfSpan]]) -> tuple[dt.date, dt.date]:
    """Extract `Platí od DD.MM.YYYY do DD.MM.YYYY` from PDF headers."""
    joined = " ".join(
        s.text
        for page_spans in all_pages_spans[:5]
        for s in page_spans
        if s.y0 < 85.0
    )
    m = re.search(
        r"Plat[íi]\s+od\s+(\d{1,2})\.(\d{1,2})\.(\d{4})\s+do\s+(\d{1,2})\.(\d{1,2})\.(\d{4})",
        joined,
        flags=re.IGNORECASE,
    )
    if not m:
        raise ValueError(f"Could not find validity period in PDF header: {joined[:200]!r}")
    d1, m1, y1, d2, m2, y2 = (int(g) for g in m.groups())
    return dt.date(y1, m1, d1), dt.date(y2, m2, d2)


def _extract_legends_and_wheelchair(
    page_Routes: Sequence[tuple[str | None, list[PdfSpan]]],
) -> tuple[dict[str, str], dict[str, bool], dict[str, set[str]]]:
    """Extract every `TimeTable_nove_SK` legend definition and per-route wheelchair metadata."""
    legend_candidates: dict[str, list[str]] = collections.defaultdict(list)
    route_wheelchair_all: dict[str, bool] = {}
    route_wheelchair_trips: dict[str, set[str]] = collections.defaultdict(set)

    for route_short, spans in page_Routes:
        for sp in spans:
            if not sp.is_timetable_font:
                continue
            same_line = [
                other
                for other in spans
                if not other.is_timetable_font
                and abs(other.y0 - sp.y0) < 2.5
                and 5.0 < (other.x0 - sp.x1) < 35.0
                and other.size >= 6.0
            ]
            if not same_line:
                continue
            same_line.sort(key=lambda s: s.x0)
            first = same_line[0]
            cont = [
                other
                for other in spans
                if not other.is_timetable_font
                and abs(other.y0 - sp.y0) < 2.5
                and 0.0 <= (other.x0 - first.x1) < 5.0
            ]
            desc = first.text + "".join(c.text for c in sorted(cont, key=lambda c: c.x0))
            desc = " ".join(desc.split())
            if not any(
                kw in desc.lower()
                for kw in ("premáva", "nepremáva", "zastávk", "spoj", "prestup", "bezbariér")
            ):
                continue

            legend_candidates[sp.text].append(desc)

            if sp.text == "H" and route_short:
                low = desc.lower()
                if "všetky spoje" in low:
                    route_wheelchair_all[route_short] = True
                else:
                    # e.g. "spoj 1 s bezbariérovým prístupom do vozidla"
                    m_spoj = re.search(r"spoj(?:e)?\s+([\d,\s]+)\s+s\s+bezbari", low)
                    if m_spoj:
                        for tok in re.findall(r"\d+", m_spoj.group(1)):
                            route_wheelchair_trips[route_short].add(tok)

    # Pick the longest (untruncated) description for each symbol and heal column-clipped dates.
    legend_defs: dict[str, str] = {}
    for sym, descs in legend_candidates.items():
        best = max(descs, key=len)
        legend_defs[sym] = best

    # Heal column-clipped `31.1` at the end of `eg` when `eh` explicitly has `31.10.`
    if "eg" in legend_defs and legend_defs["eg"].endswith(",31.1"):
        if "31.10." in legend_defs.get("eh", ""):
            legend_defs["eg"] = legend_defs["eg"] + "0."

    return legend_defs, route_wheelchair_all, route_wheelchair_trips


def parse_timetable_pdf(pdf_path: Path) -> ParsedTimetableBook:
    """Deterministically parse all routes, tables, trips, stops, and legends from `Trencin-2027.pdf`."""
    pdf_bytes = pdf_path.read_bytes()
    pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    all_pages_spans: list[list[PdfSpan]] = [_extract_page_spans(page) for page in doc]
    valid_from, valid_to = _parse_validity_dates(all_pages_spans)

    routes: dict[str, str] = {}
    page_routes: list[tuple[str | None, list[PdfSpan]]] = []
    current_route: str | None = None

    for spans in all_pages_spans:
        r_spans = [s for s in spans if s.size >= 25.0 and s.y0 < 80.0 and not s.is_timetable_font]
        t_spans = [s for s in spans if 13.0 <= s.size <= 16.0 and s.y0 < 80.0 and not s.is_timetable_font]
        if r_spans:
            current_route = r_spans[0].text.strip()
            if t_spans and current_route not in routes:
                routes[current_route] = normalize_route_long_name(t_spans[0].text)
        page_routes.append((current_route, spans))

    legend_defs, route_wc_all, route_wc_trips = _extract_legends_and_wheelchair(page_routes)

    raw_trips: list[ParsedTrip] = []
    seen_dedup_keys: set[tuple[Any, ...]] = set()
    all_stop_names: set[str] = set()

    for pno, (route_short, spans) in enumerate(page_routes, 1):
        if not route_short:
            continue
        zz = [s for s in spans if "Zoznam zastávok" in s.text]
        zz.sort(key=lambda s: (round(s.y0, 0), round(s.x0, 0)))
        if not zz:
            continue

        # Group headers by row (stacked vs side-by-side tables)
        rows_of_zz: list[list[PdfSpan]] = []
        for z in zz:
            if not rows_of_zz or abs(z.y0 - rows_of_zz[-1][0].y0) > 5.0:
                rows_of_zz.append([z])
            else:
                rows_of_zz[-1].append(z)

        for r_idx, z_row in enumerate(rows_of_zz):
            y_top = z_row[0].y0 - 2.0
            y_bot = rows_of_zz[r_idx + 1][0].y0 - 12.0 if r_idx + 1 < len(rows_of_zz) else 595.0
            for c_idx, z in enumerate(z_row):
                zz_x0, zz_y0 = z.x0, z.y0
                has_tc = any(
                    s.text == "TČ"
                    and abs(s.y0 - zz_y0) < 3.0
                    and (zz_x0 - 55.0) <= s.x0 <= (zz_x0 - 20.0)
                    for s in spans
                )
                x_left = (zz_x0 - 48.0) if has_tc else (zz_x0 - 36.0)
                x_right = (z_row[c_idx + 1].x0 - 36.0) if c_idx + 1 < len(z_row) else 842.0

                tspans = [
                    s for s in spans
                    if y_top <= s.y0 <= y_bot and x_left <= s.x0 < x_right
                ]

                trip_num_spans = [
                    s for s in tspans
                    if not s.is_timetable_font
                    and not s.is_italic
                    and s.text.isdigit()
                    and s.x0 > zz_x0 + 85.0
                    and (zz_y0 - 2.0) <= s.y0 <= (zz_y0 + 12.0)
                ]
                trip_num_spans.sort(key=lambda s: s.xc)
                if not trip_num_spans:
                    raise ValueError(f"Page {pno} ({route_short}): table has no trip number row")

                trip_y = trip_num_spans[0].y0

                stop_spans = [
                    s for s in tspans
                    if not s.is_timetable_font
                    and not s.is_italic
                    and 6.0 <= s.size <= 7.0
                    and (zz_x0 - 33.0) <= s.x0 <= (zz_x0 - 20.0)
                    and s.y0 > trip_y + 5.0
                ]
                stop_spans.sort(key=lambda s: s.y0)
                if not stop_spans:
                    raise ValueError(f"Page {pno} ({route_short}): table has no stop rows")

                first_stop_y = stop_spans[0].y0

                stop_rows: list[dict[str, Any]] = []
                for st in stop_spans:
                    ry = st.yc
                    is_req = any(
                        s.is_timetable_font
                        and s.text == "D"
                        and abs(s.yc - ry) < 3.8
                        and s.x0 < st.x0
                        for s in tspans
                    )
                    stop_rows.append({"name": st.text, "yc": ry, "req": is_req})
                    all_stop_names.add(st.text)

                header_marks = [
                    s for s in tspans
                    if s.is_timetable_font
                    and (trip_y + 4.0) <= s.y0 <= (first_stop_y - 3.0)
                    and s.x0 > zz_x0 + 80.0
                ]

                for col in trip_num_spans:
                    c_xc = col.xc
                    t_no = col.text
                    direction_id = 0 if (int(t_no) % 2 == 1) else 1

                    col_marks = tuple(
                        sorted(
                            m.text
                            for m in header_marks
                            if abs(m.xc - c_xc) <= 10.3 and m.text not in NON_CALENDAR_TT_SYMBOLS
                        )
                    )
                    if not col_marks:
                        raise ValueError(
                            f"Page {pno} ({route_short}) trip {t_no}: missing calendar symbols"
                        )

                    merged_stops: list[ParsedStopTime] = []
                    for sr in stop_rows:
                        cell_digits = [
                            s for s in tspans
                            if not s.is_timetable_font
                            and not s.is_italic
                            and s.text.isdigit()
                            and abs(s.yc - sr["yc"]) < 3.8
                            and (c_xc - 10.5) <= s.xc <= (c_xc + 10.5)
                        ]
                        if not cell_digits:
                            continue
                        cell_digits.sort(key=lambda s: s.x0)
                        raw_hhmm = "".join(s.text for s in cell_digits)
                        if len(raw_hhmm) != 4:
                            raise ValueError(
                                f"Page {pno} ({route_short}) trip {t_no} stop {sr['name']!r}: "
                                f"unexpected time digits {raw_hhmm!r}"
                            )
                        hh, mm = int(raw_hhmm[:2]), int(raw_hhmm[2:])
                        if not (0 <= hh < 24 and 0 <= mm < 60):
                            raise ValueError(
                                f"Page {pno} ({route_short}) trip {t_no}: invalid clock {raw_hhmm!r}"
                            )
                        total_min = hh * 60 + mm

                        # Merge consecutive rows for the same stop (prích/odch or transfer dwell)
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
                            f"Page {pno} ({route_short}) trip {t_no}: fewer than 2 stops"
                        )

                    # Apply post-midnight (+1440 min) rollover for trips crossing 23:xx -> 00:xx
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
                                    f"Page {pno} ({route_short}) trip {t_no}: non-monotonic time "
                                    f"at {pst.stop_name!r} ({prev_t} -> {arr})"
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
                                    f"Page {pno} ({route_short}) trip {t_no}: departure < arrival "
                                    f"at {pst.stop_name!r} ({prev_t} -> {dep})"
                                )
                        pst.departure_min = dep
                        prev_t = dep

                    wc = (
                        1
                        if (
                            route_wc_all.get(route_short, False)
                            or t_no in route_wc_trips.get(route_short, set())
                        )
                        else 0
                    )

                    dedup_key = (
                        route_short,
                        t_no,
                        col_marks,
                        tuple((s.stop_name, s.arrival_min, s.departure_min) for s in merged_stops),
                    )
                    if dedup_key in seen_dedup_keys:
                        logger.debug(
                            "Deduplicating identical repeated trip %s/%s (%s)",
                            route_short,
                            t_no,
                            col_marks,
                        )
                        continue
                    seen_dedup_keys.add(dedup_key)

                    headsign = merged_stops[-1].stop_name
                    raw_trips.append(
                        ParsedTrip(
                            route_short_name=route_short,
                            trip_number=t_no,
                            direction_id=direction_id,
                            calendar_symbols=col_marks,
                            wheelchair_accessible=wc,
                            stop_times=tuple(merged_stops),
                            headsign=headsign,
                        )
                    )

    return ParsedTimetableBook(
        valid_from=valid_from,
        valid_to=valid_to,
        pdf_sha256=pdf_sha256,
        routes=routes,
        legend_definitions=legend_defs,
        route_wheelchair_all=route_wc_all,
        route_wheelchair_trips=dict(route_wc_trips),
        trips=raw_trips,
        stop_names=tuple(sorted(all_stop_names)),
    )


# ---------------------------------------------------------------------------
# Slovak Calendar Legend Parser & Exact Service Day Evaluator
# ---------------------------------------------------------------------------


def _resolve_day_month_in_window(
    day: int,
    month: int,
    valid_from: dt.date,
    valid_to: dt.date,
) -> list[dt.date]:
    """Resolve `(day, month)` to all matching `dt.date` instances inside `[valid_from, valid_to]`."""
    matches: list[dt.date] = []
    for year in range(valid_from.year, valid_to.year + 1):
        try:
            cand = dt.date(year, month, day)
        except ValueError:
            continue
        if valid_from <= cand <= valid_to:
            matches.append(cand)
    return matches


def _parse_slovak_date_list(
    expr: str,
    valid_from: dt.date,
    valid_to: dt.date,
) -> set[dt.date]:
    """Parse Slovak date list like `'23.12., od 4.1. do 8.1.,1.2.'` into concrete dates."""
    result: set[dt.date] = set()
    remaining = expr.strip()

    # 1. Extract range clauses: `od D1.M1. do D2.M2.`
    range_pattern = re.compile(r"od\s+(\d{1,2})\.(\d{1,2})\.\s*do\s+(\d{1,2})\.(\d{1,2})\.")
    for m in range_pattern.finditer(remaining):
        d1, m1, d2, m2 = (int(g) for g in m.groups())
        starts = _resolve_day_month_in_window(d1, m1, valid_from, valid_to)
        ends = _resolve_day_month_in_window(d2, m2, valid_from, valid_to)
        for s_date in starts:
            # Pair with earliest end date >= s_date
            valid_ends = [e_date for e_date in ends if e_date >= s_date]
            if valid_ends:
                e_date = min(valid_ends)
                cur = s_date
                while cur <= e_date:
                    result.add(cur)
                    cur += dt.timedelta(days=1)

    remaining = range_pattern.sub(" ", remaining)

    # 2. Extract individual `D.M.` tokens
    for m in re.finditer(r"(\d{1,2})\.(\d{1,2})\.", remaining):
        d, mo = int(m.group(1)), int(m.group(2))
        for dt_match in _resolve_day_month_in_window(d, mo, valid_from, valid_to):
            result.add(dt_match)

    return result


def derive_slovak_public_holidays(
    valid_from: dt.date,
    valid_to: dt.date,
    legend_defs: dict[str, str],
) -> set[dt.date]:
    """Compute official Slovak `dni pracovného pokoja` in `[valid_from, valid_to]`.

    Combines statutory fixed + Easter holidays with self-verification against the
    pre-holiday eve list (`eg` / `eh`) embedded in `Trencin-2027.pdf`.
    """
    holidays: set[dt.date] = set()

    def _easter_sunday(year: int) -> dt.date:
        # Anonymous Gregorian algorithm
        a = year % 19
        b = year // 100
        c = year % 100
        d = b // 4
        e = b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - d - g + 15) % 30
        i = c // 4
        k = c % 4
        l_val = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 22 * l_val) // 451
        month = (h + l_val - 7 * m + 114) // 31
        day = ((h + l_val - 7 * m + 114) % 31) + 1
        return dt.date(year, month, day)

    # Fixed Slovak days of rest (`dni pracovného pokoja` active in 2026/2027 timetable)
    # Note: 1.9. and 17.11. are no longer days of rest under Act 241/1993 Z.z.
    fixed_dm = [
        (1, 1),    # Deň vzniku SR
        (6, 1),    # Zjavenie Pána (Traja králi)
        (1, 5),    # Sviatok práce
        (8, 5),    # Deň víťazstva nad fašizmom
        (5, 7),    # Sviatok sv. Cyrila a Metoda
        (29, 8),   # Výročie SNP
        (15, 9),   # Sedembolestná Panna Mária
        (1, 11),   # Sviatok všetkých svätých
        (24, 12),  # Štedrý deň
        (25, 12),  # Prvý sviatok vianočný
        (26, 12),  # Druhý sviatok vianočný
    ]
    for d, m in fixed_dm:
        holidays.update(_resolve_day_month_in_window(d, m, valid_from, valid_to))

    for year in range(valid_from.year, valid_to.year + 1):
        easter = _easter_sunday(year)
        for delta in (-2, 1):  # Good Friday, Easter Monday
            cand = easter + dt.timedelta(days=delta)
            if valid_from <= cand <= valid_to:
                holidays.add(cand)

    # Cross-check against `eg` pre-holiday eves if present in legend
    if "eg" in legend_defs:
        eg_dates = _parse_slovak_date_list(legend_defs["eg"], valid_from, valid_to)
        for eve in eg_dates:
            nxt = eve + dt.timedelta(days=1)
            # 23.12. -> 24.12., 5.1. -> 6.1., 25.3. -> 26.3., ..., 31.10. -> 1.11.
            if valid_from <= nxt <= valid_to and nxt not in holidays:
                logger.info("Adding holiday %s inferred from PDF pre-holiday eve %s", nxt, eve)
                holidays.add(nxt)

    return holidays


def evaluate_service_dates(
    symbols: tuple[str, ...],
    valid_from: dt.date,
    valid_to: dt.date,
    legend_defs: dict[str, str],
    holidays: set[dt.date],
) -> set[dt.date]:
    """Evaluate exact active `dt.date` set for a tuple of `TimeTable_nove_SK` trip symbols."""
    all_days: list[dt.date] = []
    cur = valid_from
    while cur <= valid_to:
        all_days.append(cur)
        cur += dt.timedelta(days=1)

    base_syms = [s for s in symbols if s in BASE_DOW_SYMBOLS]
    mod_syms = [s for s in symbols if s not in BASE_DOW_SYMBOLS]

    active: set[dt.date] = set()
    if base_syms:
        for d in all_days:
            iso = d.isoweekday()  # 1=Mon .. 7=Sun
            is_hol = d in holidays
            match = False
            for bs in base_syms:
                if bs == "X" and (1 <= iso <= 5 and not is_hol):
                    match = True
                elif bs == "+" and (iso == 7 or is_hol):
                    match = True
                elif bs.isdigit() and iso == int(bs):
                    match = True
            if match:
                active.add(d)
    else:
        # No base DOW symbol: start empty and let `premáva len ...` populate active dates
        active = set()

    for ms in mod_syms:
        desc = legend_defs.get(ms)
        if not desc:
            raise ValueError(f"Missing PDF legend definition for calendar symbol {ms!r}")

        # Split compound clauses like "premáva tiež 28.12.,29.12.,30.12., nepremáva 24.12."
        clauses = [c.strip() for c in re.split(r",\s*(?=(?:ne)?premáva\b)", desc)]
        for clause in clauses:
            low = clause.lower()
            dates = _parse_slovak_date_list(clause, valid_from, valid_to)
            if low.startswith("premáva len "):
                active = set(dates) if not base_syms else (active & dates)
            elif low.startswith("premáva tiež "):
                active |= dates
            elif low.startswith("premáva "):
                active = (active & dates) if base_syms else set(dates)
            elif low.startswith("nepremáva "):
                active -= dates
            else:
                raise ValueError(f"Unrecognized calendar clause {clause!r} for symbol {ms!r}")

    return active


def build_gtfs_calendars(
    book: ParsedTimetableBook,
) -> tuple[dict[tuple[str, ...], str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Build compact GTFS `calendar.txt` + `calendar_dates.txt` rows for all symbol combos."""
    holidays = derive_slovak_public_holidays(
        book.valid_from, book.valid_to, book.legend_definitions
    )
    unique_combos = sorted({t.calendar_symbols for t in book.trips})

    combo_to_service_id: dict[tuple[str, ...], str] = {}
    calendar_rows: list[dict[str, Any]] = []
    calendar_date_rows: list[dict[str, Any]] = []

    all_days: list[dt.date] = []
    cur = book.valid_from
    while cur <= book.valid_to:
        all_days.append(cur)
        cur += dt.timedelta(days=1)

    start_str = book.valid_from.strftime("%Y%m%d")
    end_str = book.valid_to.strftime("%Y%m%d")

    for idx, combo in enumerate(unique_combos, 1):
        clean_tag = "_".join(
            "plus" if s == "+" else re.sub(r"[^A-Za-z0-9]+", "", s)
            for s in combo
        )
        service_id = f"SVC_{idx:02d}_{clean_tag}"
        combo_to_service_id[combo] = service_id

        active_dates = evaluate_service_dates(
            combo, book.valid_from, book.valid_to, book.legend_definitions, holidays
        )
        if not active_dates:
            raise ValueError(f"Calendar combination {combo!r} evaluated to 0 active dates!")

        # Choose weekly pattern (0/1 for each ISO weekday 1..7) minimizing calendar_dates exceptions.
        # Per GTFS spec, if all 7 days would be 0 (e.g. one-off holiday or sparse vacation services),
        # omit the row from calendar.txt and define the service purely in calendar_dates.txt.
        dow_flags: dict[int, int] = {}
        for iso_dow in range(1, 8):
            dow_days = [d for d in all_days if d.isoweekday() == iso_dow]
            active_cnt = sum(1 for d in dow_days if d in active_dates)
            dow_flags[iso_dow] = 1 if active_cnt > (len(dow_days) // 2) else 0

        has_any_weekly_day = any(v == 1 for v in dow_flags.values())
        if has_any_weekly_day:
            calendar_rows.append(
                {
                    "service_id": service_id,
                    "monday": dow_flags[1],
                    "tuesday": dow_flags[2],
                    "wednesday": dow_flags[3],
                    "thursday": dow_flags[4],
                    "friday": dow_flags[5],
                    "saturday": dow_flags[6],
                    "sunday": dow_flags[7],
                    "start_date": start_str,
                    "end_date": end_str,
                }
            )
            for d in all_days:
                base_on = dow_flags[d.isoweekday()] == 1
                actual_on = d in active_dates
                if actual_on and not base_on:
                    calendar_date_rows.append(
                        {
                            "service_id": service_id,
                            "date": d.strftime("%Y%m%d"),
                            "exception_type": 1,
                        }
                    )
                elif base_on and not actual_on:
                    calendar_date_rows.append(
                        {
                            "service_id": service_id,
                            "date": d.strftime("%Y%m%d"),
                            "exception_type": 2,
                        }
                    )
        else:
            for d in sorted(active_dates):
                calendar_date_rows.append(
                    {
                        "service_id": service_id,
                        "date": d.strftime("%Y%m%d"),
                        "exception_type": 1,
                    }
                )

    return combo_to_service_id, calendar_rows, calendar_date_rows


# ---------------------------------------------------------------------------
# OpenStreetMap Stop & Route Shape Resolution (Overpass API)
# ---------------------------------------------------------------------------


_KEPT_OSM_TAGS: frozenset[str] = frozenset(
    {
        "highway",
        "public_transport",
        "public_transport:version",
        "railway",
        "name",
        "alt_name",
        "official_name",
        "old_name",
        "loc_name",
        "wheelchair",
        "type",
        "route",
        "ref",
        "operator",
        "network",
        "oneway",
        "oneway:bus",
        "oneway:psv",
        "bus",
        "psv",
        "junction",
        "access",
        "service",
    }
)


def _compact_osm_payload(
    payload: dict[str, Any],
    bbox: dict[str, float] = TRENCIN_MHD_BBOX,
) -> dict[str, Any]:
    """Strip unused OSM tags and out-of-bbox long-distance relations to keep cache compact."""
    min_lat = bbox["min_lat"] - 0.05
    max_lat = bbox["max_lat"] + 0.05
    min_lon = bbox["min_lon"] - 0.05
    max_lon = bbox["max_lon"] + 0.05

    compact_els: list[dict[str, Any]] = []
    for el in payload.get("elements", []):
        etype = el.get("type")
        raw_tags = el.get("tags") or {}
        tags = {k: v for k, v in raw_tags.items() if k in _KEPT_OSM_TAGS}

        if etype == "relation":
            net = str(tags.get("network") or "").lower()
            op = str(tags.get("operator") or "").lower()
            if "flixbus" in net or "flixbus" in op:
                continue
            members = []
            out_of_box = False
            for m in el.get("members", []):
                if m.get("type") != "way":
                    continue
                geom = m.get("geometry")
                if not isinstance(geom, list) or len(geom) < 2:
                    continue
                pts = []
                for p in geom:
                    plat, plon = round(float(p["lat"]), 6), round(float(p["lon"]), 6)
                    if not (min_lat <= plat <= max_lat and min_lon <= plon <= max_lon):
                        out_of_box = True
                        break
                    pts.append({"lat": plat, "lon": plon})
                if out_of_box:
                    break
                members.append({"type": "way", "role": m.get("role", ""), "geometry": pts})
            if out_of_box or not members:
                continue
            compact_els.append({"type": "relation", "id": el.get("id"), "tags": tags, "members": members})
        elif etype == "way":
            entry: dict[str, Any] = {"type": "way", "id": el.get("id"), "tags": tags}
            if isinstance(el.get("center"), dict):
                entry["center"] = {
                    "lat": round(float(el["center"]["lat"]), 6),
                    "lon": round(float(el["center"]["lon"]), 6),
                }
            if isinstance(el.get("geometry"), list):
                entry["geometry"] = [
                    {"lat": round(float(p["lat"]), 6), "lon": round(float(p["lon"]), 6)}
                    for p in el["geometry"]
                ]
            compact_els.append(entry)
        elif etype == "node":
            if "lat" in el and "lon" in el:
                compact_els.append(
                    {
                        "type": "node",
                        "id": el.get("id"),
                        "lat": round(float(el["lat"]), 6),
                        "lon": round(float(el["lon"]), 6),
                        "tags": tags,
                    }
                )

    return {"elements": compact_els}


def _read_osm_cache(cache_path: Path) -> dict[str, Any]:
    raw = cache_path.read_bytes()
    if cache_path.suffix == ".gz" or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _write_osm_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if cache_path.suffix == ".gz":
        buf = io.BytesIO()
        with gzip.GzipFile(filename="osm.json", mode="wb", fileobj=buf, compresslevel=9, mtime=0) as gz:
            gz.write(serialized)
        cache_path.write_bytes(buf.getvalue())
    else:
        cache_path.write_bytes(serialized)


def fetch_osm_bundle(
    bbox: dict[str, float] = TRENCIN_MHD_BBOX,
    *,
    overpass_urls: Sequence[str] = DEFAULT_OVERPASS_URLS,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """Fetch stops, auxiliary named features, bus route relations, and streets in one Overpass call."""
    b_str = f"{bbox['min_lat']},{bbox['min_lon']},{bbox['max_lat']},{bbox['max_lon']}"
    query = (
        f"[out:json][timeout:{int(timeout_sec)}];"
        f"("
        f'node["highway"="bus_stop"]({b_str});'
        f'node["public_transport"="platform"]({b_str});'
        f'way["public_transport"="platform"]({b_str});'
        f'node["public_transport"="stop_position"]({b_str});'
        f'node["railway"~"^(station|halt)$"]({b_str});'
        f'nwr["name"="Mestská plaváreň"]({b_str});'
        f'way["name"="Jána Halašu"]({b_str});'
        f");"
        f"out center tags;"
        f'relation["type"="route"]["route"="bus"]["network"!~"Flixbus",i]({b_str});'
        f"out geom;"
        f'way["highway"~"^(trunk|primary|secondary|tertiary|unclassified|residential|living_street|service|busway|trunk_link|primary_link|secondary_link|tertiary_link)$"]({b_str});'
        f"out geom tags;"
    )

    headers = {"User-Agent": OVERPASS_USER_AGENT, "Accept": "application/json"}
    errors: list[str] = []
    with requests.Session() as http:
        for attempt, url in enumerate(overpass_urls, 1):
            if attempt > 1:
                time.sleep(1.5)
            try:
                resp = http.post(url, data={"data": query}, headers=headers, timeout=timeout_sec)
                resp.raise_for_status()
                payload = resp.json()
                elements = payload.get("elements")
                if not isinstance(elements, list) or not elements:
                    raise ValueError("Empty Overpass elements response")
                logger.info("Fetched %d OSM elements from %s", len(elements), url)
                return _compact_osm_payload(payload, bbox)
            except Exception as exc:
                errors.append(f"{url}: {exc}")
                logger.warning("Overpass fetch failed on %s: %s", url, exc)

    raise RuntimeError(f"All Overpass mirrors failed: {'; '.join(errors)}")


def resolve_stops_from_osm(
    stop_names: Sequence[str],
    osm_payload: dict[str, Any],
) -> dict[str, ResolvedStop]:
    """Deterministically resolve every PDF stop name to OSM coordinates."""
    exact_index: dict[str, list[tuple[float, float, bool, int]]] = collections.defaultdict(list)
    stripped_index: dict[str, list[tuple[float, float, bool, int]]] = collections.defaultdict(list)

    for el in osm_payload.get("elements", []):
        if el.get("type") == "relation" and el.get("tags", {}).get("type") == "route":
            continue
        tags = el.get("tags") or {}
        if el.get("type") == "way" and tags.get("highway") and tags.get("name") != "Jána Halašu" and tags.get("public_transport") != "platform":
            continue
        lat = el.get("lat")
        lon = el.get("lon")
        if lat is None or lon is None:
            center = el.get("center")
            if isinstance(center, dict):
                lat = center.get("lat")
                lon = center.get("lon")
            elif isinstance(el.get("geometry"), list) and el["geometry"]:
                pts = el["geometry"]
                lat = sum(p["lat"] for p in pts) / len(pts)
                lon = sum(p["lon"] for p in pts) / len(pts)
        if lat is None or lon is None:
            continue

        lat_f, lon_f = float(lat), float(lon)
        is_transit_stop = bool(
            tags.get("highway") == "bus_stop"
            or tags.get("public_transport") in ("platform", "stop_position")
            or tags.get("railway") in ("station", "halt")
        )
        is_platform = bool(
            tags.get("highway") == "bus_stop"
            or tags.get("public_transport") == "platform"
            or tags.get("railway") in ("station", "halt")
        )
        wc_tag = str(tags.get("wheelchair") or "").strip().lower()
        wc_val = 1 if wc_tag == "yes" else (2 if wc_tag == "no" else 0)

        # Register named auxiliary civic/street features under dedicated alias keys
        raw_name = tags.get("name", "")
        if not is_transit_stop:
            if raw_name == "Mestská plaváreň":
                exact_index["__feature_mestska_plavaren__"].append((lat_f, lon_f, True, wc_val))
            elif raw_name == "Jána Halašu":
                exact_index["__feature_jana_halasu__"].append((lat_f, lon_f, True, wc_val))
            continue

        for tag_key in ("name", "alt_name", "official_name", "old_name", "loc_name"):
            val = tags.get(tag_key)
            if not val:
                continue
            nk = normalize_stop_key(val)
            if not nk:
                continue
            exact_index[nk].append((lat_f, lon_f, is_platform, wc_val))
            if nk.startswith("trencin "):
                sub = nk[len("trencin "):].strip()
                if sub:
                    stripped_index[sub].append((lat_f, lon_f, is_platform, wc_val))

    resolved: dict[str, ResolvedStop] = {}
    missing: list[str] = []

    for sname in stop_names:
        nk = normalize_stop_key(sname)
        lookup_key = OSM_STOP_ALIASES.get(nk, nk)

        # Prefer exact MHD stop name matches before regional "Trenčín, ..." stripped matches
        cands = exact_index.get(lookup_key) or stripped_index.get(lookup_key) or []
        if not cands:
            missing.append(sname)
            continue

        plat_cands = [c for c in cands if c[2]] or cands

        # Outlier guard: if >1 candidates exist and one is a distant namesake (>400m from median),
        # keep the tightest cluster around the geographic median.
        med_lat = sorted(c[0] for c in plat_cands)[len(plat_cands) // 2]
        med_lon = sorted(c[1] for c in plat_cands)[len(plat_cands) // 2]
        clustered = [
            c for c in plat_cands
            if haversine_m((c[0], c[1]), (med_lat, med_lon)) <= 350.0
        ] or plat_cands

        avg_lat = round(sum(c[0] for c in clustered) / len(clustered), 6)
        avg_lon = round(sum(c[1] for c in clustered) / len(clustered), 6)
        wc_boarding = 1 if any(c[3] == 1 for c in clustered) else 0

        resolved[sname] = ResolvedStop(
            stop_id=make_stop_id(sname),
            stop_name=sname,
            stop_lat=avg_lat,
            stop_lon=avg_lon,
            wheelchair_boarding=wc_boarding,
        )

    if missing:
        raise ValueError(f"Unresolved MHD Trenčín stops in OSM ({len(missing)}): {missing}")

    return resolved


class _OsmRoadRouter:
    """Deterministic shortest-path bus router over OpenStreetMap highway ways."""

    _CLASS_WEIGHT: dict[str, float] = {
        "busway": 0.90,
        "trunk": 1.00,
        "trunk_link": 1.02,
        "primary": 1.00,
        "primary_link": 1.02,
        "secondary": 1.00,
        "secondary_link": 1.02,
        "tertiary": 1.02,
        "tertiary_link": 1.04,
        "unclassified": 1.06,
        "residential": 1.10,
        "living_street": 1.30,
        "service": 1.25,
    }

    def __init__(self, osm_elements: Sequence[dict[str, Any]]) -> None:
        self.coords: list[tuple[float, float]] = []
        self._node_idx: dict[tuple[int, int], int] = {}
        self.adj: list[list[tuple[int, float]]] = []
        # Store directed segments for stop snapping: (u, v, way_id, weight_mul)
        self.segments: list[tuple[int, int, int, float]] = []

        for el in osm_elements:
            if el.get("type") != "way":
                continue
            tags = el.get("tags") or {}
            hw = str(tags.get("highway") or "").strip().lower()
            if hw not in self._CLASS_WEIGHT:
                continue
            if tags.get("public_transport") == "platform":
                continue
            bus_tag = str(tags.get("bus") or tags.get("psv") or "").strip().lower()
            access_tag = str(tags.get("access") or "").strip().lower()
            service_tag = str(tags.get("service") or "").strip().lower()
            if hw == "service":
                if service_tag in ("driveway", "parking_aisle") and bus_tag not in ("yes", "designated"):
                    continue
                if access_tag in ("private", "no") and bus_tag not in ("yes", "designated"):
                    continue

            geom = el.get("geometry")
            if not isinstance(geom, list) or len(geom) < 2:
                continue

            w_mul = self._CLASS_WEIGHT[hw]
            oneway = str(tags.get("oneway") or "").strip().lower()
            oneway_bus = str(tags.get("oneway:bus") or tags.get("oneway:psv") or "").strip().lower()
            is_roundabout = str(tags.get("junction") or "").strip().lower() in ("roundabout", "circular")

            allow_fwd = oneway != "-1"
            allow_rev = True
            if oneway in ("yes", "1", "true") or is_roundabout:
                allow_rev = oneway_bus == "no" or bus_tag in ("opposite", "opposite_lane")
            if oneway == "-1":
                allow_rev = True
                allow_fwd = oneway_bus == "no"

            way_id = int(el.get("id", 0))
            pts = [self._intern(float(p["lat"]), float(p["lon"])) for p in geom]
            for i in range(len(pts) - 1):
                u, v = pts[i], pts[i + 1]
                if u == v:
                    continue
                dist = haversine_m(self.coords[u], self.coords[v])
                cost = max(0.5, dist * w_mul)
                if allow_fwd:
                    self.adj[u].append((v, cost))
                    self.segments.append((u, v, way_id, w_mul))
                if allow_rev:
                    self.adj[v].append((u, cost))
                    self.segments.append((v, u, -way_id, w_mul))

    def _intern(self, lat: float, lon: float) -> int:
        key = (int(round(lat * 1_000_000)), int(round(lon * 1_000_000)))
        idx = self._node_idx.get(key)
        if idx is None:
            idx = len(self.coords)
            self._node_idx[key] = idx
            self.coords.append((round(lat, 6), round(lon, 6)))
            self.adj.append([])
        return idx

    def snap_stop_candidates(
        self, lat: float, lon: float, max_dist_m: float = 85.0
    ) -> list[tuple[float, tuple[float, float], int, int, float, float]]:
        """Return up to 4 closest distinct-way road projections:
        (perp_dist_m, (plat, plon), u, v, dist_to_v_cost, dist_from_u_cost).
        """
        cos_lat = math.cos(math.radians(lat))
        m_per_lat = 111_194.93
        m_per_lon = m_per_lat * cos_lat
        best_by_way: dict[int, tuple[float, tuple[float, float], int, int, float, float]] = {}

        lat_pad = max_dist_m / m_per_lat
        lon_pad = max_dist_m / max(20_000.0, m_per_lon)

        for u, v, way_key, w_mul in self.segments:
            ulat, ulon = self.coords[u]
            vlat, vlon = self.coords[v]
            if (
                max(ulat, vlat) < lat - lat_pad
                or min(ulat, vlat) > lat + lat_pad
                or max(ulon, vlon) < lon - lon_pad
                or min(ulon, vlon) > lon + lon_pad
            ):
                continue
            dx = (vlon - ulon) * m_per_lon
            dy = (vlat - ulat) * m_per_lat
            px = (lon - ulon) * m_per_lon
            py = (lat - ulat) * m_per_lat
            lsq = dx * dx + dy * dy
            t = 0.0 if lsq <= 1e-9 else max(0.0, min(1.0, (px * dx + py * dy) / lsq))
            perp = math.hypot(px - t * dx, py - t * dy)
            if perp > max_dist_m:
                continue
            plat = round(ulat + t * (vlat - ulat), 6)
            plon = round(ulon + t * (vlon - ulon), 6)
            seg_len = math.sqrt(lsq)
            to_v_cost = (1.0 - t) * seg_len * w_mul
            from_u_cost = t * seg_len * w_mul
            prev = best_by_way.get(way_key)
            if prev is None or perp < prev[0]:
                best_by_way[way_key] = (perp, (plat, plon), u, v, to_v_cost, from_u_cost)

        ranked = sorted(best_by_way.values(), key=lambda x: x[0])
        if not ranked:
            return []
        min_d = ranked[0][0]
        # Keep candidates close to the stop (captures both sides of dual carriageways)
        return [c for c in ranked if c[0] <= max(45.0, min_d + 30.0)][:4]

    def route_stop_chain(
        self, stop_coords: Sequence[tuple[float, float]]
    ) -> tuple[tuple[float, float], ...] | None:
        """Route an ordered chain of stops along the OSM road network."""
        if len(stop_coords) < 2 or not self.segments:
            return None

        snaps = [self.snap_stop_candidates(lat, lon) for lat, lon in stop_coords]
        if any(not s for s in snaps):
            return None

        # Multi-stage shortest path choosing optimal carriageway candidate per stop
        n_stops = len(stop_coords)
        leg_polylines: list[list[list[tuple[float, float]]]] = []
        dp_cost = [c[0] * 1.5 for c in snaps[0]]
        dp_prev: list[list[int]] = []

        for step in range(n_stops - 1):
            src_cands = snaps[step]
            dst_cands = snaps[step + 1]
            straight_m = haversine_m(stop_coords[step], stop_coords[step + 1])
            max_search_cost = max(1200.0, straight_m * 4.5)

            next_cost = [float("inf")] * len(dst_cands)
            back_ptr = [0] * len(dst_cands)
            chosen_leg_for_dst: list[list[tuple[float, float]]] = [[] for _ in dst_cands]

            for s_idx, sc in enumerate(src_cands):
                if dp_cost[s_idx] == float("inf"):
                    continue
                _, s_proj, s_u, s_v, s_to_v, s_from_u = sc

                # Run bounded Dijkstra from s_v
                dist_map: dict[int, float] = {s_v: s_to_v}
                parent_map: dict[int, int] = {}
                pq: list[tuple[float, int]] = [(s_to_v, s_v)]
                targets_u = {dc[2] for dc in dst_cands}
                settled_targets: set[int] = set()

                while pq:
                    d_cur, node = heapq.heappop(pq)
                    if d_cur > max_search_cost:
                        break
                    if d_cur > dist_map.get(node, float("inf")):
                        continue
                    if node in targets_u:
                        settled_targets.add(node)
                        if len(settled_targets) == len(targets_u):
                            break
                    for nxt, w in self.adj[node]:
                        nd = d_cur + w
                        if nd < dist_map.get(nxt, float("inf")) and nd <= max_search_cost:
                            dist_map[nxt] = nd
                            parent_map[nxt] = node
                            heapq.heappush(pq, (nd, nxt))

                for d_idx, dc in enumerate(dst_cands):
                    d_perp, d_proj, d_u, d_v, _, d_from_u = dc
                    # Case 1: same directed segment and forward along it
                    if s_u == d_u and s_v == d_v and d_from_u >= s_from_u:
                        leg_cost = (d_from_u - s_from_u) + d_perp * 1.5
                        pts = [s_proj, d_proj]
                    elif d_u in dist_map:
                        leg_cost = dist_map[d_u] + d_from_u + d_perp * 1.5
                        chain_nodes = [d_u]
                        cur_n = d_u
                        while cur_n != s_v and cur_n in parent_map:
                            cur_n = parent_map[cur_n]
                            chain_nodes.append(cur_n)
                        chain_nodes.reverse()
                        pts = [s_proj, *(self.coords[n] for n in chain_nodes), d_proj]
                    else:
                        continue

                    total_c = dp_cost[s_idx] + leg_cost
                    if total_c < next_cost[d_idx]:
                        next_cost[d_idx] = total_c
                        back_ptr[d_idx] = s_idx
                        chosen_leg_for_dst[d_idx] = pts

            # Fallback if a road gap blocked all candidates on this leg
            if all(c == float("inf") for c in next_cost):
                best_prev = min(range(len(dp_cost)), key=lambda i: dp_cost[i])
                for d_idx, dc in enumerate(dst_cands):
                    next_cost[d_idx] = dp_cost[best_prev] + straight_m * 2.0
                    back_ptr[d_idx] = best_prev
                    chosen_leg_for_dst[d_idx] = [src_cands[best_prev][1], dc[1]]

            dp_cost = next_cost
            dp_prev.append(back_ptr)
            leg_polylines.append(chosen_leg_for_dst)

        # Backtrack full continuous polyline
        cur_d = min(range(len(dp_cost)), key=lambda i: dp_cost[i])
        chosen_legs: list[list[tuple[float, float]]] = []
        for step in range(n_stops - 2, -1, -1):
            chosen_legs.append(leg_polylines[step][cur_d])
            cur_d = dp_prev[step][cur_d]
        chosen_legs.reverse()

        stitched: list[tuple[float, float]] = []
        for leg in chosen_legs:
            for pt in leg:
                rpt = (round(pt[0], 6), round(pt[1], 6))
                if not stitched or stitched[-1] != rpt:
                    stitched.append(rpt)

        return tuple(stitched) if len(stitched) >= 2 else None


def _max_stop_distance_to_polyline_m(
    stop_coords: Sequence[tuple[float, float]],
    polyline_coords: Sequence[tuple[float, float]],
) -> float:
    poly = _PreparedPolyline(
        OsmRelationCandidate(
            relation_id="verify",
            refs=("V",),
            osm_mode="bus",
            coords=tuple(polyline_coords),
        )
    )
    return max(
        min(h[0] for h in poly.project_stop_candidates(lat, lon))
        for lat, lon in stop_coords
    )


def build_osm_shapes_for_trips(
    trips: Sequence[ParsedTrip],
    stops_by_name: dict[str, ResolvedStop],
    osm_payload: dict[str, Any],
    max_validator_stop_dist_m: float = 98.0,
) -> tuple[dict[int, str], list[dict[str, Any]]]:
    """Build street-accurate `shapes.txt` from OSM route relations + OSM highway router."""
    elements = osm_payload.get("elements", [])
    relations = [
        el for el in elements
        if el.get("type") == "relation" and el.get("tags", {}).get("type") == "route"
    ]
    candidates = extract_candidates_from_elements(relations)
    by_ref: dict[str, list[Any]] = collections.defaultdict(list)
    for cand in candidates:
        for ref in cand.refs:
            by_ref[ref].append(cand)

    road_router = _OsmRoadRouter(elements)

    # Group trips by (route_short_name, direction_id, ordered stop_id tuple)
    pattern_groups: dict[tuple[str, int, tuple[str, ...]], list[int]] = collections.defaultdict(list)
    for idx, t in enumerate(trips):
        sids = tuple(stops_by_name[st.stop_name].stop_id for st in t.stop_times)
        pattern_groups[(t.route_short_name, t.direction_id, sids)].append(idx)

    trip_idx_to_shape_id: dict[int, str] = {}
    shapes_by_id: dict[str, tuple[tuple[float, float], ...]] = {}

    for (r_short, dir_id, sids), trip_indices in sorted(pattern_groups.items()):
        sample_trip = trips[trip_indices[0]]
        scoords = [
            (stops_by_name[st.stop_name].stop_lat, stops_by_name[st.stop_name].stop_lon)
            for st in sample_trip.stop_times
        ]

        chosen_coords: tuple[tuple[float, float], ...] | None = None
        source_tag = "rel"

        # 1. Try exact OSM bus route relation first, accepting ONLY if every stop is <= 90m
        norm_ref = normalize_route_ref(r_short)
        ref_cands = by_ref.get(norm_ref, [])
        if ref_cands:
            match = match_pattern_to_candidates(
                stop_coords=scoords,
                gtfs_route_type=3,
                candidates=ref_cands,
            )
            if match is not None:
                max_d = _max_stop_distance_to_polyline_m(scoords, match.trimmed_coords)
                if max_d <= max_validator_stop_dist_m:
                    chosen_coords = match.trimmed_coords
                    source_tag = f"rel_{match.relation_id}"

        # 2. Fallback to deterministic OSM road-network routing through all stops
        if chosen_coords is None:
            routed = road_router.route_stop_chain(scoords)
            if routed is not None:
                max_d = _max_stop_distance_to_polyline_m(scoords, routed)
                if max_d <= max_validator_stop_dist_m:
                    chosen_coords = routed
                    source_tag = "osm_road"

        if chosen_coords is None:
            continue

        digest = hashlib.sha1(
            f"{r_short}:{dir_id}:{source_tag}:{','.join(sids)}".encode("utf-8")
        ).hexdigest()[:10]
        shape_id = f"shp_tn_{r_short}_{dir_id}_{digest}"
        shapes_by_id[shape_id] = chosen_coords
        for tidx in trip_indices:
            trip_idx_to_shape_id[tidx] = shape_id

    shape_rows: list[dict[str, Any]] = []
    for shape_id in sorted(shapes_by_id):
        coords = shapes_by_id[shape_id]
        for seq, (lat, lon) in enumerate(coords, 1):
            shape_rows.append(
                {
                    "shape_id": shape_id,
                    "shape_pt_lat": f"{lat:.6f}",
                    "shape_pt_lon": f"{lon:.6f}",
                    "shape_pt_sequence": seq,
                }
            )

    return trip_idx_to_shape_id, shape_rows


# ---------------------------------------------------------------------------
# GTFS Package Writer & Validator Runner
# ---------------------------------------------------------------------------


def _write_csv_to_zip(
    zf: zipfile.ZipFile,
    filename: str,
    fieldnames: Sequence[str],
    rows: Sequence[dict[str, Any]],
) -> None:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    zinfo = zipfile.ZipInfo(filename=filename, date_time=(2026, 12, 13, 0, 0, 0))
    zinfo.compress_type = zipfile.ZIP_DEFLATED
    zf.writestr(zinfo, buf.getvalue().encode("utf-8"))


def generate_trencin_mhd_gtfs(
    output_zip_path: Path,
    *,
    pdf_path: Path | None = None,
    pdf_url: str = DEFAULT_PDF_URL,
    osm_cache_path: Path | None = None,
    refresh_osm_cache: bool = False,
) -> dict[str, Any]:
    """End-to-end deterministic build of `mhd_trencin_gtfs.zip`."""
    with tempfile.TemporaryDirectory(prefix="trencin_mhd_pdf_") as tmp_str:
        if pdf_path is None:
            local_pdf = Path(tmp_str) / "Trencin-2027.pdf"
            logger.info("Downloading official timetable PDF from %s", pdf_url)
            download_pdf(pdf_url, local_pdf)
        else:
            local_pdf = Path(pdf_path)

        book = parse_timetable_pdf(local_pdf)

    if osm_cache_path is not None and osm_cache_path.exists() and not refresh_osm_cache:
        logger.info("Loading cached OSM Overpass snapshot from %s", osm_cache_path)
        osm_payload = _read_osm_cache(osm_cache_path)
    else:
        try:
            osm_payload = fetch_osm_bundle(TRENCIN_MHD_BBOX)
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
        r_color, r_text_color = route_visual_style(r_short)
        route_rows.append(
            {
                "route_id": f"MHD_TN_{r_short}",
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
        base_tid = f"MHD_TN_{trip.route_short_name}_{trip.trip_number}"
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
                "route_id": f"MHD_TN_{trip.route_short_name}",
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

    output_zip_path = Path(output_zip_path)
    output_zip_path.parent.mkdir(parents=True, exist_ok=True)
    staging_zip = output_zip_path.with_suffix(".zip.tmp")

    with zipfile.ZipFile(staging_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        _write_csv_to_zip(
            zf,
            "agency.txt",
            ["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang", "agency_phone"],
            agency_rows,
        )
        _write_csv_to_zip(
            zf,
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
        )
        _write_csv_to_zip(
            zf,
            "stops.txt",
            ["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "wheelchair_boarding"],
            stop_rows,
        )
        _write_csv_to_zip(
            zf,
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
        )
        _write_csv_to_zip(
            zf,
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
        )
        _write_csv_to_zip(
            zf,
            "calendar_dates.txt",
            ["service_id", "date", "exception_type"],
            calendar_date_rows,
        )
        _write_csv_to_zip(
            zf,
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
        )
        _write_csv_to_zip(
            zf,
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
        )
        if shape_rows:
            _write_csv_to_zip(
                zf,
                "shapes.txt",
                [
                    "shape_id",
                    "shape_pt_lat",
                    "shape_pt_lon",
                    "shape_pt_sequence",
                ],
                shape_rows,
            )

    os.replace(staging_zip, output_zip_path)
    zip_sha256 = hashlib.sha256(output_zip_path.read_bytes()).hexdigest()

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
    logger.info("Generated MHD Trenčín GTFS: %s", json.dumps(summary))
    return summary


def run_gtfs_validator(
    gtfs_zip_path: Path,
    validator_jar_path: Path,
    report_dir: Path,
    *,
    java_bin: str = "java",
    country_code: str = "SK",
) -> dict[str, Any]:
    """Execute official MobilityData `gtfs-validator` CLI and summarize `report.json`."""
    report_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        java_bin,
        "-jar",
        str(validator_jar_path),
        "-i",
        str(gtfs_zip_path),
        "-o",
        str(report_dir),
        "-c",
        country_code,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"gtfs-validator exited with code {proc.returncode}:\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

    report_json = json.loads((report_dir / "report.json").read_text(encoding="utf-8"))
    notices = report_json.get("notices", [])
    by_severity: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for n in notices:
        by_severity[str(n.get("severity", "UNKNOWN"))].append(
            {"code": n.get("code"), "totalNotices": n.get("totalNotices")}
        )
    return {
        "errors": by_severity.get("ERROR", []),
        "warnings": by_severity.get("WARNING", []),
        "infos": by_severity.get("INFO", []),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate deterministic GTFS ZIP for MHD Trenčín from official PDF + OSM."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("out/mhd_trencin_gtfs.zip"),
        help="Destination GTFS ZIP path",
    )
    parser.add_argument(
        "--pdf-path",
        type=Path,
        default=None,
        help="Optional local Trencin-2027.pdf path (downloads from official URL if omitted)",
    )
    parser.add_argument(
        "--pdf-url",
        default=DEFAULT_PDF_URL,
        help="Official TD Transport PDF URL",
    )
    parser.add_argument(
        "--osm-cache",
        type=Path,
        default=None,
        help="Optional JSON cache path for Overpass API payload",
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

    summary = generate_trencin_mhd_gtfs(
        output_zip_path=args.output,
        pdf_path=args.pdf_path,
        pdf_url=args.pdf_url,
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
