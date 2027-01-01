#!/usr/bin/env python3
"""Deterministic PDF + OpenStreetMap -> GTFS generator for MHD Trnava.

Discovers and parses the official line timetable PDFs published by ARRIVA Trnava, a.s.
(`https://arriva.sk/trnava/mestska-doprava/cestovne-poriadky/`, lines 1–8 and 11),
decodes `Timetable` PUA calendar and stop glyphs, applies the year-end
24.12.2026–3.1.2027 public-holiday regime override from the PDF footer, resolves all
stop coordinates and street-accurate shapes from OpenStreetMap via Overpass API, and
emits a deterministic GTFS ZIP verifiable with MobilityData `gtfs-validator`.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import logging
import re
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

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
    NON_CALENDAR_TT_SYMBOLS,
    ParsedStopTime,
    ParsedTimetableBook,
    ParsedTrip,
    PdfSpan,
    ResolvedStop,
    _read_osm_cache,
    _write_osm_cache,
    browser_headers,
    build_gtfs_calendars,
    derive_slovak_public_holidays,
    download_pdf,
    evaluate_service_dates,
    extract_page_spans,
    format_gtfs_time,
    format_slovak_route_title,
    normalize_stop_name,
    route_visual_style,
    run_gtfs_validator,
    write_gtfs_zip,
)
from mhd_gtfs_common import _compact_osm_payload as _common_compact_osm_payload
from mhd_gtfs_common import (
    build_osm_shapes_for_trips as _common_build_osm_shapes_for_trips,
)
from mhd_gtfs_common import fetch_osm_bundle as _common_fetch_osm_bundle
from mhd_gtfs_common import resolve_stops_from_osm as _common_resolve_stops_from_osm

DEFAULT_INDEX_URL = "https://arriva.sk/trnava/mestska-doprava/cestovne-poriadky/"
DEFAULT_OSM_CACHE_PATH = SCRIPT_DIR.parent / "config" / "trnava_mhd_osm_cache.json.gz"

TRNAVA_MHD_BBOX: dict[str, float] = {
    "min_lat": 48.330,
    "min_lon": 17.520,
    "max_lat": 48.430,
    "max_lon": 17.660,
}

AGENCY_ID = "ARRIVA_TRNAVA"
AGENCY_NAME = "MHD Trnava (ARRIVA Trnava, a.s.)"
AGENCY_URL = "https://arriva.sk/trnava/mestska-doprava/"
AGENCY_PHONE = "+421 915 733 733"

FEED_PUBLISHER_NAME = "Spojka Transit Data Pipeline (ARRIVA Trnava CP + OpenStreetMap)"
FEED_PUBLISHER_URL = DEFAULT_INDEX_URL
FEED_CONTACT_URL = "https://arriva.sk/trnava/kontakty/"

VALID_FROM_DATE = dt.date(2026, 12, 13)
VALID_TO_DATE = dt.date(2027, 12, 11)

TRNAVA_PDF_URL_RE = re.compile(
    r"/files/tt/cp/mhd/trnava/2027/2071\d{2}\.pdf(?:\?|$)",
    re.IGNORECASE,
)

# Known OSM naming aliases where the Trnava MHD timetable name differs from the OSM stop name.
OSM_STOP_ALIASES: dict[str, str] = {
    "f urbanka": "ferka urbanka",
    "kamenna cesta cint": "kamenna cesta cintorin",
    "modranka cint": "modranka cintorin",
    "t vansovej cint": "t vansovej cintorin",
    "viktoriniho nam": "viktoriniho namestie",
    "s banica": "stefana banica",
}

TRNAVA_NON_CALENDAR_TT_SYMBOLS: frozenset[str] = NON_CALENDAR_TT_SYMBOLS | frozenset({"æ"})

_YEAR_END_REGIME_RE = re.compile(
    r"V\s+obdob[íi]\s+od\s+(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})\s+"
    r"do\s+(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})\s+"
    r"je\s+prevádzka\s+MHD\s+Trnava\s+zabezpečovaná\s+v\s+režime\s+voľný\s+deň/sviatok",
    re.IGNORECASE,
)

TRNAVA_PRESERVED_TOKENS: tuple[str, ...] = ("BOGE",)

logger = logging.getLogger(__name__)


def is_trnava_timetable_font(span: PdfSpan) -> bool:
    """Return True for `Timetable` / `TimeTable_nove_SK` PUA glyph fonts."""
    return "timetable" in span.font.lower()


def decode_timetable_pua(text: str) -> str:
    """Decode `Timetable` Private Use Area glyphs (`0xF000..0xF0FF` -> ASCII/Latin-1)."""
    return "".join(
        chr(ord(c) - 0xF000) if 0xF000 <= ord(c) <= 0xF0FF else c
        for c in text
    )


def tokenize_trnava_timetable_symbols(raw_decoded: str) -> tuple[str, ...]:
    """Split a decoded `Timetable` symbol string (e.g. `'6+ce'`, `'Xga'`) into tokens."""
    tokens: list[str] = []
    idx = 0
    n = len(raw_decoded)
    while idx < n:
        ch = raw_decoded[idx]
        if ch.isspace():
            idx += 1
            continue
        if ch in BASE_DOW_SYMBOLS or ch in TRNAVA_NON_CALENDAR_TT_SYMBOLS:
            tokens.append(ch)
            idx += 1
        elif idx + 1 < n and ch.isalpha() and raw_decoded[idx + 1].isalpha():
            tokens.append(raw_decoded[idx : idx + 2])
            idx += 2
        else:
            tokens.append(ch)
            idx += 1
    return tuple(tokens)


def discover_trnava_pdf_urls(
    html_text: str,
    base_url: str = DEFAULT_INDEX_URL,
) -> list[str]:
    """Extract official active 2027 MHD Trnava line PDF URLs from ARRIVA Trnava HTML."""
    unescaped = html_text.replace(r"\/", "/")
    candidates: list[str] = []
    candidates.extend(
        re.findall(
            r"""(?:https?://|/)[^\s"'<>\\]+\.pdf(?:\?[^\s"'<>\\]*)?""",
            unescaped,
            flags=re.IGNORECASE,
        )
    )
    candidates.extend(
        re.findall(
            r"""(?:href|src)\s*=\s*["']([^"']+\.pdf(?:\?[^"']*)?)["']""",
            unescaped,
            flags=re.IGNORECASE,
        )
    )

    discovered: set[str] = set()
    for raw in candidates:
        full_url = urljoin(base_url, raw.strip())
        low = full_url.lower()
        if "primesto/" in low or re.search(r"_old\.pdf(?:\?|$)", low):
            continue
        if TRNAVA_PDF_URL_RE.search(full_url):
            discovered.add(full_url)

    return sorted(discovered)


