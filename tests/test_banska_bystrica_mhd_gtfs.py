"""Unit & integration tests for deterministic MHD Banská Bystrica PDF + OSM -> GTFS generator."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pymupdf
import pytest

import scripts.generate_banska_bystrica_mhd_gtfs as gen_bb
from scripts.generate_banska_bystrica_mhd_gtfs import (
    ACTIVE_VALID_FROM,
    ACTIVE_VALID_TO,
    AGENCY_DPMBB_ID,
    AGENCY_SAD_ZV_ID,
    BB_MHD_BBOX,
    _clean_bb_text,
    _compact_osm_payload,
    _evaluate_bb_service_dates,
    _parse_isybus_bus_pdf,
    _parse_trolleybus_pdf,
    build_osm_shapes_for_trips,
    discover_banska_bystrica_pdf_urls,
    resolve_stops_from_osm,
)
from scripts.mhd_gtfs_common import (
    ParsedStopTime,
    ParsedTrip,
    _OsmRoadRouter,
    _read_osm_cache,
    _write_osm_cache,
    derive_slovak_public_holidays,
)


def test_discover_banska_bystrica_pdf_urls_filters_and_unescapes() -> None:
    html_body = r"""
    <script>
      var urls = [
        "https:\/\/sadzv.sk\/cp\/aktualne\/mhd\/lV_0601101.pdf?v=202612",
        "https:\/\/sadzv.sk\/wp-content\/uploads\/imports\/bb_mhd\/lV_0601101.pdf"
      ];
    </script>
    <a href="https://sadzv.sk/cp/aktualne/mhd/lV_0601101.pdf?v=202612">Linka 1</a>
    <a href="/cp/aktualne/mhd/lV_0601120.pdf">Linka 20</a>
    <a href="/cp/aktualne/mhd/lV_0601100.pdf">Linka 100</a>
    <a href="/wp-content/uploads/imports/bb_mhd/22173_1.pdf">Old import</a>
    <a href="/cp/aktualne/mhd/22173_20.pdf">Old numeric</a>
    <a href="/cp/aktualne/mhd/PSOUPUM.pdf">PSOUPUM</a>
    <a href="/cp/aktualne/pr/lV_0601401.pdf">Regional</a>
    """
    urls = discover_banska_bystrica_pdf_urls(html_body)
    assert urls == [
        "https://sadzv.sk/cp/aktualne/mhd/lV_0601100.pdf",
        "https://sadzv.sk/cp/aktualne/mhd/lV_0601101.pdf?v=202612",
        "https://sadzv.sk/cp/aktualne/mhd/lV_0601120.pdf",
    ]


def test_bb_trolleybus_dynamic_legends_circular_and_calendar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dummy_pdf = tmp_path / "lV_0601101.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(dummy_pdf)
    doc.close()

    # Trolleybus span tuple: (y0, x0, x1, y1, font, size, text)
    spans = [
        (15.0, 25.0, 300.0, 30.0, "F1", 14.0, "1 ŽELEZNIČNÁ STANICA - RUDLOVÁ"),
        (32.0, 25.0, 200.0, 42.0, "F1", 8.0, "Platí od: 14.12.2025"),
        (60.0, 25.0, 45.0, 68.0, "F1", 7.5, "Tč"),
        # Trip 1 at xc=200
        (60.0, 195.0, 205.0, 68.0, "F1", 7.5, "1"),
        # Dynamic fonts: F4='X', F8='*!' and '\uf0a3\uf024'
        (72.0, 196.0, 204.0, 80.0, "F4", 7.5, "X"),
        (80.0, 192.0, 208.0, 88.0, "F8", 7.5, "*!\uf0a3\uf024"),
        # Circular pr / od at Železničná stanica
        (95.0, 30.0, 42.0, 103.0, "F1", 7.5, "1"),
        (95.0, 56.0, 65.0, 103.0, "F1", 7.5, "pr"),
        (95.0, 70.0, 160.0, 103.0, "F1", 7.5, "Železničná stanica"),
        (95.0, 192.0, 208.0, 103.0, "F1", 7.5, "06.58"),
        (107.0, 30.0, 42.0, 115.0, "F1", 7.5, "1"),
        (107.0, 56.0, 65.0, 115.0, "F1", 7.5, "od"),
        (107.0, 70.0, 160.0, 115.0, "F1", 7.5, "Železničná stanica"),
        (107.0, 192.0, 208.0, 115.0, "F1", 7.5, "07.02"),
        # Stop 2: Námestie Štefana Moysesa
        (120.0, 30.0, 42.0, 128.0, "F1", 7.5, "2"),
        (120.0, 70.0, 175.0, 128.0, "F1", 7.5, "Námestie Štefana Moysesa"),
        (120.0, 192.0, 208.0, 128.0, "F1", 7.5, "07.10"),
        # Dynamic legend definitions at bottom
        (460.0, 25.0, 35.0, 468.0, "F4", 7.5, "X"),
        (460.0, 42.0, 180.0, 468.0, "F1", 7.5, "- premáva v pracovné dni"),
        (472.0, 25.0, 35.0, 480.0, "F5", 7.5, "E"),
        (472.0, 42.0, 180.0, 480.0, "F1", 7.5, "- premáva v sobotu"),
        (484.0, 25.0, 38.0, 492.0, "F8", 7.5, "*!"),
        (484.0, 42.0, 200.0, 492.0, "F1", 7.5, "- nepremáva 25.12.,1.1."),
        (496.0, 25.0, 38.0, 504.0, "F8", 7.5, "\uf0a3\uf024"),
        (496.0, 42.0, 200.0, 504.0, "F1", 7.5, "- nepremáva 24.12."),
    ]
    monkeypatch.setattr(gen_bb, "_extract_trolleybus_spans", lambda _p: spans)

    mod_registry: dict[str, str] = {}
    r_short, r_long, vf, vt, trips = _parse_trolleybus_pdf(dummy_pdf, mod_registry=mod_registry)

    assert r_short == "1"
    assert r_long == "Železničná Stanica – Rudlová"
    assert vf == ACTIVE_VALID_FROM
    assert vt == ACTIVE_VALID_TO
    assert len(trips) == 1

    trip = trips[0]
    assert trip.route_type == 11
    assert trip.agency_id == AGENCY_DPMBB_ID
    assert [st.stop_name for st in trip.stop_times] == [
        "Železničná stanica",
        "Námestie Štefana Moysesa",
    ]
    assert trip.stop_times[0].arrival_min == 6 * 60 + 58
    assert trip.stop_times[0].departure_min == 7 * 60 + 2

    holidays = derive_slovak_public_holidays(vf, vt, mod_registry)
    active = _evaluate_bb_service_dates(trip.calendar_symbols, vf, vt, mod_registry, holidays)
    assert dt.date(2026, 12, 23) in active
    assert dt.date(2026, 12, 24) not in active
    assert dt.date(2026, 12, 25) not in active
    assert dt.date(2027, 1, 1) not in active


def test_bb_isybus_carons_wc_filtering_and_pass_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _clean_bb_text("Dˇ umbierska") == "Ďumbierska"
    assert _clean_bb_text("Opacˇný smer, l’avá t’ažká nˇa cˇ") == "Opačný smer, ľavá ťažká ňa č"

    dummy_pdf = tmp_path / "lV_0601120.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(dummy_pdf)
    doc.close()

    spans = [
        (15.0, 25.0, 320.0, 30.0, "Helvetica-Bold", 14.0, "20 AUTOBUSOVÁ STANICA - RAKYTOVCE"),
        (35.0, 25.0, 260.0, 45.0, "Helvetica", 8.0, "Platí od 13.12.2026 do 11.12.2027"),
        # Tcˇ at vx=40, trip 1 at vx=240
        (70.0, 38.0, 50.0, 78.0, "Helvetica", 7.0, "Tcˇ"),
        (70.0, 235.0, 245.0, 78.0, "Helvetica-Bold", 6.5, "1"),
        # Symbol header: 'X' (via legend) + visual marker '〈' (must be ignored)
        (80.0, 236.0, 244.0, 88.0, "Helvetica", 6.5, "X"),
        (88.0, 236.0, 244.0, 95.0, "Symbol", 6.5, "〈"),
        # Stop 1: Autobusová stanica WC amenity line
        (105.0, 38.0, 48.0, 113.0, "Helvetica", 7.5, "1"),
        (105.0, 62.0, 180.0, 113.0, "Helvetica", 7.5, "Autobusová stanica WC . . ."),
        (105.0, 232.0, 239.0, 113.0, "Helvetica", 7.5, "08"),
        (105.0, 241.0, 248.0, 113.0, "Helvetica", 7.5, "00"),
        # Stop 2: Passes without stopping (\uf8f4)
        (117.0, 38.0, 48.0, 125.0, "Helvetica", 7.5, "2"),
        (117.0, 62.0, 180.0, 125.0, "Helvetica", 7.5, "Dˇ umbierska"),
        (117.0, 236.0, 244.0, 125.0, "Symbol", 7.5, "\uf8f4"),
        # Stop 3: Rakytovce, farma
        (129.0, 38.0, 48.0, 137.0, "Helvetica", 7.5, "3"),
        (129.0, 62.0, 180.0, 137.0, "Helvetica", 7.5, "Rakytovce, farma"),
        (129.0, 232.0, 239.0, 137.0, "Helvetica", 7.5, "08"),
        (129.0, 241.0, 248.0, 137.0, "Helvetica", 7.5, "15"),
        # Legend block
        (450.0, 25.0, 35.0, 458.0, "Helvetica", 7.5, "X"),
        (450.0, 45.0, 180.0, 458.0, "Helvetica", 7.5, "premáva v pracovných dňoch"),
    ]
    monkeypatch.setattr(gen_bb, "_extract_isybus_spans", lambda _p: (spans, []))

    mod_registry: dict[str, str] = {}
    r_short, r_long, vf, vt, trips = _parse_isybus_bus_pdf(dummy_pdf, mod_registry=mod_registry)

    assert r_short == "20"
    assert "Autobusová stanica" in r_long
    assert vf == dt.date(2026, 12, 13)
    assert vt == dt.date(2027, 12, 11)
    assert len(trips) == 1

    trip = trips[0]
    assert trip.route_type == 3
    assert trip.agency_id == AGENCY_SAD_ZV_ID
    assert trip.calendar_symbols == ("X",)
    # Stop 2 skipped via \uf8f4; Stop 1 has WC stripped
    assert [st.stop_name for st in trip.stop_times] == [
        "Autobusová stanica",
        "Rakytovce, farma",
    ]


def test_bb_osm_stop_resolution_and_trolleybus_bus_shapes_offline(tmp_path: Path) -> None:
    synthetic_osm = {
        "elements": [
            {
                "type": "node",
                "id": 601,
                "lat": 48.73560,
                "lon": 19.16359,
                "tags": {"highway": "bus_stop", "name": "Železničná stanica"},
            },
            {
                "type": "node",
                "id": 602,
                "lat": 48.72859,
                "lon": 19.13499,
                "tags": {"highway": "bus_stop", "name": "Švermova, ESC"},
            },
            {
                "type": "node",
                "id": 603,
                "lat": 48.68407,
                "lon": 19.12664,
                "tags": {"highway": "bus_stop", "name": "Rakytovce, RD"},
            },
            {
                "type": "way",
                "id": 1000,
                "tags": {"highway": "primary", "name": "Švermova"},
                "geometry": [
                    {"lat": 48.73560, "lon": 19.16359},
                    {"lat": 48.72859, "lon": 19.13499},
                    {"lat": 48.68407, "lon": 19.12664},
                ],
            },
            {
                "type": "relation",
                "id": 9001,
                "tags": {"type": "route", "route": "trolleybus", "ref": "1"},
                "members": [{"type": "way", "ref": 1000, "role": "", "geometry": [
                    {"lat": 48.73560, "lon": 19.16359},
                    {"lat": 48.72859, "lon": 19.13499},
                ]}],
            },
        ]
    }
    cache_gz = tmp_path / "bb_cache.json.gz"
    _write_osm_cache(cache_gz, _compact_osm_payload(synthetic_osm, bbox=BB_MHD_BBOX))
    reloaded = _read_osm_cache(cache_gz)
    assert any(
        el.get("type") == "relation" and (el.get("tags") or {}).get("route") == "trolleybus"
        for el in reloaded["elements"]
    )

    # Committed cache verification (offline, zero network calls)
    repo_root = Path(__file__).resolve().parent.parent
    committed_cache = repo_root / "config" / "banska_bystrica_mhd_osm_cache.json.gz"
    assert committed_cache.exists()
    payload = _read_osm_cache(committed_cache)
    assert len(payload.get("elements", [])) > 1000
    assert any(
        el.get("type") == "relation" and (el.get("tags") or {}).get("route") == "trolleybus"
        for el in payload["elements"]
    )
    assert any(
        el.get("type") == "relation" and (el.get("tags") or {}).get("route") == "bus"
        for el in payload["elements"]
    )
    router = _OsmRoadRouter(payload["elements"])
    assert len(router.segments) > 1000

    stops = resolve_stops_from_osm(
        [
            "Železničná stanica",
            "Námestie Štefana Moysesa",
            "Švermova, Europa SC",
            "Rakytovce, farma",
        ],
        payload,
    )
    assert stops["Švermova, Europa SC"].stop_id == "bb_svermova_europa_sc"
    assert stops["Rakytovce, farma"].stop_id == "bb_rakytovce_farma"

    trolley_trip = ParsedTrip(
        route_short_name="1",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X",),
        wheelchair_accessible=0,
        stop_times=(
            ParsedStopTime("Železničná stanica", 420, 420, False),
            ParsedStopTime("Námestie Štefana Moysesa", 428, 428, False),
            ParsedStopTime("Švermova, Europa SC", 435, 435, False),
        ),
        headsign="Švermova, Europa SC",
        route_type=11,
        agency_id=AGENCY_DPMBB_ID,
    )
    bus_trip = ParsedTrip(
        route_short_name="20",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X",),
        wheelchair_accessible=0,
        stop_times=(
            ParsedStopTime("Železničná stanica", 480, 480, False),
            ParsedStopTime("Švermova, Europa SC", 492, 492, False),
            ParsedStopTime("Rakytovce, farma", 508, 508, False),
        ),
        headsign="Rakytovce, farma",
        route_type=3,
        agency_id=AGENCY_SAD_ZV_ID,
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips(
        [trolley_trip, bus_trip],
        stops,
        payload,
        route_types={"1": 11, "20": 3},
    )
    assert 0 in trip_shapes
    assert 1 in trip_shapes
    assert trip_shapes[0].startswith("shp_bb_")
    assert trip_shapes[1].startswith("shp_bb_")
    assert len(shape_rows) >= 6
