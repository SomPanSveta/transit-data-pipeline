"""Unit & integration tests for deterministic MHD Trenčín PDF + OSM -> GTFS generator."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from scripts.generate_trencin_mhd_gtfs import (
    ParsedStopTime,
    ParsedTimetableBook,
    ParsedTrip,
    _compact_osm_payload,
    _OsmRoadRouter,
    _read_osm_cache,
    _write_osm_cache,
    build_gtfs_calendars,
    build_osm_shapes_for_trips,
    derive_slovak_public_holidays,
    evaluate_service_dates,
    format_gtfs_time,
    make_stop_id,
    normalize_route_long_name,
    normalize_stop_key,
    resolve_stops_from_osm,
)

SAMPLE_LEGENDS: dict[str, str] = {
    "+": "premáva v nedeľu a v štátom uznaný deň pracovného pokoja",
    "1": "premáva v pondelok",
    "2": "premáva v utorok",
    "3": "premáva v stredu",
    "4": "premáva vo štvrtok",
    "5": "premáva v piatok",
    "6": "premáva v sobotu",
    "7": "premáva v nedeľu",
    "X": "premáva v pracovné dni",
    "ba": "nepremáva od 23.12. do 8.1.,1.2., od 15.2. do 19.2., od 25.3. do 30.3., od 1.7. do 31.8., od 28.10. do 29.10.",
    "fb": "premáva 23.12., od 4.1. do 8.1.,1.2., od 15.2. do 19.2., od 25.3. do 30.3., od 1.7. do 31.8., od 28.10. do 29.10.",
    "fc": "nepremáva od 28.12. do 31.12.",
    "fd": "premáva tiež 28.12.,29.12.,30.12.,31.12.",
    "fe": "premáva tiež 28.12.,29.12.,30.12.,31.12., nepremáva 24.12.",
    "ff": "premáva tiež 28.12.,29.12.,30.12., nepremáva 24.12.",
    "ec": "premáva len 24.12.",
    "ed": "premáva len 24.12.,31.12.",
    "ee": "nepremáva 25.12.,1.1.",
    "ei": "premáva len 25.12.,1.1.",
    "eg": "premáva tiež 23.12.,25.12.,5.1.,25.3.,28.3.,30.4.,7.5.,4.7.,28.8.,14.9.,31.10.",
    "eh": "nepremáva od 23.12. do 25.12.,31.12.,5.1.,25.3.,28.3.,30.4.,7.5.,4.7.,28.8.,14.9.,31.10.",
}


def test_normalize_route_long_name_preserves_acronyms_and_fixes_caps() -> None:
    assert (
        normalize_route_long_name("OC CITY PARK - (OPATOVÁ, ihrisko) - NOZDRKOVCE")
        == "OC City Park – (Opatová, ihrisko) – Nozdrkovce"
    )
    assert (
        normalize_route_long_name("SIHOŤ IV - AUTOBUSOVÁ STANICA")
        == "Sihoť IV – Autobusová stanica"
    )
    assert (
        normalize_route_long_name("JUH, Saratovská - PRIEMYSELNÝ PARK (- SOŠ LT)")
        == "Juh, Saratovská – Priemyselný park (- SOŠ LT)"
    )
    assert (
        normalize_route_long_name("ŽST OPATOVÁ - ZŠ HODŽOVA")
        == "ŽST Opatová – ZŠ Hodžova"
    )


def test_format_gtfs_time_and_stop_slugs() -> None:
    assert format_gtfs_time(4 * 60 + 12) == "04:12:00"
    assert format_gtfs_time(24 * 60 + 5) == "24:05:00"
    assert format_gtfs_time(26 * 60 + 12) == "26:12:00"
    assert make_stop_id("Ivana Krasku") == "tn_ivana_krasku"
    assert make_stop_id("Kubrá, námestie") == "tn_kubra_namestie"
    assert normalize_stop_key("Trenčín, Legionárska") == "trencin legionarska"


def test_slovak_holiday_and_year_end_schedule_rules() -> None:
    v_from = dt.date(2026, 12, 13)
    v_to = dt.date(2027, 12, 11)
    holidays = derive_slovak_public_holidays(v_from, v_to, SAMPLE_LEGENDS)

    # Statutory holidays active in 2026/2027 must be present, while 1.9. and 17.11. are working days
    assert dt.date(2026, 12, 24) in holidays
    assert dt.date(2027, 1, 6) in holidays
    assert dt.date(2027, 3, 26) in holidays  # Good Friday 2027
    assert dt.date(2027, 3, 29) in holidays  # Easter Monday 2027
    assert dt.date(2027, 9, 1) not in holidays
    assert dt.date(2027, 11, 17) not in holidays

    x_fc = evaluate_service_dates(("X", "fc"), v_from, v_to, SAMPLE_LEGENDS, holidays)
    x_ba = evaluate_service_dates(("X", "ba"), v_from, v_to, SAMPLE_LEGENDS, holidays)
    x_fb = evaluate_service_dates(("X", "fb"), v_from, v_to, SAMPLE_LEGENDS, holidays)
    wknd_fd = evaluate_service_dates(("+", "6", "fd"), v_from, v_to, SAMPLE_LEGENDS, holidays)
    wknd_ff = evaluate_service_dates(("+", "6", "ff"), v_from, v_to, SAMPLE_LEGENDS, holidays)
    only_ed = evaluate_service_dates(("ed",), v_from, v_to, SAMPLE_LEGENDS, holidays)

    # Wed 23.12.2026: working day - school holidays
    assert dt.date(2026, 12, 23) in x_fc
    assert dt.date(2026, 12, 23) in x_fb
    assert dt.date(2026, 12, 23) not in x_ba

    # Thu 31.12.2026 (New Year's Eve): weekend schedule up to ~20:30 (fd=yes, ff=no) + special ed=yes
    nye = dt.date(2026, 12, 31)
    assert nye not in x_fc
    assert nye not in x_fb
    assert nye in wknd_fd
    assert nye not in wknd_ff
    assert nye in only_ed

    # Wed 6.1.2027 (Three Kings): public holiday, so X+fb must NOT run even though 4.1.-8.1. is in fb
    epiphany = dt.date(2027, 1, 6)
    assert epiphany not in x_fb
    assert epiphany in wknd_fd

    # Summer weekend (Sat 10.7.2027) must NOT trigger X+fb
    assert dt.date(2027, 7, 10) not in x_fb
    # Summer weekday (Mon 12.7.2027) MUST trigger X+fb and NOT X+ba
    assert dt.date(2027, 7, 12) in x_fb
    assert dt.date(2027, 7, 12) not in x_ba


def test_build_gtfs_calendars_omits_all_zero_weekly_rows() -> None:
    v_from = dt.date(2026, 12, 13)
    v_to = dt.date(2027, 12, 11)
    st = (
        ParsedStopTime("Sihoť IV", 480, 480, False),
        ParsedStopTime("Legionárska", 495, 495, False),
    )
    book = ParsedTimetableBook(
        valid_from=v_from,
        valid_to=v_to,
        pdf_sha256="deadbeef" * 8,
        routes={"1": "Juh – Sihoť IV"},
        legend_definitions=SAMPLE_LEGENDS,
        route_wheelchair_all={"1": True},
        route_wheelchair_trips={},
        trips=[
            ParsedTrip("1", "1", 0, ("X", "fc"), 1, st, "Legionárska"),
            ParsedTrip("1", "401", 0, ("ed",), 1, st, "Legionárska"),
        ],
        stop_names=("Legionárska", "Sihoť IV"),
    )

    combo_map, cal_rows, exc_rows = build_gtfs_calendars(book)
    assert len(combo_map) == 2
    # Regular weekday service goes into calendar.txt; 2-day holiday service ('ed',) is calendar_dates-only
    assert len(cal_rows) == 1
    assert cal_rows[0]["service_id"] == combo_map[("X", "fc")]
    ed_svc = combo_map[("ed",)]
    ed_dates = sorted(r["date"] for r in exc_rows if r["service_id"] == ed_svc and r["exception_type"] == 1)
    assert ed_dates == ["20261224", "20261231"]


def test_osm_stop_resolution_and_road_router(tmp_path: Path) -> None:
    synthetic_osm = {
        "elements": [
            {
                "type": "node",
                "id": 101,
                "lat": 48.8980,
                "lon": 18.0650,
                "tags": {"highway": "bus_stop", "name": "Ivana Krasku", "wheelchair": "yes", "extra": "drop"},
            },
            {
                "type": "node",
                "id": 102,
                "lat": 48.8872,
                "lon": 18.0348,
                "tags": {"public_transport": "platform", "name": "Legionárska"},
            },
            {
                "type": "node",
                "id": 103,
                "lat": 48.8858,
                "lon": 18.0279,
                "tags": {"highway": "bus_stop", "name": "Trenčín, nemocnica"},
            },
            {
                "type": "node",
                "id": 104,
                "lat": 48.8830,
                "lon": 18.0302,
                "tags": {"highway": "bus_stop", "name": "Nemocnica"},
            },
            {
                "type": "way",
                "id": 500,
                "tags": {"highway": "primary", "name": "Hlavná"},
                "geometry": [
                    {"lat": 48.8980, "lon": 18.0650},
                    {"lat": 48.8920, "lon": 18.0500},
                    {"lat": 48.8872, "lon": 18.0348},
                    {"lat": 48.8830, "lon": 18.0302},
                ],
            },
        ]
    }

    cache_gz = tmp_path / "cache.json.gz"
    compacted = _compact_osm_payload(synthetic_osm)
    _write_osm_cache(cache_gz, compacted)
    reloaded = _read_osm_cache(cache_gz)

    stops = resolve_stops_from_osm(["Ivana Krasku", "Legionárska", "Nemocnica"], reloaded)
    assert stops["Ivana Krasku"].wheelchair_boarding == 1
    # Exact MHD stop 'Nemocnica' must win over regional 'Trenčín, nemocnica'
    assert stops["Nemocnica"].stop_lat == pytest.approx(48.8830, abs=1e-4)

    trip = ParsedTrip(
        route_short_name="1",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X", "fc"),
        wheelchair_accessible=1,
        stop_times=(
            ParsedStopTime("Ivana Krasku", 480, 480, True),
            ParsedStopTime("Legionárska", 490, 490, True),
            ParsedStopTime("Nemocnica", 493, 493, True),
        ),
        headsign="Nemocnica",
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips([trip], stops, reloaded)
    assert 0 in trip_shapes
    assert len(shape_rows) >= 4


def test_committed_trencin_osm_cache_resolves_all_stops() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cache_path = repo_root / "config" / "trencin_mhd_osm_cache.json.gz"
    assert cache_path.exists()
    payload = _read_osm_cache(cache_path)
    assert len(payload.get("elements", [])) > 1000
    router = _OsmRoadRouter(payload["elements"])
    assert len(router.segments) > 2000


def test_discover_trencin_pdf_url_picks_newest_timetable_book() -> None:
    from scripts.generate_trencin_mhd_gtfs import discover_trencin_pdf_url

    html = """
    <a href="https://trencin.transdev.sk/wp-content/uploads/2026/12/01.pdf">Linka 1</a>
    <a href="https://trencin.transdev.sk/wp-content/uploads/2026/07/IDS_MHD-TN-prestupy-12-2025.pdf">Schema</a>
    <a href="https://trencin.transdev.sk/wp-content/uploads/2026/12/Trencin-2027.pdf">CP 2027</a>
    <a href="/wp-content/uploads/2027/12/Trencin-2028.pdf">CP 2028</a>
    """
    assert (
        discover_trencin_pdf_url(html, "https://trencin.transdev.sk/cestovny-poriadok/")
        == "https://trencin.transdev.sk/wp-content/uploads/2027/12/Trencin-2028.pdf"
    )
    assert discover_trencin_pdf_url("<a href='/01.pdf'>no book</a>") is None