def _extract_trnava_legends_and_free_day_override(
    all_pages_spans: Sequence[Sequence[PdfSpan]],
) -> tuple[dict[str, str], set[dt.date]]:
    """Extract decoded `Timetable` calendar legends and the year-end `+` regime range."""
    legend_defs: dict[str, str] = {}
    free_day_override_dates: set[dt.date] = set()

    for spans in all_pages_spans:
        full_text = " ".join(s.text for s in spans)
        m_regime = _YEAR_END_REGIME_RE.search(full_text)
        if m_regime:
            d1, m1, y1, d2, m2, y2 = (int(g) for g in m_regime.groups())
            cur = dt.date(y1, m1, d1)
            end = dt.date(y2, m2, d2)
            while cur <= end:
                free_day_override_dates.add(cur)
                cur += dt.timedelta(days=1)

        for sp in spans:
            if not is_trnava_timetable_font(sp) or sp.x0 > 40.0 or sp.size < 8.5:
                continue
            sym = decode_timetable_pua(sp.text).strip()
            if not sym or sym in TRNAVA_NON_CALENDAR_TT_SYMBOLS:
                continue
            same_line = [
                other
                for other in spans
                if not is_trnava_timetable_font(other)
                and abs(other.y0 - sp.y0) < 2.5
                and other.x0 > sp.x1
            ]
            if not same_line:
                continue
            same_line.sort(key=lambda s: s.x0)
            desc = " ".join(s.text for s in same_line)
            desc = re.sub(r"^\s*-\s*", "", desc).strip()
            low = desc.lower()
            if any(
                low.startswith(prefix)
                for prefix in ("premáva ", "nepremáva ")
            ):
                prev = legend_defs.get(sym, "")
                if len(desc) > len(prev):
                    legend_defs[sym] = desc

    return legend_defs, free_day_override_dates


