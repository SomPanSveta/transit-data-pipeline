"""Unit & integration tests for deterministic MHD Trnava PDF + OSM -> GTFS generator."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pymupdf
import pytest

import scripts.generate_trnava_mhd_gtfs as gen_tt
from scripts.generate_trnava_mhd_gtfs import (
    TRNAVA_MHD_BBOX,
    _compact_osm_payload,
    _parse_single_trnava_pdf,
    build_osm_shapes_for_trips,
    decode_timetable_pua,
    discover_trnava_pdf_urls,
    evaluate_trnava_service_dates,
    resolve_stops_from_osm,
    tokenize_trnava_timetable_symbols,
)
from scripts.mhd_gtfs_common import (
    ParsedStopTime,
    ParsedTrip,
    PdfSpan,
    _OsmRoadRouter,
    _read_osm_cache,
    _write_osm_cache,
    derive_slovak_public_holidays,
    format_gtfs_time,
    format_slovak_route_title,
    make_stop_id,
)


TRNAVA_SAMPLE_LEGENDS: dict[str, str] = {
    "+": "premáva v nedeľu a v štátom uznaný deň pracovného pokoja",
    "6": "premáva v sobotu",
    "X": "premáva v pracovné dni",
    "ce": "premáva tiež 28.12.2026, 29.12.2026, 30.12.2026, 31.12.2026",
    "cf": "nepremáva od 28.12.2026 do 31.12.2026",
    "fh": "nepremáva od 23.12.2026 do 7.1.2027, 1.2.2027, od 22.2.2027 do 26.2.2027, od 25.3.2027 do 30.3.2027, od 1.7.2027 do 31.8.2027, od 28.10.2027 do 29.10.2027",
    "ga": "nepremáva 24.12.2026, 31.12.2026",
    "gb": "premáva tiež 24.12.2026, 31.12.2026",
}


def test_discover_trnava_pdf_urls_filters_and_unescapes() -> None:
    html = r"""
    <script>
      var links = [
        "https:\/\/arriva.sk\/files\/tt\/cp\/mhd\/trnava\/2027\/207101.pdf",
        "https:\/\/arriva.sk\/files\/tt\/cp\/mhd\/trnava\/2027\/207101_old.pdf",
        "\/files\/tt\/cp\/mhd\/trnava\/2027\/207111.pdf?v=20270101",
        "https:\/\/arriva.sk\/files\/tt\/cp\/primesto\/trnava\/207401.pdf"
      ];
    </script>
    <a href="/files/tt/cp/mhd/trnava/2027/207102.pdf">Linka 2</a>
    <a href="https://arriva.sk/files/tt/cp/mhd/trnava/2027/207108_old.pdf">Old</a>
    <a href="/files/tt/cp/primesto/207103.pdf">Primesto</a>
    """
    urls = discover_trnava_pdf_urls(html)
    assert urls == [
        "https://arriva.sk/files/tt/cp/mhd/trnava/2027/207101.pdf",
        "https://arriva.sk/files/tt/cp/mhd/trnava/2027/207102.pdf",
        "https://arriva.sk/files/tt/cp/mhd/trnava/2027/207111.pdf?v=20270101",
    ]


def test_trnava_year_end_free_day_regime_override() -> None:
    v_from = dt.date(2026, 12, 13)
    v_to = dt.date(2027, 12, 11)
    holidays = derive_slovak_public_holidays(v_from, v_to, TRNAVA_SAMPLE_LEGENDS)

    override_dates = {
        dt.date(2026, 12, 24) + dt.timedelta(days=offset)
        for offset in range((dt.date(2027, 1, 3) - dt.date(2026, 12, 24)).days + 1)
    }

    workday_dates = evaluate_trnava_service_dates(
        ("X",), v_from, v_to, TRNAVA_SAMPLE_LEGENDS, holidays, free_day_override_dates=override_dates
    )
    sat_dates = evaluate_trnava_service_dates(
        ("6",), v_from, v_to, TRNAVA_SAMPLE_LEGENDS, holidays, free_day_override_dates=override_dates
    )
    hol_dates = evaluate_trnava_service_dates(
        ("+",), v_from, v_to, TRNAVA_SAMPLE_LEGENDS, holidays, free_day_override_dates=override_dates
    )
    hol_ga = evaluate_trnava_service_dates(
        ("+", "ga"), v_from, v_to, TRNAVA_SAMPLE_LEGENDS, holidays, free_day_override_dates=override_dates
    )
    x_ce = evaluate_trnava_service_dates(
        ("X", "ce"), v_from, v_to, TRNAVA_SAMPLE_LEGENDS, holidays, free_day_override_dates=override_dates
    )

    # Inside 24.12.2026..3.1.2027: weekdays (28..31 Dec, 2 Jan) and Saturdays (26 Dec, 2 Jan) run in '+' regime
    for d in (
        dt.date(2026, 12, 28),
        dt.date(2026, 12, 29),
        dt.date(2026, 12, 30),
        dt.date(2026, 12, 31),
        dt.date(2027, 1, 2),
        dt.date(2027, 1, 3),
    ):
        assert d not in workday_dates
        assert d not in sat_dates
        assert d in hol_dates

    # Boundaries outside override behave normally: Wed 23.12.2026 & Mon 4.1.2027 are workdays
    assert dt.date(2026, 12, 23) in workday_dates
    assert dt.date(2027, 1, 4) in workday_dates
    assert dt.date(2027, 1, 4) not in hol_dates

    # Modifiers apply on top of the '+' override
    assert dt.date(2026, 12, 24) not in hol_ga
    assert dt.date(2026, 12, 31) not in hol_ga
    assert dt.date(2026, 12, 28) in hol_ga
    assert dt.date(2026, 12, 31) in x_ce


def test_timetable_pua_decoding_and_dwell_request_stop_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert decode_timetable_pua("\uf058\uf063\uf065\uf0e6") == "Xceæ"
    assert tokenize_trnava_timetable_symbols("6+ce") == ("6", "+", "ce")
    assert tokenize_trnava_timetable_symbols("Xgaæ") == ("X", "ga", "æ")
    assert format_slovak_route_title("BOGE - ŠROBÁROVA", extra_preserved_tokens=("BOGE",)) == "BOGE – Šrobárova"
    assert format_gtfs_time(1445) == "24:05:00"
    assert make_stop_id("F. Urbánka", prefix="tt_") == "tt_f_urbanka"

    # Minimal synthetic PDF fixture to exercise _parse_single_trnava_pdf end-to-end
    dummy_pdf = tmp_path / "207101.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(dummy_pdf)
    doc.close()

    synthetic_spans = [
        PdfSpan(20.0, 25.0, 180.0, 30.0, "RobotoCondensed", 8.0, "Licenčné číslo linky: 207101"),
        PdfSpan(32.0, 25.0, 180.0, 42.0, "RobotoCondensed", 8.0, "Platí od | Effective: 13. 12. 2026"),
        PdfSpan(55.0, 25.0, 200.0, 75.0, "RobotoCondensed-Bold", 16.0, "BOGE"),
        PdfSpan(95.0, 25.0, 90.0, 105.0, "RobotoCondensed", 7.5, "Zastávka"),
        PdfSpan(95.0, 180.0, 240.0, 105.0, "RobotoCondensed", 7.5, "Pracovný deň"),
        # Trip number 1 (direction 0) at xc=195
        PdfSpan(108.0, 190.0, 200.0, 118.0, "RobotoCondensed-Bold", 8.0, "1"),
        # PUA Timetable symbol 'X' + 'ce'
        PdfSpan(118.0, 188.0, 202.0, 128.0, "Timetable", 8.0, "\uf058\uf063\uf065"),
        # Stop 1: Šrobárova (origin)
        PdfSpan(140.0, 25.0, 80.0, 148.0, "RobotoCondensed", 7.5, "Šrobárova"),
        PdfSpan(140.0, 150.0, 165.0, 148.0, "RobotoCondensed", 7.0, "1"),
        PdfSpan(140.0, 186.0, 204.0, 148.0, "RobotoCondensed", 7.5, "07:00"),
        # Stop 2: F. Urbánka (prích. / odch. dwell + request stop glyph \uf0e6)
        PdfSpan(155.0, 18.0, 24.0, 163.0, "Timetable", 7.5, "\uf0e6"),
        PdfSpan(155.0, 25.0, 80.0, 163.0, "RobotoCondensed", 7.5, "F. Urbánka"),
        PdfSpan(155.0, 150.0, 165.0, 163.0, "RobotoCondensed", 7.0, "prích."),
        PdfSpan(155.0, 186.0, 204.0, 163.0, "RobotoCondensed", 7.5, "07:05"),
        PdfSpan(165.0, 25.0, 80.0, 173.0, "RobotoCondensed", 7.5, "F. Urbánka"),
        PdfSpan(165.0, 150.0, 165.0, 173.0, "RobotoCondensed", 7.0, "odch."),
        PdfSpan(165.0, 186.0, 204.0, 173.0, "RobotoCondensed", 7.5, "07:08"),
        # Stop 3: Skipped via 'K' glyph
        PdfSpan(180.0, 25.0, 80.0, 188.0, "RobotoCondensed", 7.5, "City Park"),
        PdfSpan(180.0, 150.0, 165.0, 188.0, "RobotoCondensed", 7.0, "1"),
        PdfSpan(180.0, 191.0, 199.0, 188.0, "Timetable", 7.5, "\uf04b"),
        # Stop 4: BOGE (terminus)
        PdfSpan(195.0, 25.0, 80.0, 203.0, "RobotoCondensed", 7.5, "BOGE"),
        PdfSpan(195.0, 150.0, 165.0, 203.0, "RobotoCondensed", 7.0, "1"),
        PdfSpan(195.0, 186.0, 204.0, 203.0, "RobotoCondensed", 7.5, "07:15"),
        # Legend & year-end footer prose
        PdfSpan(240.0, 25.0, 35.0, 250.0, "Timetable", 9.0, "\uf063\uf065"),
        PdfSpan(240.0, 42.0, 220.0, 250.0, "RobotoCondensed", 7.5, "premáva tiež 28.12.2026"),
        PdfSpan(
            260.0,
            25.0,
            400.0,
            270.0,
            "RobotoCondensed",
            7.0,
            "V období od 24. 12. 2026 do 3. 1. 2027 je prevádzka MHD Trnava zabezpečovaná v režime voľný deň/sviatok.",
        ),
    ]

    monkeypatch.setattr(gen_tt, "extract_page_spans", lambda _page: synthetic_spans)
    r_short, r_long, _sha, legends, free_dates, trips, _stops = _parse_single_trnava_pdf(dummy_pdf)

    assert r_short == "1"
    assert "BOGE" in r_long
    assert legends["ce"] == "premáva tiež 28.12.2026"
    assert dt.date(2026, 12, 24) in free_dates
    assert dt.date(2027, 1, 3) in free_dates
    assert len(free_dates) == 11

    assert len(trips) == 1
    trip = trips[0]
    assert trip.calendar_symbols == ("X", "ce")
    assert [st.stop_name for st in trip.stop_times] == ["Šrobárova", "F. Urbánka", "BOGE"]
    dwell_stop = trip.stop_times[1]
    assert dwell_stop.is_request_stop is True
    assert dwell_stop.arrival_min == 7 * 60 + 5
    assert dwell_stop.departure_min == 7 * 60 + 8


def test_trnava_osm_stop_resolution_and_road_router_synthetic(tmp_path: Path) -> None:
    synthetic_osm = {
        "elements": [
            {
                "type": "node",
                "id": 201,
                "lat": 48.38185,
                "lon": 17.58259,
                "tags": {"highway": "bus_stop", "name": "Šrobárova", "wheelchair": "yes"},
            },
            {
                "type": "node",
                "id": 202,
                "lat": 48.37151,
                "lon": 17.58079,
                "tags": {"public_transport": "platform", "name": "Ferka Urbánka"},
            },
            {
                "type": "node",
                "id": 203,
                "lat": 48.35459,
                "lon": 17.56590,
                "tags": {"highway": "bus_stop", "name": "BOGE"},
            },
            {
                "type": "way",
                "id": 600,
                "tags": {"highway": "secondary", "name": "Šrobárova"},
                "geometry": [
                    {"lat": 48.38185, "lon": 17.58259},
                    {"lat": 48.37151, "lon": 17.58079},
                    {"lat": 48.35459, "lon": 17.56590},
                ],
            },
        ]
    }
    cache_gz = tmp_path / "trnava_cache.json.gz"
    _write_osm_cache(cache_gz, _compact_osm_payload(synthetic_osm, bbox=TRNAVA_MHD_BBOX))
    reloaded = _read_osm_cache(cache_gz)

    stops = resolve_stops_from_osm(["Šrobárova", "F. Urbánka", "BOGE"], reloaded)
    assert stops["Šrobárova"].stop_id == "tt_srobarova"
    assert stops["Šrobárova"].wheelchair_boarding == 1
    assert stops["F. Urbánka"].stop_lat == pytest.approx(48.37151, abs=1e-4)

    trip = ParsedTrip(
        route_short_name="1",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X",),
        wheelchair_accessible=0,
        stop_times=(
            ParsedStopTime("Šrobárova", 420, 420, False),
            ParsedStopTime("F. Urbánka", 425, 428, True),
            ParsedStopTime("BOGE", 435, 435, False),
        ),
        headsign="BOGE",
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips([trip], stops, reloaded)
    assert 0 in trip_shapes
    assert trip_shapes[0].startswith("shp_tt_")
    assert len(shape_rows) >= 3


def test_committed_trnava_osm_cache_resolves_stops_and_shapes_offline() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cache_path = repo_root / "config" / "trnava_mhd_osm_cache.json.gz"
    assert cache_path.exists()

    payload = _read_osm_cache(cache_path)
    assert len(payload.get("elements", [])) > 1000
    router = _OsmRoadRouter(payload["elements"])
    assert len(router.segments) > 1000

    stops = resolve_stops_from_osm(
        ["Šrobárova", "F. Urbánka", "Viktoríniho nám.", "BOGE"],
        payload,
    )
    assert stops["F. Urbánka"].stop_id == "tt_f_urbanka"
    assert stops["Viktoríniho nám."].stop_id == "tt_viktoriniho_nam"

    trip = ParsedTrip(
        route_short_name="1",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X",),
        wheelchair_accessible=0,
        stop_times=(
            ParsedStopTime("Šrobárova", 420, 420, False),
            ParsedStopTime("F. Urbánka", 426, 426, True),
            ParsedStopTime("BOGE", 436, 436, False),
        ),
        headsign="BOGE",
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips([trip], stops, payload)
    assert 0 in trip_shapes
    assert len(shape_rows) >= 3
