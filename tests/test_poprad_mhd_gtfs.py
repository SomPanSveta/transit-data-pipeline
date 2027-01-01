"""Unit & integration tests for deterministic MHD Poprad PDF + OSM -> GTFS generator."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pymupdf
import pytest

import scripts.generate_poprad_mhd_gtfs as gen_pp
from scripts.generate_poprad_mhd_gtfs import (
    POPRAD_MHD_BBOX,
    _extract_poprad_legends,
    _infer_valid_to,
    _tokenize_f3_cell,
    build_osm_shapes_for_trips,
    discover_poprad_pdf_urls,
    parse_poprad_line_pdf,
    resolve_stops_from_osm,
)
from scripts.mhd_gtfs_common import (
    ParsedStopTime,
    ParsedTrip,
    PdfSpan,
    _OsmRoadRouter,
    _compact_osm_payload,
    _read_osm_cache,
    _write_osm_cache,
    derive_slovak_public_holidays,
    evaluate_service_dates,
    format_gtfs_time,
    make_stop_id,
    parse_slovak_date_list,
)


def test_discover_poprad_pdf_urls_filters_and_sorts() -> None:
    html = r"""
    <a href="https:\/\/sadpp.sk\/wp-content\/uploads\/2026\/12\/10.pdf">Linka 10</a>
    <a href="/wp-content/uploads/2026/12/2.pdf?v=2">Linka 2</a>
    <a href="https://sadpp.sk/wp-content/uploads/2026/12/1.pdf">Linka 1</a>
    <a href="https://sadpp.sk/wp-content/uploads/2026/06/074006.pdf">Old 6</a>
    <a href="https://sadpp.sk/wp-content/uploads/2026/10/074010.pdf">Old 10</a>
    <a href="https://sadpp.sk/wp-content/uploads/2026/12/Orientacna_schema_MHD.pdf">Schema</a>
    <a href="https://sadpp.sk/wp-content/uploads/2026/12/Tarifa_MHD_Poprad.pdf">Tarifa</a>
    <a href="https://sadpp.sk/wp-content/uploads/2026/12/Nakup_autobusov.pdf">Nakup</a>
    """
    urls = discover_poprad_pdf_urls(html)
    assert urls == [
        "https://sadpp.sk/wp-content/uploads/2026/12/1.pdf",
        "https://sadpp.sk/wp-content/uploads/2026/12/2.pdf?v=2",
        "https://sadpp.sk/wp-content/uploads/2026/12/10.pdf",
    ]


def test_poprad_transdata_legends_wrapped_dates_and_symbols() -> None:
    v_from = dt.date(2026, 12, 13)
    v_to = dt.date(2027, 12, 11)

    # Wrapped multi-line legend spans and asymmetric-year range
    legend_spans = [
        PdfSpan(500.0, 20.0, 120.0, 510.0, "F1", 7.0, "© TransData"),
        PdfSpan(515.0, 20.0, 250.0, 523.0, "F1", 7.0, "…- premáva v pracovné dni"),
        PdfSpan(524.0, 20.0, 250.0, 532.0, "F1", 7.0, "±- premáva v sobotu"),
        PdfSpan(533.0, 20.0, 250.0, 541.0, "F1", 7.0, "»- premáva v nedeľu a štátny sviatok"),
        PdfSpan(
            542.0,
            20.0,
            290.0,
            550.0,
            "F1",
            7.0,
            "ÇÂ- premáva od 13.12. do 22.12.2026, od 8.1. do 31.1.2027, od 28.10.",
        ),
        PdfSpan(550.0, 20.0, 200.0, 558.0, "F1", 7.0, "do 29.10.2027, od 30.10. do 11.12.2027"),
        PdfSpan(515.0, 320.0, 560.0, 523.0, "F1", 7.0, "ÇÇ- premáva od 23.12.2026 do 7.1.2027"),
        PdfSpan(524.0, 320.0, 560.0, 532.0, "F1", 7.0, "ş- zastávka na znamenie"),
        PdfSpan(533.0, 320.0, 560.0, 541.0, "F1", 7.0, "p1- pokračuje ako linka 2"),
    ]
    raw_defs, cal_defs = _extract_poprad_legends([legend_spans])
    assert "ş" in raw_defs
    assert "p1" in raw_defs
    assert "ş" not in cal_defs
    assert "p1" not in cal_defs
    assert "…" not in cal_defs
    assert "ÇÂ" in cal_defs and "do 29.10.2027" in cal_defs["ÇÂ"]
    assert _infer_valid_to(v_from, raw_defs) == dt.date(2027, 12, 11)
    assert _infer_valid_to(v_from, {}) == dt.date(2027, 12, 11)

    known_syms = tuple(sorted(raw_defs.keys(), key=len, reverse=True))
    assert _tokenize_f3_cell("…ÇÂp1", known_syms, "1.pdf") == ["…", "ÇÂ", "p1"]
    assert _tokenize_f3_cell("±»", known_syms, "1.pdf") == ["±", "»"]

    # Wrapped and asymmetric-year Slovak date range parsing
    wrapped_dates = parse_slovak_date_list(cal_defs["ÇÂ"], v_from, v_to)
    assert dt.date(2026, 12, 14) in wrapped_dates
    assert dt.date(2026, 12, 22) in wrapped_dates
    assert dt.date(2026, 12, 23) not in wrapped_dates
    assert dt.date(2027, 10, 28) in wrapped_dates
    assert dt.date(2027, 10, 29) in wrapped_dates
    # Must not bleed into 2027-12-14 (asymmetric year inferred 2026)
    assert dt.date(2027, 12, 14) not in wrapped_dates

    holidays = derive_slovak_public_holidays(v_from, v_to, cal_defs)
    school_days = evaluate_service_dates(("X", "ÇÂ"), v_from, v_to, cal_defs, holidays)
    holiday_days = evaluate_service_dates(("X", "ÇÇ"), v_from, v_to, cal_defs, holidays)
    wknd_days = evaluate_service_dates(("+", "6"), v_from, v_to, cal_defs, holidays)

    assert dt.date(2026, 12, 22) in school_days
    assert dt.date(2026, 12, 28) in holiday_days
    assert dt.date(2026, 12, 28) not in school_days
    assert dt.date(2027, 1, 6) in wknd_days
    assert dt.date(2027, 1, 6) not in holiday_days


def test_poprad_parse_line_pdf_request_stop_and_dwell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert format_gtfs_time(24 * 60 + 10) == "24:10:00"
    assert make_stop_id("Letisko Poprad-Tatry", prefix="pp_") == "pp_letisko_poprad_tatry"

    dummy_pdf = tmp_path / "1.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(dummy_pdf)
    doc.close()

    synthetic_spans = [
        PdfSpan(15.0, 20.0, 400.0, 28.0, "F1", 9.0, "074001 JUH, NEMOCNICA - LETISKO POPRAD-TATRY Platí od: 13.12.2026"),
        PdfSpan(50.0, 20.0, 45.0, 58.0, "F1", 7.5, "zóna"),
        PdfSpan(50.0, 50.0, 65.0, 58.0, "F1", 7.5, "Tč"),
        # Trip 1 column at xc=240
        PdfSpan(50.0, 235.0, 245.0, 58.0, "F1", 7.5, "1"),
        # F3 calendar symbols '…' + 'ÇÂ' + non-calendar 'p1'
        PdfSpan(62.0, 232.0, 248.0, 70.0, "F3", 7.5, "…ÇÂp1"),
        # Stop 1: Autobusová stanica (pr / od dwell)
        PdfSpan(80.0, 72.0, 170.0, 88.0, "F1", 7.5, "Autobusová stanica"),
        PdfSpan(80.0, 230.0, 238.0, 88.0, "F1", 7.5, "07"),
        PdfSpan(80.0, 241.0, 249.0, 88.0, "F1", 7.5, "00"),
        PdfSpan(90.0, 72.0, 170.0, 98.0, "F1", 7.5, "Autobusová stanica"),
        PdfSpan(90.0, 230.0, 238.0, 98.0, "F1", 7.5, "07"),
        PdfSpan(90.0, 241.0, 249.0, 98.0, "F1", 7.5, "03"),
        # Stop 2: SOŠ remesiel (request stop glyph 'ş' at x0 < stop.x0)
        PdfSpan(105.0, 62.0, 69.0, 113.0, "F3", 7.5, "ş"),
        PdfSpan(105.0, 72.0, 170.0, 113.0, "F1", 7.5, "SOŠ remesiel"),
        PdfSpan(105.0, 230.0, 238.0, 113.0, "F1", 7.5, "07"),
        PdfSpan(105.0, 241.0, 249.0, 113.0, "F1", 7.5, "08"),
        # Stop 3: Letisko Poprad-Tatry
        PdfSpan(120.0, 72.0, 180.0, 128.0, "F1", 7.5, "Letisko Poprad-Tatry"),
        PdfSpan(120.0, 230.0, 238.0, 128.0, "F1", 7.5, "07"),
        PdfSpan(120.0, 241.0, 249.0, 128.0, "F1", 7.5, "20"),
        # Footer + legend block
        PdfSpan(490.0, 20.0, 120.0, 498.0, "F1", 7.0, "© TransData"),
        PdfSpan(505.0, 20.0, 260.0, 513.0, "F1", 7.0, "…- premáva v pracovné dni"),
        PdfSpan(515.0, 20.0, 260.0, 523.0, "F1", 7.0, "ÇÂ- premáva od 13.12. do 22.12.2026"),
        PdfSpan(525.0, 20.0, 260.0, 533.0, "F1", 7.0, "ş- zastávka na znamenie"),
        PdfSpan(535.0, 20.0, 260.0, 543.0, "F1", 7.0, "p1- pokračuje ako linka 2"),
    ]

    monkeypatch.setattr(gen_pp, "extract_page_spans", lambda _page: synthetic_spans)
    vf, vt, r_short, r_long, cal_legs, trips, stop_names, _sha = parse_poprad_line_pdf(dummy_pdf)

    assert vf == dt.date(2026, 12, 13)
    assert vt == dt.date(2027, 12, 11)
    assert r_short == "1"
    assert "Juh, nemocnica" in r_long or "Juh, Nemocnica" in r_long
    assert "ÇÂ" in cal_legs
    assert "p1" not in cal_legs
    assert stop_names == {"Autobusová stanica", "SOŠ remesiel", "Letisko Poprad-Tatry"}

    assert len(trips) == 1
    trip = trips[0]
    assert trip.calendar_symbols == ("X", "ÇÂ")
    assert [st.stop_name for st in trip.stop_times] == [
        "Autobusová stanica",
        "SOŠ remesiel",
        "Letisko Poprad-Tatry",
    ]
    assert trip.stop_times[0].arrival_min == 7 * 60
    assert trip.stop_times[0].departure_min == 7 * 60 + 3
    assert trip.stop_times[1].is_request_stop is True
    assert trip.stop_times[2].is_request_stop is False


def test_poprad_osm_stop_resolution_and_shapes_synthetic(tmp_path: Path) -> None:
    synthetic_osm = {
        "elements": [
            {
                "type": "node",
                "id": 401,
                "lat": 49.05018,
                "lon": 20.30273,
                "tags": {"highway": "bus_stop", "name": "Nemocnica križovatka", "wheelchair": "yes"},
            },
            {
                "type": "node",
                "id": 402,
                "lat": 49.05408,
                "lon": 20.30943,
                "tags": {"name": "Stredná odborná škola remesiel a služieb"},
            },
            {
                "type": "node",
                "id": 403,
                "lat": 49.06869,
                "lon": 20.24794,
                "tags": {"name": "Terminál"},
            },
            {
                "type": "way",
                "id": 800,
                "tags": {"highway": "primary", "name": "Štefánikova"},
                "geometry": [
                    {"lat": 49.05018, "lon": 20.30273},
                    {"lat": 49.05408, "lon": 20.30943},
                    {"lat": 49.06869, "lon": 20.24794},
                ],
            },
        ]
    }
    cache_gz = tmp_path / "poprad_cache.json.gz"
    _write_osm_cache(cache_gz, _compact_osm_payload(synthetic_osm, bbox=POPRAD_MHD_BBOX))
    reloaded = _read_osm_cache(cache_gz)

    stops = resolve_stops_from_osm(
        ["Juh, nemocnica", "SOŠ remesiel", "Letisko Poprad-Tatry"],
        reloaded,
    )
    assert stops["Juh, nemocnica"].stop_id == "pp_juh_nemocnica"
    assert stops["Juh, nemocnica"].wheelchair_boarding == 1
    assert stops["SOŠ remesiel"].stop_id == "pp_sos_remesiel"
    assert stops["Letisko Poprad-Tatry"].stop_id == "pp_letisko_poprad_tatry"

    trip = ParsedTrip(
        route_short_name="1",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X",),
        wheelchair_accessible=0,
        stop_times=(
            ParsedStopTime("Juh, nemocnica", 420, 420, False),
            ParsedStopTime("SOŠ remesiel", 425, 425, True),
            ParsedStopTime("Letisko Poprad-Tatry", 440, 440, False),
        ),
        headsign="Letisko Poprad-Tatry",
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips([trip], stops, reloaded)
    assert 0 in trip_shapes
    assert trip_shapes[0].startswith("shp_pp_")
    assert len(shape_rows) >= 3


def test_committed_poprad_osm_cache_resolves_stops_and_shapes_offline() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cache_path = repo_root / "config" / "poprad_mhd_osm_cache.json.gz"
    assert cache_path.exists()

    payload = _read_osm_cache(cache_path)
    assert len(payload.get("elements", [])) > 1000
    router = _OsmRoadRouter(payload["elements"])
    assert len(router.segments) > 1000

    stops = resolve_stops_from_osm(
        ["Autobusová stanica", "Juh, nemocnica", "SOŠ remesiel", "Letisko Poprad-Tatry"],
        payload,
    )
    assert stops["Juh, nemocnica"].stop_id == "pp_juh_nemocnica"
    assert stops["SOŠ remesiel"].stop_id == "pp_sos_remesiel"
    assert stops["Letisko Poprad-Tatry"].stop_id == "pp_letisko_poprad_tatry"

    trip = ParsedTrip(
        route_short_name="1",
        trip_number="1",
        direction_id=0,
        calendar_symbols=("X",),
        wheelchair_accessible=0,
        stop_times=(
            ParsedStopTime("Autobusová stanica", 420, 420, False),
            ParsedStopTime("Juh, nemocnica", 425, 425, False),
            ParsedStopTime("SOŠ remesiel", 430, 430, True),
            ParsedStopTime("Letisko Poprad-Tatry", 445, 445, False),
        ),
        headsign="Letisko Poprad-Tatry",
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips([trip], stops, payload)
    assert 0 in trip_shapes
    assert len(shape_rows) >= 4