def _parse_single_trnava_pdf(
    pdf_path: Path,
) -> tuple[
    str,
    str,
    str,
    dict[str, str],
    set[dt.date],
    list[ParsedTrip],
    set[str],
]:
    """Parse one ARRIVA Trnava line PDF (`2071XX.pdf`) into route, legends, and trips."""
    pdf_bytes = pdf_path.read_bytes()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    all_pages_spans = [extract_page_spans(page) for page in doc]

    header_text = " ".join(s.text for s in all_pages_spans[0] if s.y0 < 95.0)
    m_lic = re.search(r"Licenčn[ée]\s+číslo\s+linky:\s*(\d{6})", header_text, re.IGNORECASE)
    if not m_lic:
        raise ValueError(f"{pdf_path.name}: missing 'Licenčné číslo linky'")
    license_no = m_lic.group(1)
    route_short = str(int(license_no[-2:]))

    m_eff = re.search(r"Effective:\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", header_text, re.IGNORECASE)
    if not m_eff:
        raise ValueError(f"{pdf_path.name}: missing 'Platí od | Effective' date")

    legend_defs, free_day_override_dates = _extract_trnava_legends_and_free_day_override(
        all_pages_spans
    )

    dir_titles: dict[int, str] = {}
    dir_first_stops: dict[int, str] = {}
    trips: list[ParsedTrip] = []
    seen_dedup_keys: set[tuple[Any, ...]] = set()
    stop_names: set[str] = set()

    for pno, spans in enumerate(all_pages_spans, 1):
        title_spans = [
            s for s in spans
            if not is_trnava_timetable_font(s) and s.size >= 15.0 and s.y0 < 90.0
        ]
        page_dir_title = " ".join(s.text for s in sorted(title_spans, key=lambda s: s.x0)).strip()

        zz = [s for s in spans if "Zastávka" in s.text and s.y0 < 110.0]
        if not zz:
            continue
        zz_y0 = zz[0].y0

        # Section headers (e.g. 'Pracovný deň', 'Sobota, nedeľa, sviatok', 'Denne')
        section_spans = [
            s for s in spans
            if not is_trnava_timetable_font(s)
            and not s.is_italic
            and abs(s.y0 - zz_y0) < 3.0
            and s.x0 > 170.0
        ]
        section_spans.sort(key=lambda s: s.x0)

        trip_num_spans = [
            s for s in spans
            if not is_trnava_timetable_font(s)
            and not s.is_italic
            and s.text.isdigit()
            and (zz_y0 + 8.0) <= s.y0 <= (zz_y0 + 22.0)
            and s.x0 > 170.0
        ]
        trip_num_spans.sort(key=lambda s: s.xc)
        if not trip_num_spans:
            raise ValueError(f"{pdf_path.name} p.{pno}: no trip number columns found")
        trip_y = trip_num_spans[0].y0

        tt_mark_spans = [
            s for s in spans
            if is_trnava_timetable_font(s)
            and (trip_y + 5.0) <= s.y0 <= (trip_y + 20.0)
            and s.x0 > 165.0
        ]

        # Stop rows start below the Timetable symbol header row and carry a fare-zone / platform token
        stop_spans = [
            s for s in spans
            if not is_trnava_timetable_font(s)
            and not s.is_italic
            and 7.0 <= s.size <= 8.0
            and 20.0 <= s.x0 <= 38.0
            and s.y0 > trip_y + 22.0
            and any(
                not is_trnava_timetable_font(o)
                and abs(o.y0 - s.y0) < 2.5
                and 140.0 <= o.x0 <= 170.0
                for o in spans
            )
        ]
        stop_spans.sort(key=lambda s: s.y0)
        if not stop_spans:
            raise ValueError(f"{pdf_path.name} p.{pno}: no stop rows found")

        stop_rows: list[dict[str, Any]] = []
        for st in stop_spans:
            ry = st.yc
            is_req = any(
                is_trnava_timetable_font(s)
                and decode_timetable_pua(s.text) == "æ"
                and abs(s.yc - ry) < 3.0
                and s.x0 < st.x0
                for s in spans
            )
            stop_rows.append({"name": st.text, "yc": ry, "req": is_req})
            stop_names.add(st.text)

        for col in trip_num_spans:
            c_xc = col.xc
            t_no = col.text
            direction_id = 0 if (int(t_no) % 2 == 1) else 1
            if page_dir_title and direction_id not in dir_titles:
                dir_titles[direction_id] = page_dir_title
            if direction_id not in dir_first_stops:
                dir_first_stops[direction_id] = stop_rows[0]["name"]

            # Determine active section header for this trip column
            col_section = ""
            for sec in section_spans:
                if sec.x0 <= c_xc + 20.0:
                    col_section = sec.text
            if not col_section and section_spans:
                col_section = section_spans[0].text

            matched_marks = [
                m for m in tt_mark_spans if abs(m.xc - c_xc) <= 9.0
            ]
            raw_tokens: list[str] = []
            for m in matched_marks:
                decoded = decode_timetable_pua(m.text)
                for tok in tokenize_trnava_timetable_symbols(decoded):
                    if tok not in TRNAVA_NON_CALENDAR_TT_SYMBOLS:
                        raw_tokens.append(tok)

            has_base = any(tok in BASE_DOW_SYMBOLS for tok in raw_tokens)
            if not has_base and "denne" in col_section.lower():
                raw_tokens = ["X", "6", "+", *raw_tokens]

            col_marks = tuple(sorted(set(raw_tokens)))
            if not col_marks:
                raise ValueError(
                    f"{pdf_path.name} p.{pno} trip {t_no}: missing calendar symbols"
                )

            merged_stops: list[ParsedStopTime] = []
            for sr in stop_rows:
                cell_spans = [
                    s for s in spans
                    if abs(s.yc - sr["yc"]) < 3.0
                    and abs(s.xc - c_xc) <= 9.5
                ]
                if not cell_spans:
                    continue
                if any(
                    is_trnava_timetable_font(s) and decode_timetable_pua(s.text) == "K"
                    for s in cell_spans
                ):
                    continue
                time_texts = [
                    s.text for s in sorted(cell_spans, key=lambda s: s.x0)
                    if not is_trnava_timetable_font(s) and not s.is_italic
                ]
                raw_time = "".join(time_texts).strip()
                m_time = re.fullmatch(r"(\d{2}):(\d{2})", raw_time)
                if not m_time:
                    raise ValueError(
                        f"{pdf_path.name} p.{pno} trip {t_no} stop {sr['name']!r}: "
                        f"unexpected time {raw_time!r}"
                    )
                hh, mm = int(m_time.group(1)), int(m_time.group(2))
                if not (0 <= hh < 24 and 0 <= mm < 60):
                    raise ValueError(
                        f"{pdf_path.name} p.{pno} trip {t_no}: invalid clock {raw_time!r}"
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
                    f"{pdf_path.name} p.{pno} trip {t_no}: fewer than 2 stops"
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
                            f"{pdf_path.name} p.{pno} trip {t_no}: non-monotonic time "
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
                            f"{pdf_path.name} p.{pno} trip {t_no}: departure < arrival "
                            f"at {pst.stop_name!r} ({prev_t} -> {dep})"
                        )
                pst.departure_min = dep
                prev_t = dep

            dedup_key = (
                route_short,
                t_no,
                col_marks,
                tuple((s.stop_name, s.arrival_min, s.departure_min) for s in merged_stops),
            )
            if dedup_key in seen_dedup_keys:
                continue
            seen_dedup_keys.add(dedup_key)

            headsign = merged_stops[-1].stop_name
            trips.append(
                ParsedTrip(
                    route_short_name=route_short,
                    trip_number=t_no,
                    direction_id=direction_id,
                    calendar_symbols=col_marks,
                    wheelchair_accessible=0,
                    stop_times=tuple(merged_stops),
                    headsign=headsign,
                )
            )

    if 0 in dir_titles and 1 in dir_titles:
        route_long = format_slovak_route_title(
            f"{dir_titles[1]} – {dir_titles[0]}",
            extra_preserved_tokens=TRNAVA_PRESERVED_TOKENS,
        )
    elif 0 in dir_titles:
        t0 = dir_titles[0]
        if t0 == "Šrobárova":
            route_long = "Šrobárova – Železničná stanica – Šrobárova"
        else:
            start_s = dir_first_stops.get(0, "")
            route_long = (
                format_slovak_route_title(
                    f"{start_s} – {t0}",
                    extra_preserved_tokens=TRNAVA_PRESERVED_TOKENS,
                )
                if start_s and start_s != t0
                else format_slovak_route_title(
                    t0,
                    extra_preserved_tokens=TRNAVA_PRESERVED_TOKENS,
                )
            )
    else:
        route_long = f"Linka {route_short}"

    return (
        route_short,
        route_long,
        pdf_sha,
        legend_defs,
        free_day_override_dates,
        trips,
        stop_names,
    )


