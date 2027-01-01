#!/usr/bin/env python3
"""Deterministic PDF + OpenStreetMap -> GTFS generator for MHD Nitra.

Parses the official vector timetable book `Nitra-2026.pdf` published by
TD Transport, s. r. o. (Transdev Slovensko) using PyMuPDF exact span coordinates
and `TimeTable_nove_SK` glyph legends, resolves all stop coordinates and route
geometries from OpenStreetMap via Overpass API, and emits a clean, spec-compliant
GTFS ZIP package verifiable with the official MobilityData `gtfs-validator`.
"""

from __future__ import annotations

import argparse
import collections
import json
import logging
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mhd_gtfs_common import (
    AGENCY_LANG,
    AGENCY_TIMEZONE,
    BASE_DOW_SYMBOLS,
    BROWSER_HEADERS,
    DEFAULT_OVERPASS_URLS,
    FEED_LANG,
    NON_CALENDAR_TT_SYMBOLS,
    OVERPASS_USER_AGENT,
    PDF_USER_AGENT,
    PRESERVED_UPPERCASE_TOKENS,
    OsmRelationCandidate,
    ParsedStopTime,
    ParsedTimetableBook,
    ParsedTrip,
    PdfSpan,
    ResolvedStop,
    _OsmRoadRouter,
    _read_osm_cache,
    _write_osm_cache,
    browser_headers,
    build_gtfs_calendars,
    derive_slovak_public_holidays,
    download_pdf,
    evaluate_service_dates,
    format_gtfs_time,
    format_slovak_route_title,
    haversine_m,
    make_stop_id,
    normalize_route_long_name,
    normalize_stop_key,
    normalize_stop_name,
    parse_slovak_date_list,
    parse_td_transport_timetable_pdf,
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

DEFAULT_PDF_URL = "https://nitra.transdev.sk/wp-content/uploads/2026/12/Nitra-2026.pdf"
DEFAULT_SOURCE_URL = DEFAULT_PDF_URL
DEFAULT_OSM_CACHE_PATH = SCRIPT_DIR.parent / "config" / "nitra_mhd_osm_cache.json.gz"

# Bounding box covering Nitra municipality and all MHD suburban endpoints
# (Dražovce, Štitáre, Lužianky, Kynek, Janíkovce, Párovské Háje, Ivanka pri Nitre, Branč).
# `min_lat` is 48.200 so Line 12 stops in Branč (48.2075) and Ivanka pri Nitre (48.2344) are included.
NITRA_MHD_BBOX: dict[str, float] = {
    "min_lat": 48.200,
    "min_lon": 17.990,
    "max_lat": 48.370,
    "max_lon": 18.180,
}

AGENCY_ID = "TD_TRANSPORT_NR"
AGENCY_NAME = "MHD Nitra (TD Transport, s. r. o.)"
AGENCY_URL = "https://nitra.transdev.sk"
AGENCY_PHONE = "+421 904 536 651"

FEED_PUBLISHER_NAME = "Spojka Transit Data Pipeline (TD Transport CP + OpenStreetMap)"
FEED_PUBLISHER_URL = "https://nitra.transdev.sk/cp/"
FEED_CONTACT_URL = "https://nitra.transdev.sk/kontakty/"

# `A` (stop amenity marker) and `L` (bicycle carriage legend) are non-calendar TimeTable glyphs.
NON_CALENDAR_NITRA_SYMBOLS: frozenset[str] = NON_CALENDAR_TT_SYMBOLS | frozenset({"A", "L"})

# Explicit OSM naming aliases for Nitra suburban-line stops prefixed with `Nitra, ` in the PDF
# while mapped without the city prefix in OpenStreetMap.
OSM_STOP_ALIASES: dict[str, str] = {
    "nitra andreja hlinku centro": "andreja hlinku centro",
    "nitra atleticky stadion": "atleticky stadion",
    "nitra bohunova": "bohunova",
    "nitra boleckova": "boleckova",
    "nitra braneckeho": "braneckeho",
    "nitra centrum mlyny": "centrum mlyny",
    "nitra cintorin mlynarce": "cintorin mlynarce",
    "nitra dvorcianska": "dvorcianska",
    "nitra ferrenit": "ferrenit",
    "nitra frana mojtu": "frana mojtu",
    "nitra gorazdova": "gorazdova",
    "nitra horne krskany": "horne krskany",
    "nitra hypermarket tesco": "hypermarket tesco",
    "nitra idea": "idea",
    "nitra kasarne krskany": "kasarne krskany",
    "nitra metodova": "metodova",
    "nitra metro": "metro",
    "nitra mevak": "mevak",
    "nitra moskovska": "moskovska",
    "nitra na priehon": "na priehon",
    "nitra nitrafrost": "nitrafrost",
    "nitra palarikova": "palarikova",
    "nitra pekarne": "pekarne",
    "nitra pod zoborom": "pod zoborom",
    "nitra poliklinika chrenova": "poliklinika chrenova",
    "nitra predmostie": "predmostie",
    "nitra rastislavova": "rastislavova",
    "nitra rybarska": "rybarska",
    "nitra razcestie metodova": "razcestie metodova",
    "nitra razcestie moskovska": "razcestie moskovska",
    "nitra razcestie panska dolina": "razcestie panska dolina",
    "nitra razcestie priemyselna": "razcestie priemyselna",
    "nitra sitnianska": "sitnianska",
    "nitra sprava ciest": "sprava ciest",
    "nitra trans motel": "trans motel",
    "nitra univerzity": "univerzity",
    "nitra vystavisko": "vystavisko",
    "nitra zaborskeho": "zaborskeho",
    "nitra zs krskany": "zs krskany",
    "nitra durcanskeho": "durcanskeho",
    "nitra sturova": "sturova",
}

logger = logging.getLogger(__name__)


def parse_timetable_pdf(pdf_path: Path) -> ParsedTimetableBook:
    """Deterministically parse all routes, tables, trips, stops, and legends from `Nitra-2026.pdf`."""
    return parse_td_transport_timetable_pdf(
        pdf_path,
        extra_preserved_tokens=("ŽEL.",),
        non_calendar_symbols=NON_CALENDAR_NITRA_SYMBOLS,
    )


def _compact_osm_payload(
    payload: dict[str, Any],
    bbox: dict[str, float] = NITRA_MHD_BBOX,
) -> dict[str, Any]:
    """Strip unused OSM tags and out-of-bbox long-distance relations to keep cache compact."""
    return _common_compact_osm_payload(payload, bbox=bbox)


def fetch_osm_bundle(
    bbox: dict[str, float] = NITRA_MHD_BBOX,
    *,
    extra_feature_names: Sequence[str] = (),
    route_modes: Sequence[str] = ("bus",),
    overpass_urls: Sequence[str] = DEFAULT_OVERPASS_URLS,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """Fetch stops, bus route relations, and streets for MHD Nitra in one Overpass call."""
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
    stop_id_prefix: str = "nr_",
    city_prefixes: Sequence[str] = ("nitra",),
    stop_aliases: dict[str, str] | None = None,
    extra_feature_keys: dict[str, str] | None = None,
) -> dict[str, ResolvedStop]:
    """Deterministically resolve every Nitra PDF stop name to OSM coordinates."""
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
    shape_prefix: str = "shp_nr_",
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


def generate_nitra_mhd_gtfs(
    output_zip_path: Path,
    *,
    pdf_path: Path | None = None,
    source_path: Path | None = None,
    pdf_url: str = DEFAULT_PDF_URL,
    source_url: str | None = None,
    osm_cache_path: Path | None = DEFAULT_OSM_CACHE_PATH,
    refresh_osm_cache: bool = False,
) -> dict[str, Any]:
    """End-to-end deterministic build of `mhd_nitra_gtfs.zip`."""
    effective_path = pdf_path if pdf_path is not None else source_path
    effective_url = source_url if source_url is not None else pdf_url

    with tempfile.TemporaryDirectory(prefix="nitra_mhd_pdf_") as tmp_str:
        if effective_path is None:
            local_pdf = Path(tmp_str) / "Nitra-2026.pdf"
            logger.info("Downloading official timetable PDF from %s", effective_url)
            download_pdf(
                effective_url,
                local_pdf,
                headers=browser_headers("application/pdf,*/*"),
            )
        else:
            local_pdf = Path(effective_path)

        book = parse_timetable_pdf(local_pdf)

    if osm_cache_path is not None and osm_cache_path.exists() and not refresh_osm_cache:
        logger.info("Loading cached OSM Overpass snapshot from %s", osm_cache_path)
        osm_payload = _read_osm_cache(osm_cache_path)
    else:
        try:
            osm_payload = fetch_osm_bundle(NITRA_MHD_BBOX)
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

    # Resolve only stops referenced by actual parsed trips (ignores legend text spans
    # that happen to align with the stop-name x-column on a few pages).
    used_stop_names = sorted({st.stop_name for t in book.trips for st in t.stop_times})
    stops_by_name = resolve_stops_from_osm(used_stop_names, osm_payload)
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
                "route_id": f"MHD_NR_{r_short}",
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
        base_tid = f"MHD_NR_{trip.route_short_name}_{trip.trip_number}"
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
                "route_id": f"MHD_NR_{trip.route_short_name}",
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
    logger.info("Generated MHD Nitra GTFS: %s", json.dumps(summary))
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate deterministic GTFS ZIP for MHD Nitra from official PDF + OSM."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("out/mhd_nitra_gtfs.zip"),
        help="Destination GTFS ZIP path",
    )
    parser.add_argument(
        "--pdf-path",
        type=Path,
        default=None,
        help="Optional local Nitra-2026.pdf path (downloads from official URL if omitted)",
    )
    parser.add_argument(
        "--pdf-url",
        default=DEFAULT_PDF_URL,
        help="Official TD Transport Nitra PDF URL",
    )
    parser.add_argument(
        "--osm-cache",
        type=Path,
        default=DEFAULT_OSM_CACHE_PATH,
        help="JSON(.gz) cache path for Overpass API payload",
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

    summary = generate_nitra_mhd_gtfs(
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
