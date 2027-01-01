"""Unit & integration tests for deterministic MHD Nitra PDF + OSM -> GTFS generator."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from scripts.generate_nitra_mhd_gtfs import (
    NITRA_MHD_BBOX,
    NON_CALENDAR_NITRA_SYMBOLS,
    ParsedStopTime,
    ParsedTimetableBook,
    ParsedTrip,
    _OsmRoadRouter,
    _compact_osm_payload,
    _read_osm_cache,
    _write_osm_cache,
    build_gtfs_calendars,
    build_osm_shapes_for_trips,
    derive_slovak_public_holidays,
    evaluate_service_dates,
    format_gtfs_time,
    format_slovak_route_title,
    make_stop_id,
    normalize_stop_key,
    parse_slovak_date_list,
    resolve_stops_from_osm,
)


NITRA_SAMPLE_LEGENDS: dict[str, str] = {
    "+": "premáva v nedeľu a v štátom uznaný deň pracovného pokoja",
    "6": "premáva v sobotu",
    "X": "premáva v pracovné dni",
    "ba": "nepremáva od 23.12.2026 do 7.1.2027, 1.2.2027, od 22.2.2027 do 26.2.2027, od 25.3.2027 do 30.3.2027, od 1.7.2027 do 31.8.2027, od 28.10.2027 do 29.10.2027",
    "bc": "premáva 23.12.2026, od 4.1.2027 do 7.1.2027, 1.2.2027, od 22.2.2027 do 26.2.2027, od 25.3.2027 do 30.3.2027, od 1.7.2027 do 31.8.2027, od 28.10.2027 do 29.10.2027",
    "ce": "premáva tiež 28.12.2026, 29.12.2026, 30.12.2026, 31.12.2026",
    "fb": "nepremáva od 28.12.2026 do 31.12.2026",
    "fc": "nepremáva 24.12.2026, 31.12.2026",
    "fd": "premáva tiež 24.12.2026, 31.12.2026",
    "fe": "premáva len 24.12.2026",
    "ff": "premáva len 24.12.2026, 31.12.2026",
    "ga": "nepremáva 25.12.2026, 1.1.2027",
    "gb": "premáva len 25.12.2026, 1.1.2027",
}


def test_nitra_route_title_formatting_and_stop_slugs() -> None:
    assert (
        format_slovak_route_title("KLOKOČINA - CENTRUM - ŽST NITRA", extra_preserved_tokens=("ŽEL.",))
        == "Klokočina – Centrum – ŽST Nitra"
    )
    assert (
        format_slovak_route_title("PRIEMYSELNÝ PARK - AUTOBUSOVÁ STANICA - CHRENOVÁ", extra_preserved_tokens=("ŽEL.",))
        == "Priemyselný park – Autobusová stanica – Chrenová"
    )
    assert (
        format_slovak_route_title("DRAŽOVCE - OC MLYNY - ZŠ BENKOVA", extra_preserved_tokens=("ŽEL",))
        == "Dražovce – OC Mlyny – ZŠ Benkova"
    )
    assert format_gtfs_time(25 * 60 + 5) == "25:05:00"
    assert make_stop_id("Nitra, Andreja Hlinku, Centro", prefix="nr_") == "nr_nitra_andreja_hlinku_centro"
    assert normalize_stop_key("Ivanka pri Nitre, železničná stanica") == "ivanka pri nitre zeleznicna stanica"
    assert {"A", "L"}.issubset(NON_CALENDAR_NITRA_SYMBOLS)


def test_nitra_four_digit_year_legends_and_calendars() -> None:
    v_from = dt.date(2026, 12, 13)
    v_to = dt.date(2027, 12, 11)
    holidays = derive_slovak_public_holidays(v_from, v_to, NITRA_SAMPLE_LEGENDS)

    # Explicit 4-digit year range must resolve only to 2026-12-23..2027-01-07
    xmas_dates = parse_slovak_date_list("od 23.12.2026 do 7.1.2027", v_from, v_to)
    assert dt.date(2026, 12, 23) in xmas_dates
    assert dt.date(2027, 1, 7) in xmas_dates
    assert dt.date(2027, 1, 8) not in xmas_dates

    x_ba = evaluate_service_dates(("X", "ba"), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)
    x_bc = evaluate_service_dates(("X", "bc"), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)
    x_fb = evaluate_service_dates(("X", "fb"), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)
    wknd_ce = evaluate_service_dates(("+", "6", "ce"), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)
    wknd_fc_ga = evaluate_service_dates(("+", "fc", "ga"), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)
    only_fe = evaluate_service_dates(("fe",), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)
    only_ff = evaluate_service_dates(("ff",), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)
    only_gb = evaluate_service_dates(("gb",), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)
    wknd_fd = evaluate_service_dates(("+", "fd"), v_from, v_to, NITRA_SAMPLE_LEGENDS, holidays)

    # School vs vacation days
    assert dt.date(2026, 12, 23) not in x_ba
    assert dt.date(2026, 12, 23) in x_bc
    assert dt.date(2027, 2, 24) not in x_ba  # NR kraj spring holidays
    assert dt.date(2027, 2, 24) in x_bc

    # Year-end symbols
    assert dt.date(2026, 12, 29) not in x_fb
    assert dt.date(2026, 12, 29) in wknd_ce
    assert dt.date(2026, 12, 24) in only_fe
    assert dt.date(2026, 12, 31) not in only_fe
    assert only_ff == {dt.date(2026, 12, 24), dt.date(2026, 12, 31)}
    assert only_gb == {dt.date(2026, 12, 25), dt.date(2027, 1, 1)}
    assert dt.date(2026, 12, 24) not in wknd_fc_ga
    assert dt.date(2026, 12, 25) not in wknd_fc_ga
    assert dt.date(2027, 1, 1) not in wknd_fc_ga
    assert dt.date(2026, 12, 31) in wknd_fd
    assert dt.date(2027, 1, 6) not in x_bc

    st = (
        ParsedStopTime("Nitra, Štúrova", 480, 480, False),
        ParsedStopTime("Nitra, Andreja Hlinku, Centro", 490, 490, False),
    )
    book = ParsedTimetableBook(
        valid_from=v_from,
        valid_to=v_to,
        pdf_sha256="cafebabe" * 8,
        routes={"1": "Klokočina – Centrum"},
        legend_definitions=NITRA_SAMPLE_LEGENDS,
        route_wheelchair_all={"1": True},
        route_wheelchair_trips={},
        trips=[
            ParsedTrip("1", "1", 0, ("X", "fb"), 1, st, "Nitra, Andreja Hlinku, Centro"),
            ParsedTrip("1", "401", 0, ("gb",), 1, st, "Nitra, Andreja Hlinku, Centro"),
        ],
        stop_names=("Nitra, Andreja Hlinku, Centro", "Nitra, Štúrova"),
    )
    combo_map, cal_rows, exc_rows = build_gtfs_calendars(book, holidays=holidays)
    assert len(combo_map) == 2
    assert len(cal_rows) == 1
    assert cal_rows[0]["service_id"] == combo_map[("X", "fb")]
    gb_svc = combo_map[("gb",)]
    gb_dates = sorted(r["date"] for r in exc_rows if r["service_id"] == gb_svc and r["exception_type"] == 1)
    assert gb_dates == ["20261225", "20270101"]


def test_nitra_osm_stop_resolution_and_shapes_synthetic(tmp_path: Path) -> None:
    synthetic_osm = {
        "elements": [
            {
                "type": "node",
                "id": 301,
                "lat": 48.30941,
                "lon": 18.07914,
                "tags": {"highway": "bus_stop", "name": "Štúrova", "wheelchair": "yes"},
            },
            {
                "type": "node",
                "id": 302,
                "lat": 48.30966,
                "lon": 18.09652,
                "tags": {"public_transport": "platform", "name": "Andreja Hlinku, Centro"},
            },
            {
                "type": "node",
                "id": 303,
                "lat": 48.21035,
                "lon": 18.14705,
                "tags": {"highway": "bus_stop", "name": "Branč, OcÚ"},
            },
            {
                "type": "way",
                "id": 700,
                "tags": {"highway": "primary", "name": "Štúrova"},
                "geometry": [
                    {"lat": 48.30941, "lon": 18.07914},
                    {"lat": 48.30966, "lon": 18.09652},
                    {"lat": 48.21035, "lon": 18.14705},
                ],
            },
        ]
    }

    cache_gz = tmp_path / "nitra_cache.json.gz"
    _write_osm_cache(cache_gz, _compact_osm_payload(synthetic_osm, bbox=NITRA_MHD_BBOX))
    reloaded = _read_osm_cache(cache_gz)

    stops = resolve_stops_from_osm(
        ["Nitra, Štúrova", "Nitra, Andreja Hlinku, Centro", "Branč, OcÚ"],
        reloaded,
    )
    assert stops["Nitra, Štúrova"].stop_id == "nr_nitra_sturova"
    assert stops["Nitra, Štúrova"].wheelchair_boarding == 1
    assert stops["Nitra, Andreja Hlinku, Centro"].stop_lat == pytest.approx(48.30966, abs=1e-4)
    assert stops["Branč, OcÚ"].stop_id == "nr_branc_ocu"

    trip = ParsedTrip(
        route_short_name="12",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X",),
        wheelchair_accessible=1,
        stop_times=(
            ParsedStopTime("Nitra, Štúrova", 480, 480, False),
            ParsedStopTime("Nitra, Andreja Hlinku, Centro", 486, 486, False),
            ParsedStopTime("Branč, OcÚ", 505, 505, True),
        ),
        headsign="Branč, OcÚ",
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips([trip], stops, reloaded)
    assert 0 in trip_shapes
    assert trip_shapes[0].startswith("shp_nr_")
    assert len(shape_rows) >= 3


def test_committed_nitra_osm_cache_resolves_stops_and_branc_ivanka_offline() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cache_path = repo_root / "config" / "nitra_mhd_osm_cache.json.gz"
    assert cache_path.exists()

    # Bbox must include Branč (~48.2075) and Ivanka pri Nitre (~48.2344)
    assert NITRA_MHD_BBOX["min_lat"] <= 48.205

    payload = _read_osm_cache(cache_path)
    assert len(payload.get("elements", [])) > 1000
    router = _OsmRoadRouter(payload["elements"])
    assert len(router.segments) > 1000

    stops = resolve_stops_from_osm(
        [
            "Nitra, Štúrova",
            "Nitra, Andreja Hlinku, Centro",
            "Ivanka pri Nitre, železničná stanica",
            "Branč, OcÚ",
        ],
        payload,
    )
    assert stops["Nitra, Štúrova"].stop_id == "nr_nitra_sturova"
    assert NITRA_MHD_BBOX["min_lat"] <= stops["Branč, OcÚ"].stop_lat <= NITRA_MHD_BBOX["max_lat"]
    assert NITRA_MHD_BBOX["min_lat"] <= stops["Ivanka pri Nitre, železničná stanica"].stop_lat <= NITRA_MHD_BBOX["max_lat"]

    trip = ParsedTrip(
        route_short_name="12",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X",),
        wheelchair_accessible=0,
        stop_times=(
            ParsedStopTime("Nitra, Štúrova", 480, 480, False),
            ParsedStopTime("Nitra, Andreja Hlinku, Centro", 487, 487, False),
            ParsedStopTime("Ivanka pri Nitre, železničná stanica", 498, 498, False),
            ParsedStopTime("Branč, OcÚ", 506, 506, False),
        ),
        headsign="Branč, OcÚ",
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips([trip], stops, payload)
    assert 0 in trip_shapes
    assert len(shape_rows) >= 4