def parse_trnava_timetable_pdfs(
    pdf_paths: Sequence[Path],
) -> tuple[ParsedTimetableBook, set[dt.date]]:
    """Parse all 9 ARRIVA Trnava line PDFs into a unified `ParsedTimetableBook`."""
    if not pdf_paths:
        raise ValueError("No Trnava timetable PDFs provided")

    sorted_paths = sorted((Path(p) for p in pdf_paths), key=lambda p: p.name)
    routes: dict[str, str] = {}
    legend_defs: dict[str, str] = {}
    free_day_override_dates: set[dt.date] = set()
    all_trips: list[ParsedTrip] = []
    all_stops: set[str] = set()
    sha_parts: list[str] = []

    parsed_rows = [_parse_single_trnava_pdf(p) for p in sorted_paths]
    parsed_rows.sort(key=lambda row: int(row[0]) if row[0].isdigit() else 9999)

    for r_short, r_long, pdf_sha, r_legends, r_free_dates, r_trips, r_stops in parsed_rows:
        routes[r_short] = r_long
        sha_parts.append(f"{r_short}:{pdf_sha}")
        for sym, desc in r_legends.items():
            if len(desc) > len(legend_defs.get(sym, "")):
                legend_defs[sym] = desc
        free_day_override_dates.update(r_free_dates)
        all_trips.extend(r_trips)
        all_stops.update(r_stops)

    combined_sha = hashlib.sha256("|".join(sha_parts).encode("utf-8")).hexdigest()
    book = ParsedTimetableBook(
        valid_from=VALID_FROM_DATE,
        valid_to=VALID_TO_DATE,
        pdf_sha256=combined_sha,
        routes=routes,
        legend_definitions=legend_defs,
        route_wheelchair_all={},
        route_wheelchair_trips={},
        trips=all_trips,
        stop_names=tuple(sorted(all_stops)),
    )
    return book, free_day_override_dates


