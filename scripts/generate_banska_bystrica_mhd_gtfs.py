#!/usr/bin/env python3
"""Deterministic PDF + OpenStreetMap -> GTFS generator for MHD Banská Bystrica.

Parses all 30 official active timetable PDFs published by SAD Zvolen / DPMBB at
`https://sadzv.sk/cestovne-poriadky/mestska-hromadna-doprava/mhd-banska-bystrica/`
in both vector formats:
  1. Trolleybuses 1–8 (`lV_0601101..108.pdf`, DPMBB, `route_type=11`)
  2. Buses 20–43, 80, 90, 97, 100 (`lV_0601100, 120..197.pdf`, SAD Zvolen `isybus`, `route_type=3`)

Resolves all stop coordinates and route geometries from OpenStreetMap via Overpass API
(supporting both `bus` and `trolleybus` route relations) and emits a deterministic,
spec-compliant GTFS ZIP package verifiable with MobilityData `gtfs-validator`.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import html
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
    ParsedStopTime,
    ParsedTimetableBook,
    ParsedTrip,
    ResolvedStop,
    _read_osm_cache,
    _write_osm_cache,
    browser_headers,
    build_calendar_rows_from_service_dates,
    derive_slovak_public_holidays,
    download_pdf,
    evaluate_service_dates,
    fix_spaced_carons,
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

DEFAULT_INDEX_URL = (
    "https://sadzv.sk/cestovne-poriadky/mestska-hromadna-doprava/mhd-banska-bystrica/"
)

BB_MHD_BBOX: dict[str, float] = {
    "min_lat": 48.680,
    "min_lon": 19.050,
    "max_lat": 48.800,
    "max_lon": 19.240,
}

# Active GVD 2026/2027 validity window for MHD Banská Bystrica.
ACTIVE_VALID_FROM = dt.date(2026, 12, 13)
ACTIVE_VALID_TO = dt.date(2027, 12, 11)

AGENCY_DPMBB_ID = "DPMBB"
AGENCY_SAD_ZV_ID = "SAD_ZVOLEN_MHD"

AGENCIES: tuple[dict[str, str], ...] = (
    {
        "agency_id": AGENCY_DPMBB_ID,
        "agency_name": "Dopravný podnik mesta Banská Bystrica, a. s.",
        "agency_url": "https://www.dpbb.sk",
        "agency_timezone": AGENCY_TIMEZONE,
        "agency_lang": AGENCY_LANG,
        "agency_phone": "+421 48 410 13 03",
    },
    {
        "agency_id": AGENCY_SAD_ZV_ID,
        "agency_name": "Slovenská autobusová doprava Zvolen, a. s.",
        "agency_url": "https://sadzv.sk",
        "agency_timezone": AGENCY_TIMEZONE,
        "agency_lang": AGENCY_LANG,
        "agency_phone": "+421 48 471 48 11",
    },
)

FEED_PUBLISHER_NAME = "Spojka Transit Data Pipeline (SAD Zvolen / DPMBB CP + OpenStreetMap)"
FEED_PUBLISHER_URL = DEFAULT_INDEX_URL
FEED_CONTACT_URL = "https://sadzv.sk/kontakty/"

_ACTIVE_PDF_URL_RE = re.compile(r"/cp/aktualne/mhd/lV_06011\d{2}\.pdf(?:\?|$)")
_EXTRA_PRESERVED_TOKENS: tuple[str, ...] = (
    "DPMBB",
    "ESC",
    "UMB",
    "SZU",
    "PV",
    "SR",
    "ZVT",
    "TESCO",
    "THK",
    "STK",
    "SAD",
    "RSC",
    "SVP",
    "PF",
    "MED",
    "ART",
    "BURGMAIER",
    "EUROPA",
    "SC",
)

# Normalized PDF stop name -> normalized OSM stop key.
OSM_STOP_ALIASES: dict[str, str] = {
    "jakub razc": "jakub razcestie",
    "kostiviarska zeleleznicna stanica": "kostiviarska zeleznicna stanica",
    "kremnicka krematorium": "krematorium",
    "kremnicka pri moste": "kremnicka twd",
    "mlynska otoc": "mlynska otocka",
    "namestie l stura kaufland": "nam l stura kaufland",
    "namestie stefana moysesa": "namestie stefana moyzesa",
    "prsianska cesta dolna": "prsianska cesta i",
    "rakytovce farma": "rakytovce rd",
    "regionalna sprava ciest": "rsc",
    "rudlova kapitana jarosa": "rudlova kpt jarosa",
    "salkova hronska": "salkova jednota",
    "senica obchod": "senica jednota",
    "skubin centrum": "skubin jednota",
    "svermova europa sc": "svermova esc",
    "tajovskeho sou": "tajovskeho skoly",
    "trieda hradca kralove": "thk",
    "trieda hradca kralove otocka": "thk otocka",
    "trieda hradca kralove razcestie": "thk razcestie",
    "urad priemyselneho vlastnictva": "urad pv sr",
    "zvolenska cesta pri moste": "zvolenska cesta tesco",
}

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# URL Discovery & Text Normalization
# ---------------------------------------------------------------------------


def discover_banska_bystrica_pdf_urls(
    html_text: str,
    base_url: str = DEFAULT_INDEX_URL,
) -> list[str]:
    """Extract only the 30 official active MHD Banská Bystrica timetable PDF URLs."""
    unescaped_html = html_text.replace("\\/", "/")
    hrefs = re.findall(r'href=["\']([^"\']+\.pdf[^"\']*)["\']', unescaped_html, flags=re.I)

    by_clean_path: dict[str, str] = {}
    for raw_href in hrefs:
        abs_url = urljoin(base_url, html.unescape(raw_href.strip()))
        if not _ACTIVE_PDF_URL_RE.search(abs_url):
            continue
        clean_path = abs_url.split("?", 1)[0]
        if clean_path not in by_clean_path:
            by_clean_path[clean_path] = abs_url

    return sorted(by_clean_path.values(), key=lambda u: u.split("?", 1)[0].rsplit("/", 1)[-1])


def _clean_bb_text(text: str) -> str:
    """Repair legacy separated carons and acutes emitted by SAD Zvolen `isybus` PDFs."""
    out = fix_spaced_carons(text)
    out = re.sub(
        r"([rlRL])\s*[´\u00b4]",
        lambda m: {"r": "ŕ", "R": "Ŕ", "l": "ĺ", "L": "Ĺ"}[m.group(1)],
        out,
    )
    return " ".join(out.split())


_CANONICAL_STOP_SYNONYMS: dict[str, str] = {
    "svermova europa sc": "svermova esc",
    "tajovskeho sou": "tajovskeho skoly",
    "urad priemyselneho vlastnictva": "urad pv sr",
}


def _canonicalize_stop_names(
    raw_trips: list[ParsedTrip],
) -> tuple[list[ParsedTrip], dict[str, str]]:
    """Unify stop-name variants that differ only by comma/case/spacing or operator synonym."""
    counts_by_norm: dict[str, collections.Counter[str]] = collections.defaultdict(
        collections.Counter
    )
    for t in raw_trips:
        for st in t.stop_times:
            nk = normalize_stop_name(st.stop_name)
            nk = _CANONICAL_STOP_SYNONYMS.get(nk, nk)
            counts_by_norm[nk][st.stop_name] += 1

    canonical_by_raw: dict[str, str] = {}
    for nk, counter in counts_by_norm.items():
        # Prefer variant with comma/space formatting (longer / has ', ' or '. '), tie-broken by frequency.
        best_name = max(
            counter.keys(),
            key=lambda s: (
                ", " in s,
                ". " in s,
                not s.isupper(),
                counter[s],
                len(s),
                s,
            ),
        )
        for raw_name in counter:
            canonical_by_raw[raw_name] = best_name

    updated_trips: list[ParsedTrip] = []
    for t in raw_trips:
        new_sts = tuple(
            ParsedStopTime(
                stop_name=canonical_by_raw[st.stop_name],
                arrival_min=st.arrival_min,
                departure_min=st.departure_min,
                is_request_stop=st.is_request_stop,
            )
            for st in t.stop_times
        )
        new_headsign = canonical_by_raw.get(t.headsign, t.headsign)
        updated_trips.append(
            ParsedTrip(
                route_short_name=t.route_short_name,
                trip_number=t.trip_number,
                direction_id=t.direction_id,
                calendar_symbols=t.calendar_symbols,
                wheelchair_accessible=t.wheelchair_accessible,
                stop_times=new_sts,
                headsign=new_headsign,
                route_type=t.route_type,
                agency_id=t.agency_id,
            )
        )
    return updated_trips, canonical_by_raw


def _parse_validity_window(joined_header: str, *, clamp_to_active: bool) -> tuple[dt.date, dt.date]:
    m_range = re.search(
        r"Plat[íi]\s+od\s*:?\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})\s+do\s+(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})",
        joined_header,
        flags=re.IGNORECASE,
    )
    if m_range:
        d1, m1, y1, d2, m2, y2 = (int(g) for g in m_range.groups())
        start_d, end_d = dt.date(y1, m1, d1), dt.date(y2, m2, d2)
        if clamp_to_active:
            start_d = max(start_d, ACTIVE_VALID_FROM)
            end_d = min(end_d, ACTIVE_VALID_TO)
        return start_d, end_d

    m_open = re.search(
        r"Plat[íi]\s+od\s*:?\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})",
        joined_header,
        flags=re.IGNORECASE,
    )
    if m_open:
        d1, m1, y1 = (int(g) for g in m_open.groups())
        parsed_start = dt.date(y1, m1, d1)
        start_d = max(parsed_start, ACTIVE_VALID_FROM) if clamp_to_active else parsed_start
        return start_d, ACTIVE_VALID_TO

    return ACTIVE_VALID_FROM, ACTIVE_VALID_TO


def _classify_legend_desc(desc: str) -> tuple[str, str | None]:
    """Classify a Slovak legend description into (`BASE_X`/`BASE_6`/`BASE_7`/`BASE_PLUS`/`MOD`/`NOTE`, normalized_text)."""
    cleaned = re.sub(r"^-\s*", "", _clean_bb_text(desc)).strip()
    low = cleaned.lower()

    if re.fullmatch(r"premáva\s+v\s+pracovn(?:ých\s+dňoch|é\s+dni)", low):
        return "BASE_X", None
    if re.fullmatch(r"premáva\s+v\s+sobotu", low):
        return "BASE_6", None
    if re.fullmatch(
        r"premáva\s+v\s+nedeľu\s+a\s+(?:v\s+)?štátom\s+uznan(?:é\s+sviatky|ý\s+deň\s+pracovného\s+pokoja)",
        low,
    ):
        return "BASE_PLUS", None
    if re.fullmatch(r"premáva\s+v\s+nedeľu", low):
        return "BASE_7", None

    if low.startswith(("premáva ", "nepremáva ")) and any(
        ch.isdigit() for ch in low
    ):
        if "len po zastávku" in low or "zo zastávky" in low:
            return "NOTE", None
        return "MOD", cleaned

    return "NOTE", None


# ---------------------------------------------------------------------------
# Format 1: Trolleybus PDF Parser (DPMBB lines 1-8, `lV_0601101..108.pdf`)
# ---------------------------------------------------------------------------


def _extract_trolleybus_spans(page: pymupdf.Page) -> list[tuple[float, float, float, float, str, float, str]]:
    spans: list[tuple[float, float, float, float, str, float, str]] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for sp in line.get("spans", []):
                txt = str(sp.get("text") or "").strip()
                if not txt:
                    continue
                x0, y0, x1, y1 = sp["bbox"]
                font = str(sp.get("font") or "").split("+")[-1]
                spans.append((float(y0), float(x0), float(x1), float(y1), font, round(float(sp.get("size") or 0.0), 1), txt))
    spans.sort()
    return spans


def _parse_trolleybus_pdf(
    pdf_path: Path,
    *,
    mod_registry: dict[str, str],
) -> tuple[str, str, dt.date, dt.date, list[ParsedTrip]]:
    doc = pymupdf.open(pdf_path)
    all_pages = [_extract_trolleybus_spans(page) for page in doc]
    if not all_pages:
        raise ValueError(f"{pdf_path.name}: empty PDF")

    p1 = all_pages[0]
    title_spans = [s for s in p1 if s[0] < 45.0 and s[5] >= 12.0]
    if not title_spans:
        raise ValueError(f"{pdf_path.name}: missing route title")
    title_text = _clean_bb_text(title_spans[0][6])
    m_title = re.match(r"^(\d+[A-Za-z]?)\s+(.+)$", title_text)
    if not m_title:
        raise ValueError(f"{pdf_path.name}: unexpected title {title_text!r}")
    route_short = m_title.group(1)
    route_long = format_slovak_route_title(
        m_title.group(2),
        extra_preserved_tokens=_EXTRA_PRESERVED_TOKENS,
    )

    header_str = " ".join(_clean_bb_text(s[6]) for s in p1 if s[0] < 45.0)
    valid_from, valid_to = _parse_validity_window(header_str, clamp_to_active=True)

    # Resolve legend definitions dynamically per PDF by (font, symbol_text).
    # Each PDF can assign different font IDs (F4, F5, F8, ...) for symbols.
    sym_map: dict[tuple[str, str], tuple[str, str | None]] = {}
    for spans in all_pages:
        for y0, x0, x1, y1, font, sz, txt in spans:
            if not txt.startswith("- "):
                continue
            kind, norm_desc = _classify_legend_desc(txt)
            if kind == "NOTE":
                continue
            left_cands = [
                s
                for s in spans
                if abs(s[0] - y0) <= 3.0
                and (x0 - 25.0) <= s[1] < x0
                and s[2] <= x0 + 2.5
                and s[6] != txt
            ]
            if not left_cands:
                continue
            sym_span = max(left_cands, key=lambda s: s[2])
            sym_key = (sym_span[4], sym_span[6])
            if kind == "MOD" and norm_desc:
                mod_id = f"MOD_BB_{hashlib.sha1(norm_desc.encode('utf-8')).hexdigest()[:8]}"
                mod_registry[mod_id] = norm_desc
                sym_map[sym_key] = ("MOD", mod_id)
            else:
                sym_map[sym_key] = (kind, None)

    trips: list[ParsedTrip] = []
    seen_dedup: set[tuple[Any, ...]] = set()
    in_opposite_dir = False

    for pno, spans in enumerate(all_pages, 1):
        tc_rows = sorted([s for s in spans if s[6] == "Tč"], key=lambda s: s[0])
        for t_idx, tc in enumerate(tc_rows):
            tc_y = tc[0]
            y_end = tc_rows[t_idx + 1][0] - 5.0 if t_idx + 1 < len(tc_rows) else 545.0

            # Check section header immediately above this Tč row
            hdrs_above = [
                s
                for s in spans
                if (tc_y - 22.0) <= s[0] < tc_y
                and s[1] < 150.0
                and ("opačný smer" in s[6].lower() or "pokračovanie" in s[6].lower())
            ]
            if hdrs_above:
                nearest_hdr = max(hdrs_above, key=lambda s: s[0])[6].lower()
                in_opposite_dir = "opačný smer" in nearest_hdr

            direction_id = 1 if in_opposite_dir else 0

            # Trip columns on tc_y row
            trip_cols = sorted(
                [s for s in spans if abs(s[0] - tc_y) <= 3.0 and s[1] > 170.0 and s[6].isdigit()],
                key=lambda s: s[1],
            )
            if not trip_cols:
                raise ValueError(f"{pdf_path.name} P{pno}: table at y={tc_y:.1f} has no trip columns")

            # Find all stop rows by y-coordinate of time/dot cells
            cell_ys = sorted(
                {
                    round(s[0], 1)
                    for s in spans
                    if tc_y + 15.0 < s[0] < y_end
                    and s[1] > 175.0
                    and (re.match(r"^\d{2}\.\d{2}$", s[6]) or s[6] == "...")
                }
            )
            stop_ys: list[float] = []
            for cy in cell_ys:
                if not stop_ys or cy - stop_ys[-1] > 3.5:
                    stop_ys.append(cy)
            if not stop_ys:
                raise ValueError(f"{pdf_path.name} P{pno}: table at y={tc_y:.1f} has no stop rows")

            first_stop_y = stop_ys[0]

            stop_rows: list[tuple[float, str]] = []
            for ry in stop_ys:
                left_spans = sorted(
                    [s for s in spans if abs(s[0] - ry) <= 3.5 and 25.0 <= s[1] <= 185.0],
                    key=lambda s: s[1],
                )
                parts: list[str] = []
                for s in left_spans:
                    txt = s[6]
                    if s[1] < 54.0 and txt.isdigit():
                        continue
                    if s[1] < 67.0 and txt in ("od", "pr"):
                        continue
                    txt_clean = re.sub(r"\.{2,}.*$", "", txt).strip()
                    if txt_clean:
                        parts.append(txt_clean)
                sname = _clean_bb_text(" ".join(parts))
                if not sname:
                    raise ValueError(f"{pdf_path.name} P{pno}: empty stop name at y={ry:.1f}")
                stop_rows.append((ry, sname))

            sym_band = [
                s
                for s in spans
                if (tc_y + 4.0) <= s[0] < (first_stop_y - 2.0) and s[1] > 170.0
            ]

            for col in trip_cols:
                t_no = col[6]
                col_xc = 0.5 * (col[1] + col[2])
                col_syms = [
                    s
                    for s in sym_band
                    if abs(0.5 * (s[1] + s[2]) - col_xc) <= 10.5
                ]

                base_tokens: list[str] = []
                mod_tokens: list[str] = []
                for s in col_syms:
                    s_font, s_txt = s[4], s[6]
                    resolved_entry = sym_map.get((s_font, s_txt))
                    if resolved_entry is not None:
                        entries = [resolved_entry]
                    elif len(s_txt) > 1 and all((s_font, ch) in sym_map for ch in s_txt):
                        entries = [sym_map[(s_font, ch)] for ch in s_txt]
                    else:
                        # Non-calendar note or platform indicator (`1`, `2`, `K`, `P`, `Z`, `T`, `M`, `N`, `V`)
                        continue

                    for kind, mod_id in entries:
                        if kind == "BASE_X":
                            base_tokens.append("X")
                        elif kind == "BASE_6":
                            base_tokens.append("6")
                        elif kind == "BASE_7":
                            base_tokens.append("7")
                        elif kind == "BASE_PLUS":
                            base_tokens.append("+")
                        elif kind == "MOD" and mod_id:
                            mod_tokens.append(mod_id)

                if not base_tokens:
                    # Trolleybus rule: "Spoje, u ktorých nie je uvedené denné obmedzenie platnosti, premávajú denne."
                    # Unless a "premáva len ..." modifier restricts it exclusively.
                    has_exclusive_only = any(
                        mod_registry[m].lower().startswith(("premáva len ", "premáva iba "))
                        for m in mod_tokens
                    )
                    if not has_exclusive_only:
                        base_tokens = ["1", "2", "3", "4", "5", "6", "7"]

                cal_syms = tuple(sorted(set(base_tokens)) + sorted(set(mod_tokens)))
                if not cal_syms:
                    raise ValueError(f"{pdf_path.name} P{pno} trip {t_no}: no calendar symbols")

                merged_stops: list[ParsedStopTime] = []
                for ry, sname in stop_rows:
                    cell_spans = [
                        s
                        for s in spans
                        if abs(s[0] - ry) <= 3.5
                        and abs(0.5 * (s[1] + s[2]) - col_xc) <= 10.5
                    ]
                    time_txt = None
                    for cs in cell_spans:
                        m_t = re.search(r"(\d{2})\.(\d{2})", cs[6])
                        if m_t:
                            time_txt = (int(m_t.group(1)), int(m_t.group(2)))
                            break
                    if time_txt is None:
                        continue
                    hh, mm = time_txt
                    if not (0 <= hh < 24 and 0 <= mm < 60):
                        raise ValueError(
                            f"{pdf_path.name} P{pno} trip {t_no}: invalid time {hh:02d}.{mm:02d}"
                        )
                    total_min = hh * 60 + mm
                    if merged_stops and merged_stops[-1].stop_name == sname:
                        merged_stops[-1].departure_min = total_min
                    else:
                        merged_stops.append(
                            ParsedStopTime(
                                stop_name=sname,
                                arrival_min=total_min,
                                departure_min=total_min,
                                is_request_stop=False,
                            )
                        )

                if len(merged_stops) < 2:
                    raise ValueError(
                        f"{pdf_path.name} P{pno} trip {t_no}: fewer than 2 stops ({len(merged_stops)})"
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
                                f"{pdf_path.name} P{pno} trip {t_no}: departure < arrival"
                            )
                    pst.departure_min = dep
                    prev_t = dep

                dedup_key = (
                    route_short,
                    t_no,
                    direction_id,
                    cal_syms,
                    tuple((s.stop_name, s.arrival_min, s.departure_min) for s in merged_stops),
                )
                if dedup_key in seen_dedup:
                    continue
                seen_dedup.add(dedup_key)

                trips.append(
                    ParsedTrip(
                        route_short_name=route_short,
                        trip_number=t_no,
                        direction_id=direction_id,
                        calendar_symbols=cal_syms,
                        wheelchair_accessible=0,
                        stop_times=tuple(merged_stops),
                        headsign=merged_stops[-1].stop_name,
                        route_type=11,
                        agency_id=AGENCY_DPMBB_ID,
                    )
                )

    return route_short, route_long, valid_from, valid_to, trips


# ---------------------------------------------------------------------------
# Format 2: Bus PDF Parser (SAD Zvolen `isybus` rotated matrix, `route_type=3`)
# ---------------------------------------------------------------------------


def _extract_isybus_spans(
    page: pymupdf.Page,
) -> tuple[list[tuple[float, float, float, float, str, float, str]], list[tuple[float, float, float]]]:
    """Extract landscape-normalized `(vy0, vx0, vx1, vy1, font, size, text)` spans and small vector icons."""
    H = float(page.rect.height)
    spans: list[tuple[float, float, float, float, str, float, str]] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for sp in line.get("spans", []):
                txt = str(sp.get("text") or "").strip()
                if not txt:
                    continue
                x0, y0, x1, y1 = sp["bbox"]
                vy0, vy1 = H - float(x1), H - float(x0)
                vx0, vx1 = float(y0), float(y1)
                font = str(sp.get("font") or "").split("+")[-1]
                spans.append((vy0, vx0, vx1, vy1, font, round(float(sp.get("size") or 0.0), 1), txt))
    spans.sort()

    # Detect small vector drawings (wheelchair icon strokes in trip headers)
    small_icons: list[tuple[float, float, float]] = []
    for drw in page.get_drawings():
        if len(drw.get("items", [])) < 3:
            continue
        r = drw["rect"]
        vy0, vy1 = H - float(r.x1), H - float(r.x0)
        vx0, vx1 = float(r.y0), float(r.y1)
        if (vx1 - vx0) <= 12.0 and (vy1 - vy0) <= 12.0:
            small_icons.append((0.5 * (vy0 + vy1), 0.5 * (vx0 + vx1), vy0))

    return spans, small_icons


def _parse_isybus_bus_pdf(
    pdf_path: Path,
    *,
    mod_registry: dict[str, str],
) -> tuple[str, str, dt.date, dt.date, list[ParsedTrip]]:
    doc = pymupdf.open(pdf_path)
    pages_data = [_extract_isybus_spans(page) for page in doc]
    if not pages_data:
        raise ValueError(f"{pdf_path.name}: empty PDF")

    p1_spans, _ = pages_data[0]
    title_spans = sorted([s for s in p1_spans if s[5] >= 13.0 and s[0] < 80.0], key=lambda s: s[0])
    if not title_spans:
        raise ValueError(f"{pdf_path.name}: missing route title")
    joined_title = _clean_bb_text(" ".join(s[6] for s in title_spans))
    m_title = re.match(r"^(\d+[A-Za-z]?)\s+(.+)$", joined_title)
    if not m_title:
        raise ValueError(f"{pdf_path.name}: unexpected title {joined_title!r}")
    route_short = m_title.group(1)
    route_long = format_slovak_route_title(
        m_title.group(2),
        extra_preserved_tokens=_EXTRA_PRESERVED_TOKENS,
    )

    header_str = " ".join(_clean_bb_text(s[6]) for s in p1_spans if s[0] < 95.0)
    valid_from, valid_to = _parse_validity_window(header_str, clamp_to_active=True)

    # Extract legend symbol -> calendar action across all pages of this PDF
    sym_map: dict[tuple[str, str], tuple[str, str | None]] = {}
    for spans, _ in pages_data:
        for vy0, vx0, vx1, vy1, font, sz, txt in spans:
            kind, norm_desc = _classify_legend_desc(txt)
            if kind == "NOTE":
                continue
            left_cands = [
                s
                for s in spans
                if abs(s[0] - vy0) <= 4.5
                and (vx0 - 40.0) <= s[1] < vx0
                and s[2] <= vx0 + 2.0
                and s[6] != txt
            ]
            if not left_cands:
                continue
            sym_span = max(left_cands, key=lambda s: s[2])
            sym_key = (sym_span[4], sym_span[6])
            if kind == "MOD" and norm_desc:
                mod_id = f"MOD_BB_{hashlib.sha1(norm_desc.encode('utf-8')).hexdigest()[:8]}"
                mod_registry[mod_id] = norm_desc
                sym_map[sym_key] = ("MOD", mod_id)
            else:
                sym_map[sym_key] = (kind, None)

    trips: list[ParsedTrip] = []
    seen_dedup: set[tuple[Any, ...]] = set()
    in_opposite_dir = False

    def _parse_trip_column(
        *,
        col_xc: float,
        t_no: str,
        direction_id: int,
        stop_rows: Sequence[tuple[float, str]],
        sym_band_spans: Sequence[tuple[float, float, float, float, str, float, str]],
        cell_band_spans: Sequence[tuple[float, float, float, float, str, float, str]],
        small_icons: Sequence[tuple[float, float, float]],
        sym_vy_min: float,
        sym_vy_max: float,
        pno: int,
    ) -> None:
        # Collect calendar symbols in this column's symbol band
        col_syms = [
            s
            for s in sym_band_spans
            if abs(0.5 * (s[1] + s[2]) - col_xc) <= 9.0
        ]
        base_tokens: list[str] = []
        mod_tokens: list[str] = []
        for s in col_syms:
            # Ignore `〈` divergent-route visual marker and non-calendar markers
            if s[4] == "Symbol" and s[6] == "〈":
                continue
            entry = sym_map.get((s[4], s[6]))
            if entry is None:
                continue
            kind, mod_id = entry
            if kind == "BASE_X":
                base_tokens.append("X")
            elif kind == "BASE_6":
                base_tokens.append("6")
            elif kind == "BASE_7":
                base_tokens.append("7")
            elif kind == "BASE_PLUS":
                base_tokens.append("+")
            elif kind == "MOD" and mod_id:
                mod_tokens.append(mod_id)

        if not base_tokens:
            has_exclusive_only = any(
                mod_registry[m].lower().startswith(("premáva len ", "premáva iba "))
                for m in mod_tokens
            )
            if not has_exclusive_only:
                # In SAD Zvolen timetables, trips without a weekday/weekend symbol run daily.
                base_tokens = ["1", "2", "3", "4", "5", "6", "7"]

        cal_syms = tuple(sorted(set(base_tokens)) + sorted(set(mod_tokens)))

        # Wheelchair icon check (vector drawing in header band, excluding Type3 \x01)
        wc = (
            1
            if any(
                sym_vy_min <= ic[0] <= sym_vy_max and abs(ic[1] - col_xc) <= 9.0
                for ic in small_icons
            )
            else 0
        )

        ordered_stops = stop_rows if direction_id == 0 or not _is_center_split else list(reversed(stop_rows))

        merged_stops: list[ParsedStopTime] = []
        for row_vy, sname in ordered_stops:
            cell_spans = [
                s
                for s in cell_band_spans
                if abs(s[0] - row_vy) <= 3.5 and (col_xc - 9.5) <= 0.5 * (s[1] + s[2]) <= (col_xc + 9.5)
            ]
            # Symbol `\uf8f4` () means passes without stopping -> skip stop row
            if any(s[4] == "Symbol" and s[6] == "\uf8f4" for s in cell_spans):
                continue
            digit_spans = sorted(
                [s for s in cell_spans if s[4].startswith("Helvetica") and s[6].isdigit()],
                key=lambda s: s[1],
            )
            if len(digit_spans) < 2:
                continue
            hh_str = digit_spans[0][6]
            mm_str = digit_spans[1][6]
            if not (1 <= len(hh_str) <= 2 and len(mm_str) == 2):
                continue
            hh, mm = int(hh_str), int(mm_str)
            if not (0 <= hh < 24 and 0 <= mm < 60):
                raise ValueError(f"{pdf_path.name} P{pno} trip {t_no}: invalid time {hh:02d}:{mm:02d}")
            total_min = hh * 60 + mm
            if merged_stops and merged_stops[-1].stop_name == sname:
                merged_stops[-1].departure_min = total_min
            else:
                merged_stops.append(
                    ParsedStopTime(
                        stop_name=sname,
                        arrival_min=total_min,
                        departure_min=total_min,
                        is_request_stop=False,
                    )
                )

        if len(merged_stops) < 2:
            raise ValueError(
                f"{pdf_path.name} P{pno} trip {t_no} dir={direction_id}: fewer than 2 stops ({len(merged_stops)})"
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
                    raise ValueError(f"{pdf_path.name} P{pno} trip {t_no}: departure < arrival")
            pst.departure_min = dep
            prev_t = dep

        dedup_key = (
            route_short,
            t_no,
            direction_id,
            cal_syms,
            tuple((s.stop_name, s.arrival_min, s.departure_min) for s in merged_stops),
        )
        if dedup_key in seen_dedup:
            return
        seen_dedup.add(dedup_key)

        trips.append(
            ParsedTrip(
                route_short_name=route_short,
                trip_number=t_no,
                direction_id=direction_id,
                calendar_symbols=cal_syms,
                wheelchair_accessible=wc,
                stop_times=tuple(merged_stops),
                headsign=merged_stops[-1].stop_name,
                route_type=3,
                agency_id=AGENCY_SAD_ZV_ID,
            )
        )

    for pno, (spans, small_icons) in enumerate(pages_data, 1):
        tc_rows = sorted([s for s in spans if s[6] == "Tcˇ"], key=lambda s: s[0])
        for t_idx, tc in enumerate(tc_rows):
            tc_vy, tc_vx = tc[0], tc[1]
            y_end = tc_rows[t_idx + 1][0] - 8.0 if t_idx + 1 < len(tc_rows) else 585.0

            hdrs_above = [
                s
                for s in spans
                if (tc_vy - 18.0) <= s[0] < tc_vy
                and s[1] < 100.0
                and ("opacˇný smer" in s[6].lower() or "pokracˇovanie" in s[6].lower())
            ]
            if hdrs_above:
                nearest_hdr = max(hdrs_above, key=lambda s: s[0])[6].lower()
                in_opposite_dir = "opacˇný smer" in nearest_hdr

            trip_num_spans = sorted(
                [
                    s
                    for s in spans
                    if abs(s[0] - tc_vy) <= 5.0 and s[6].isdigit() and s[5] < 7.0
                ],
                key=lambda s: s[1],
            )
            if not trip_num_spans:
                raise ValueError(f"{pdf_path.name} P{pno}: table at vy={tc_vy:.1f} has no trip columns")

            left_trip_cols = [s for s in trip_num_spans if s[1] < tc_vx]
            right_trip_cols = [s for s in trip_num_spans if s[1] > tc_vx + 15.0]
            _is_center_split = bool(left_trip_cols)

            # Determine upper bound for stop-name spans (never encroach on right_trip_cols)
            name_vx_max = (
                min(s[1] for s in right_trip_cols) - 12.0
                if right_trip_cols
                else tc_vx + 165.0
            )
            name_vx_max = min(name_vx_max, tc_vx + 190.0)

            snums = sorted(
                [
                    s
                    for s in spans
                    if tc_vy + 10.0 < s[0] < y_end
                    and abs(s[1] - tc_vx) <= 8.0
                    and s[6].isdigit()
                    and s[5] > 7.0
                ],
                key=lambda s: s[0],
            )
            stop_rows: list[tuple[float, str]] = []
            prev_vy: float | None = None
            for sn in snums:
                if prev_vy is not None and sn[0] - prev_vy > 18.0:
                    break
                prev_vy = sn[0]
                row_vy = sn[0]
                name_spans = sorted(
                    [
                        s
                        for s in spans
                        if abs(s[0] - row_vy) <= 3.5
                        and (tc_vx + 18.0) <= s[1] < name_vx_max
                        and not s[4].startswith("Type3")
                        and s[4] != "Symbol"
                    ],
                    key=lambda s: s[1],
                )
                raw = " ".join(s[6] for s in name_spans)
                # Strip trailing dot leaders and non-stop `WC` amenity annotations
                clean = re.sub(r"(?:\.\s*){2,}.*$", "", raw).strip()
                clean = re.sub(r"\s*\.\s*$", "", clean).strip()
                clean = re.sub(r"\s+WC\b.*$", "", clean).strip()
                clean = _clean_bb_text(clean)
                if clean == "WC":
                    # In lV_0601120.pdf, Stop #2 (`Autobusová stanica`) only prints `[train] WC ...`
                    if "autobusová stanica" in route_long.lower():
                        clean = "Autobusová stanica"
                    else:
                        continue
                if not clean:
                    continue
                stop_rows.append((row_vy, clean))

            if not stop_rows:
                raise ValueError(f"{pdf_path.name} P{pno}: table at vy={tc_vy:.1f} has no stop rows")

            first_stop_vy = stop_rows[0][0]
            last_stop_vy = stop_rows[-1][0]
            sym_vy_min = tc_vy + 3.0
            sym_vy_max = first_stop_vy - 1.5

            sym_band = [
                s for s in spans if sym_vy_min <= s[0] <= sym_vy_max
            ]
            cell_band = [
                s
                for s in spans
                if (first_stop_vy - 4.0) <= s[0] <= (last_stop_vy + 5.0)
            ]

            if _is_center_split:
                for col in left_trip_cols:
                    _parse_trip_column(
                        col_xc=0.5 * (col[1] + col[2]),
                        t_no=col[6],
                        direction_id=0,
                        stop_rows=stop_rows,
                        sym_band_spans=sym_band,
                        cell_band_spans=cell_band,
                        small_icons=small_icons,
                        sym_vy_min=sym_vy_min,
                        sym_vy_max=sym_vy_max,
                        pno=pno,
                    )
                for col in right_trip_cols:
                    _parse_trip_column(
                        col_xc=0.5 * (col[1] + col[2]),
                        t_no=col[6],
                        direction_id=1,
                        stop_rows=stop_rows,
                        sym_band_spans=sym_band,
                        cell_band_spans=cell_band,
                        small_icons=small_icons,
                        sym_vy_min=sym_vy_min,
                        sym_vy_max=sym_vy_max,
                        pno=pno,
                    )
            else:
                dir_id = 1 if in_opposite_dir else 0
                for col in right_trip_cols:
                    _parse_trip_column(
                        col_xc=0.5 * (col[1] + col[2]),
                        t_no=col[6],
                        direction_id=dir_id,
                        stop_rows=stop_rows,
                        sym_band_spans=sym_band,
                        cell_band_spans=cell_band,
                        small_icons=small_icons,
                        sym_vy_min=sym_vy_min,
                        sym_vy_max=sym_vy_max,
                        pno=pno,
                    )

    return route_short, route_long, valid_from, valid_to, trips


# ---------------------------------------------------------------------------
# Combined Book Parser & OSM Helpers
# ---------------------------------------------------------------------------


def parse_banska_bystrica_pdfs(
    pdf_paths: Sequence[Path],
) -> tuple[ParsedTimetableBook, dict[str, int], dict[str, str]]:
    """Parse all 30 official MHD Banská Bystrica PDFs into one unified `ParsedTimetableBook`."""
    if not pdf_paths:
        raise ValueError("No Banská Bystrica PDF files provided")

    sorted_paths = sorted((Path(p) for p in pdf_paths), key=lambda p: p.name)
    hasher = hashlib.sha256()
    for p in sorted_paths:
        hasher.update(p.read_bytes())
    combined_sha256 = hasher.hexdigest()

    routes: dict[str, str] = {}
    route_types: dict[str, int] = {}
    route_agencies: dict[str, str] = {}
    mod_registry: dict[str, str] = {}
    all_trips: list[ParsedTrip] = []
    valid_froms: list[dt.date] = []
    valid_tos: list[dt.date] = []

    for pdf_path in sorted_paths:
        m_num = re.search(r"lV_0601(\d{3})", pdf_path.name)
        line_code = int(m_num.group(1)) if m_num else -1
        is_trolley = 101 <= line_code <= 108

        if is_trolley:
            r_short, r_long, vf, vt, trips = _parse_trolleybus_pdf(
                pdf_path, mod_registry=mod_registry
            )
            r_type = 11
            ag_id = AGENCY_DPMBB_ID
        else:
            r_short, r_long, vf, vt, trips = _parse_isybus_bus_pdf(
                pdf_path, mod_registry=mod_registry
            )
            r_type = 3
            ag_id = AGENCY_SAD_ZV_ID

        routes[r_short] = r_long
        route_types[r_short] = r_type
        route_agencies[r_short] = ag_id
        valid_froms.append(vf)
        valid_tos.append(vt)
        all_trips.extend(trips)

    canonical_trips, _ = _canonicalize_stop_names(all_trips)
    stop_names = tuple(
        sorted({st.stop_name for t in canonical_trips for st in t.stop_times})
    )

    book = ParsedTimetableBook(
        valid_from=max(valid_froms) if valid_froms else ACTIVE_VALID_FROM,
        valid_to=min(valid_tos) if valid_tos else ACTIVE_VALID_TO,
        pdf_sha256=combined_sha256,
        routes=routes,
        legend_definitions=mod_registry,
        route_wheelchair_all={},
        route_wheelchair_trips={},
        trips=canonical_trips,
        stop_names=stop_names,
    )
    return book, route_types, route_agencies


def _compact_osm_payload(
    payload: dict[str, Any],
    bbox: dict[str, float] = BB_MHD_BBOX,
) -> dict[str, Any]:
    return _common_compact_osm_payload(payload, bbox=bbox)


def fetch_osm_bundle(
    bbox: dict[str, float] = BB_MHD_BBOX,
    *,
    route_modes: Sequence[str] = ("bus", "trolleybus"),
    overpass_urls: Sequence[str] = DEFAULT_OVERPASS_URLS,
    timeout_sec: float = 60.0,
) -> dict[str, Any]:
    """Fetch stops, bus+trolleybus route relations, and streets for Banská Bystrica."""
    # Southern Rakytovce stops (`48.673973`, `48.677448`) sit 0.006 deg south of `48.680`.
    query_bbox = dict(bbox)
    query_bbox["min_lat"] = min(float(bbox["min_lat"]), 48.670)
    payload = _common_fetch_osm_bundle(
        query_bbox,
        route_modes=route_modes,
        overpass_urls=overpass_urls,
        timeout_sec=timeout_sec,
    )
    return _compact_osm_payload(payload, bbox=bbox)


def resolve_stops_from_osm(
    stop_names: Sequence[str],
    osm_payload: dict[str, Any],
    *,
    stop_id_prefix: str = "bb_",
    city_prefixes: Sequence[str] = ("banska bystrica",),
    stop_aliases: dict[str, str] | None = None,
) -> dict[str, ResolvedStop]:
    return _common_resolve_stops_from_osm(
        stop_names,
        osm_payload,
        stop_id_prefix=stop_id_prefix,
        city_prefixes=city_prefixes,
        stop_aliases=OSM_STOP_ALIASES if stop_aliases is None else stop_aliases,
    )


def build_osm_shapes_for_trips(
    trips: Sequence[ParsedTrip],
    stops_by_name: dict[str, ResolvedStop],
    osm_payload: dict[str, Any],
    *,
    shape_prefix: str = "shp_bb_",
    route_types: dict[str, int] | None = None,
    max_validator_stop_dist_m: float = 98.0,
) -> tuple[dict[int, str], list[dict[str, Any]]]:
    return _common_build_osm_shapes_for_trips(
        trips,
        stops_by_name,
        osm_payload,
        shape_prefix=shape_prefix,
        route_types=route_types,
        max_validator_stop_dist_m=max_validator_stop_dist_m,
    )


def _evaluate_bb_service_dates(
    symbols: tuple[str, ...],
    valid_from: dt.date,
    valid_to: dt.date,
    legend_defs: dict[str, str],
    holidays: set[dt.date],
) -> set[dt.date]:
    return evaluate_service_dates(symbols, valid_from, valid_to, legend_defs, holidays)


def _build_bb_calendars(
    book: ParsedTimetableBook,
) -> tuple[dict[tuple[str, ...], str], list[dict[str, Any]], list[dict[str, Any]]]:
    holidays = derive_slovak_public_holidays(
        book.valid_from, book.valid_to, book.legend_definitions
    )
    unique_combos = sorted({t.calendar_symbols for t in book.trips})
    combo_to_service_id: dict[tuple[str, ...], str] = {}
    service_dates_by_id: dict[str, set[dt.date]] = {}

    for idx, combo in enumerate(unique_combos, 1):
        tag_parts = [
            "plus" if s == "+" else re.sub(r"[^A-Za-z0-9]+", "", s)
            for s in combo
        ]
        service_id = f"SVC_BB_{idx:02d}_{'_'.join(tag_parts)}"
        combo_to_service_id[combo] = service_id
        active_dates = _evaluate_bb_service_dates(
            combo, book.valid_from, book.valid_to, book.legend_definitions, holidays
        )
        if not active_dates:
            raise ValueError(f"Banská Bystrica calendar combo {combo!r} evaluated to 0 active dates!")
        service_dates_by_id[service_id] = active_dates

    cal_rows, cal_date_rows = build_calendar_rows_from_service_dates(
        service_dates_by_id, book.valid_from, book.valid_to
    )
    return combo_to_service_id, cal_rows, cal_date_rows


# ---------------------------------------------------------------------------
# End-to-End GTFS Generator & CLI
# ---------------------------------------------------------------------------


def _route_sort_key(route_short: str) -> tuple[int, str]:
    m = re.match(r"^(\d+)(.*)$", route_short)
    if m:
        return (int(m.group(1)), m.group(2))
    return (9999, route_short)


def generate_banska_bystrica_mhd_gtfs(
    output_zip_path: Path,
    *,
    source_paths: Sequence[Path] | None = None,
    source_dir: Path | None = None,
    source_url: str = DEFAULT_INDEX_URL,
    osm_cache_path: Path | None = None,
    refresh_osm_cache: bool = False,
) -> dict[str, Any]:
    """End-to-end deterministic build of `mhd_banska_bystrica_gtfs.zip`."""
    with tempfile.TemporaryDirectory(prefix="bb_mhd_pdfs_") as tmp_str:
        tmp_dir = Path(tmp_str)
        if source_paths is not None:
            local_pdfs = [Path(p) for p in source_paths]
        elif source_dir is not None:
            local_pdfs = sorted(Path(source_dir).glob("lV_06011*.pdf"))
        else:
            logger.info("Fetching MHD Banská Bystrica index page %s", source_url)
            resp = requests.get(
                source_url,
                headers=browser_headers("text/html,*/*"),
                timeout=30,
            )
            resp.raise_for_status()
            pdf_urls = discover_banska_bystrica_pdf_urls(resp.text, base_url=source_url)
            if len(pdf_urls) < 25:
                raise RuntimeError(
                    f"Expected ~30 BB MHD PDFs on {source_url}, discovered only {len(pdf_urls)}"
                )
            local_pdfs = []
            for p_url in pdf_urls:
                fname = p_url.split("?", 1)[0].rsplit("/", 1)[-1]
                dest = tmp_dir / fname
                download_pdf(p_url, dest)
                local_pdfs.append(dest)

        book, route_types, route_agencies = parse_banska_bystrica_pdfs(local_pdfs)

    if osm_cache_path is not None and osm_cache_path.exists() and not refresh_osm_cache:
        logger.info("Loading cached OSM Overpass snapshot from %s", osm_cache_path)
        osm_payload = _read_osm_cache(osm_cache_path)
    else:
        try:
            osm_payload = fetch_osm_bundle(BB_MHD_BBOX)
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
    combo_to_service_id, calendar_rows, calendar_date_rows = _build_bb_calendars(book)
    trip_shapes, shape_rows = build_osm_shapes_for_trips(
        book.trips,
        stops_by_name,
        osm_payload,
        route_types=route_types,
    )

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
    sorted_route_shorts = sorted(book.routes.keys(), key=_route_sort_key)
    for idx, r_short in enumerate(sorted_route_shorts, 1):
        r_long = book.routes[r_short]
        r_type = route_types[r_short]
        r_color, r_text_color = route_visual_style(r_short, route_type=r_type)
        route_rows.append(
            {
                "route_id": f"MHD_BB_{r_short}",
                "agency_id": route_agencies[r_short],
                "route_short_name": r_short,
                "route_long_name": r_long,
                "route_type": r_type,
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
        base_tid = f"MHD_BB_{trip.route_short_name}_{trip.trip_number}"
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
                "route_id": f"MHD_BB_{trip.route_short_name}",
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
    seen_stop_ids: set[str] = set()
    for sname in sorted(stops_by_name, key=lambda n: stops_by_name[n].stop_id):
        st = stops_by_name[sname]
        if st.stop_id not in referenced_stop_ids or st.stop_id in seen_stop_ids:
            continue
        seen_stop_ids.add(st.stop_id)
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
            list(AGENCIES),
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
        "pdfs": len(local_pdfs),
        "routes": len(route_rows),
        "stops": len(stop_rows),
        "services": len(combo_to_service_id),
        "calendar_rows": len(calendar_rows),
        "calendar_exceptions": len(calendar_date_rows),
        "trips": len(trip_rows),
        "stop_times": len(stop_time_rows),
        "trips_with_osm_shapes": len(trip_shapes),
        "shape_points": len(shape_rows),
        "unique_shapes": len({r["shape_id"] for r in shape_rows}),
    }
    logger.info("Generated MHD Banská Bystrica GTFS: %s", json.dumps(summary))
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate deterministic GTFS ZIP for MHD Banská Bystrica from official PDFs + OSM."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("out/mhd_banska_bystrica_gtfs.zip"),
        help="Destination GTFS ZIP path",
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=None,
        help="Optional local directory containing lV_06011*.pdf files",
    )
    parser.add_argument(
        "--source-url",
        default=DEFAULT_INDEX_URL,
        help="Official SAD Zvolen MHD Banská Bystrica index URL",
    )
    parser.add_argument(
        "--osm-cache",
        type=Path,
        default=None,
        help="Optional JSON/JSON.GZ cache path for Overpass API payload",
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

    summary = generate_banska_bystrica_mhd_gtfs(
        output_zip_path=args.output,
        source_dir=args.source_dir,
        source_url=args.source_url,
        osm_cache_path=args.osm_cache,
        refresh_osm_cache=args.refresh_osm_cache,
    )

    if args.validator_jar is not None:
        rep_dir = args.validator_output or (args.output.parent / "validator_report_bb")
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