def evaluate_trnava_service_dates(
    symbols: tuple[str, ...],
    valid_from: dt.date,
    valid_to: dt.date,
    legend_defs: dict[str, str],
    holidays: set[dt.date],
    free_day_override_dates: set[dt.date] | None = None,
) -> set[dt.date]:
    """Evaluate exact active dates for Trnava symbols, enforcing the 24.12.–3.1. `+` regime."""
    if not free_day_override_dates:
        return evaluate_service_dates(symbols, valid_from, valid_to, legend_defs, holidays)

    # First evaluate normal base+modifier dates across the full window
    # by computing base dates with the 24.12..3.1 override BEFORE trip-level modifiers.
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
            if d in free_day_override_dates:
                # 24.12.2026..3.1.2027 runs strictly in public-holiday '+' regime (not 'X' or '6')
                if "+" in base_syms:
                    active.add(d)
                continue
            iso = d.isoweekday()
            is_hol = d in holidays
            if any(
                (bs == "X" and 1 <= iso <= 5 and not is_hol)
                or (bs == "+" and (iso == 7 or is_hol))
                or (bs.isdigit() and iso == int(bs))
                for bs in base_syms
            ):
                active.add(d)

    if not mod_syms:
        return active

    # Apply explicit trip-level premáva/nepremáva modifiers via shared engine
    # using a sentinel base/dates combination or direct clause evaluation.
    from mhd_gtfs_common import parse_slovak_date_list

    for ms in mod_syms:
        desc = legend_defs.get(ms)
        if not desc:
            raise ValueError(f"Missing PDF legend definition for calendar symbol {ms!r}")
        normalized_desc = " ".join(desc.split())
        clauses = [
            c.strip()
            for c in re.split(r"(?:,|;)\s*(?=(?:ne)?premáva\b)", normalized_desc)
        ]
        for clause in clauses:
            low = clause.lower()
            dates = parse_slovak_date_list(clause, valid_from, valid_to)
            if low.startswith("premáva len ") or low.startswith("premáva iba "):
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


def _compact_osm_payload(
    payload: dict[str, Any],
    bbox: dict[str, float] = TRNAVA_MHD_BBOX,
) -> dict[str, Any]:
    return _common_compact_osm_payload(payload, bbox=bbox)


def fetch_osm_bundle(
    bbox: dict[str, float] = TRNAVA_MHD_BBOX,
    *,
    extra_feature_names: Sequence[str] = (),
    route_modes: Sequence[str] = ("bus",),
    overpass_urls: Sequence[str] = DEFAULT_OVERPASS_URLS,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """Fetch Trnava stops, bus route relations, and streets in one Overpass call."""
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
    stop_id_prefix: str = "tt_",
    city_prefixes: Sequence[str] = ("trnava",),
    stop_aliases: dict[str, str] | None = None,
    extra_feature_keys: dict[str, str] | None = None,
) -> dict[str, ResolvedStop]:
    """Deterministically resolve every Trnava PDF stop name to OSM coordinates."""
    return _common_resolve_stops_from_osm(
        stop_names,
        osm_payload,
        stop_id_prefix=stop_id_prefix,
        city_prefixes=city_prefixes,
        stop_aliases=OSM_STOP_ALIASES if stop_aliases is None else stop_aliases,
        extra_feature_keys=extra_feature_keys,
    )


def build_osm_shapes_for_trips(
    trips: Sequence[ParsedTrip],
    stops_by_name: dict[str, ResolvedStop],
    osm_payload: dict[str, Any],
    max_validator_stop_dist_m: float = 98.0,
    *,
    shape_prefix: str = "shp_tt_",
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


def generate_trnava_mhd_gtfs(
    output_zip_path: Path,
    *,
    source_paths: Sequence[Path] | None = None,
    source_dir: Path | None = None,
    source_url: str = DEFAULT_INDEX_URL,
    osm_cache_path: Path | None = DEFAULT_OSM_CACHE_PATH,
    refresh_osm_cache: bool = False,
) -> dict[str, Any]:
    """End-to-end deterministic build of `mhd_trnava_gtfs.zip`."""
    with tempfile.TemporaryDirectory(prefix="trnava_mhd_pdf_") as tmp_str:
        if source_paths is not None:
            local_pdfs = [Path(p) for p in source_paths]
        elif source_dir is not None:
            local_pdfs = sorted(
                p for p in Path(source_dir).glob("2071*.pdf")
                if not p.name.lower().endswith("_old.pdf")
            )
        else:
            logger.info("Fetching official ARRIVA Trnava index page %s", source_url)
            resp = requests.get(source_url, headers=browser_headers("text/html,*/*"), timeout=30)
            resp.raise_for_status()
            pdf_urls = discover_trnava_pdf_urls(resp.text, resp.url)
            if not pdf_urls:
                raise RuntimeError(f"No Trnava MHD PDF URLs discovered on {source_url}")
            tmp_dir = Path(tmp_str)
            local_pdfs = []
            for pdf_url in pdf_urls:
                fname = pdf_url.split("?", 1)[0].rsplit("/", 1)[-1]
                dest = tmp_dir / fname
                logger.info("Downloading official timetable PDF %s", pdf_url)
                download_pdf(pdf_url, dest)
                local_pdfs.append(dest)

        book, free_day_override_dates = parse_trnava_timetable_pdfs(local_pdfs)

    if osm_cache_path is not None and osm_cache_path.exists() and not refresh_osm_cache:
        logger.info("Loading cached OSM Overpass snapshot from %s", osm_cache_path)
        osm_payload = _read_osm_cache(osm_cache_path)
    else:
        try:
            osm_payload = fetch_osm_bundle(TRNAVA_MHD_BBOX)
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
    holidays = derive_slovak_public_holidays(book.valid_from, book.valid_to, book.legend_definitions)
    combo_to_service_id, calendar_rows, calendar_date_rows = build_gtfs_calendars(
        book,
        holidays=holidays,
        evaluator=lambda syms, vf, vt, leg, hols: evaluate_trnava_service_dates(
            syms, vf, vt, leg, hols, free_day_override_dates=free_day_override_dates
        ),
    )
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
                "route_id": f"MHD_TT_{r_short}",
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
        base_tid = f"MHD_TT_{trip.route_short_name}_{trip.trip_number}"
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
                "route_id": f"MHD_TT_{trip.route_short_name}",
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
        "shapes": len({r["shape_id"] for r in shape_rows}),
        "shape_points": len(shape_rows),
        "free_day_override_days": len(free_day_override_dates),
    }
    logger.info("Generated MHD Trnava GTFS: %s", json.dumps(summary))
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate deterministic GTFS ZIP for MHD Trnava from official PDFs + OSM."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("out/mhd_trnava_gtfs.zip"),
        help="Destination GTFS ZIP path",
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=None,
        help="Optional directory with local 2071XX.pdf files (fetches from official index if omitted)",
    )
    parser.add_argument(
        "--source-url",
        default=DEFAULT_INDEX_URL,
        help="Official ARRIVA Trnava timetable index URL",
    )
    parser.add_argument(
        "--osm-cache",
        type=Path,
        default=DEFAULT_OSM_CACHE_PATH,
        help="JSON/JSON.GZ cache path for Overpass API payload",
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

    summary = generate_trnava_mhd_gtfs(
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
