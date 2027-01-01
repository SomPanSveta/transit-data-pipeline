"""Unit & integration tests for deterministic MHD Martin / Vrútky JSON + OSM -> GTFS generator."""

from __future__ import annotations

import datetime as dt
import json
import zipfile
from pathlib import Path

import pytest

from scripts.generate_martin_mhd_gtfs import (
    DEFAULT_CALENDAR_MARK_DEFS,
    MARTIN_MHD_BBOX,
    VALID_FROM,
    VALID_TO,
    _compute_day_type_base_dates,
    _evaluate_martin_trip_dates,
    _infer_terminal_target,
    _parse_minute_and_marks,
    _reconstruct_direction_chains,
    _resolve_day_type_map,
    build_osm_shapes_for_trips,
    generate_martin_mhd_gtfs,
    resolve_stops_from_osm,
)
from scripts.mhd_gtfs_common import (
    ParsedStopTime,
    ParsedTrip,
    _OsmRoadRouter,
    _compact_osm_payload,
    _read_osm_cache,
    _write_osm_cache,
    build_calendar_rows_from_service_dates,
    get_minedu_school_holidays_2026_2027,
)


def test_resolve_day_type_map_and_sparse_stations() -> None:
    # Transitive chain: d -> c -> b -> a
    dt_map = _resolve_day_type_map(
        {
            "dayTypeRef": {"d": "c", "c": "b", "b": "a"},
            "dayTypeEmpty": [],
        }
    )
    assert dt_map == {"a": "a", "b": "a", "c": "a", "d": "a"}

    # Skip dayTypeEmpty (and transitive target in dayTypeEmpty)
    dt_skip = _resolve_day_type_map(
        {
            "dayTypeRef": {"b": "a", "d": "c"},
            "dayTypeEmpty": ["c"],
        }
    )
    assert dt_skip == {"a": "a", "b": "a"}

    # Cycle guard
    with pytest.raises(ValueError, match="Cycle detected"):
        _resolve_day_type_map({"dayTypeRef": {"a": "b", "b": "a"}})

    # Sparse integer station keys ("0","1","2","3","5") ordered numerically
    dir_obj = {
        "marks": {},
        "stations": {
            "5": {"name": "Vrútky, žel. stanica", "times": {}},
            "2": {"name": "OC Turiec", "times": {"a": {"7": [15]}}},
            "0": {"name": "Martin, žel. stanica", "times": {"a": {"7": [5]}}},
            "10": {"name": "Vrútky, MsÚ", "times": {}},
            "3": {"name": "Ambra Pietra", "times": {"a": {"7": [20]}}},
            "1": {"name": "Martin, štadión", "times": {"a": {"7": [10]}}},
        },
    }
    chains = _reconstruct_direction_chains(dir_obj, "a")
    assert len(chains) == 1
    assert [(idx, name, t) for idx, name, t in chains[0]["stops"]] == [
        (0, "Martin, žel. stanica", 425),
        (1, "Martin, štadión", 430),
        (2, "OC Turiec", 435),
        (3, "Ambra Pietra", 440),
    ]


def test_zilina_school_holidays_and_mark_44_calendars() -> None:
    za_holidays = get_minedu_school_holidays_2026_2027("ZA", valid_from=VALID_FROM, valid_to=VALID_TO)
    # ZA spring break 15.2..19.2.2027
    assert dt.date(2027, 2, 15) in za_holidays
    assert dt.date(2027, 2, 19) in za_holidays
    assert dt.date(2027, 2, 22) not in za_holidays
    # Christmas, half-term, Easter, summer, autumn
    assert dt.date(2026, 12, 23) in za_holidays
    assert dt.date(2027, 2, 1) in za_holidays
    assert dt.date(2027, 3, 25) in za_holidays
    assert dt.date(2027, 7, 15) in za_holidays
    assert dt.date(2027, 10, 28) in za_holidays

    day_type_dates = _compute_day_type_base_dates(VALID_FROM, VALID_TO)
    # Spring break weekday -> 'b', not 'a'
    assert dt.date(2027, 2, 16) in day_type_dates["b"]
    assert dt.date(2027, 2, 16) not in day_type_dates["a"]
    # Regular school weekday -> 'a', not 'b'
    assert dt.date(2027, 2, 23) in day_type_dates["a"]
    assert dt.date(2027, 2, 23) not in day_type_dates["b"]
    # Public holiday (Three Kings) -> 'd'
    assert dt.date(2027, 1, 6) in day_type_dates["d"]
    assert dt.date(2027, 1, 6) not in day_type_dates["b"]

    # Mark '44': "premáva iba 24.12. a 31.12." on day_types ['b', 'd'] -> calendar_dates-only
    mark44_dates = _evaluate_martin_trip_dates(
        ["b", "d"], ("44",), day_type_dates, DEFAULT_CALENDAR_MARK_DEFS, VALID_FROM, VALID_TO
    )
    assert mark44_dates == {dt.date(2026, 12, 24), dt.date(2026, 12, 31)}

    cal_rows, exc_rows = build_calendar_rows_from_service_dates(
        {
            "SVC_SCHOOL": day_type_dates["a"],
            "SVC_44": mark44_dates,
        },
        VALID_FROM,
        VALID_TO,
    )
    assert [r["service_id"] for r in cal_rows] == ["SVC_SCHOOL"]
    svc44_dates = sorted(r["date"] for r in exc_rows if r["service_id"] == "SVC_44" and r["exception_type"] == 1)
    assert svc44_dates == ["20261224", "20261231"]


def test_mark_aware_chains_and_terminal_inference(tmp_path: Path) -> None:
    assert _parse_minute_and_marks(43, set()) == (43, (), ())
    assert _parse_minute_and_marks("45Z", {"Z"}) == (45, (), ("Z",))
    assert _parse_minute_and_marks("25 44 T", {"T", "44"}) == (25, ("44",), ("T",))

    # Two concurrent departures with different marks ('Z' vs '#') must not cross-link
    dir_obj = {
        "marks": {
            "Z": "premáva iba po zastávku OC Turiec",
            "#": "zachádza na Ambra Pietra",
        },
        "stations": {
            "0": {"name": "Martin, žel. stanica", "times": {"a": {"8": ["00Z", "02#"]}}},
            "1": {"name": "Martin, štadión", "times": {"a": {"8": ["05Z", "07#"]}}},
            "2": {"name": "OC Turiec", "times": {"a": {"8": ["12#"]}}},
            "3": {"name": "Ambra Pietra", "times": {}},
        },
    }
    chains = _reconstruct_direction_chains(dir_obj, "a")
    assert len(chains) == 2
    z_chain = next(c for c in chains if c["non_cal"] == ("Z",))
    hash_chain = next(c for c in chains if c["non_cal"] == ("#",))
    assert [s[1] for s in z_chain["stops"]] == ["Martin, žel. stanica", "Martin, štadión"]
    assert [s[1] for s in hash_chain["stops"]] == ["Martin, žel. stanica", "Martin, štadión", "OC Turiec"]

    st_keys = sorted(dir_obj["stations"].keys(), key=int)
    assert _infer_terminal_target(z_chain, st_keys, dir_obj["stations"], dir_obj["marks"], {"OC Turiec"}) == "OC Turiec"
    assert _infer_terminal_target(hash_chain, st_keys, dir_obj["stations"], dir_obj["marks"], set()) == "Ambra Pietra"

    # End-to-end lightweight JSON -> GTFS check using committed Martin OSM cache (offline)
    repo_root = Path(__file__).resolve().parent.parent
    cache_path = repo_root / "config" / "martin_mhd_osm_cache.json.gz"
    sample_json = tmp_path / "timetables.json"
    sample_json.write_text(
        json.dumps(
            {
                "version": "2026-12-14 22:08:52",
                "links": {
                    "1": {
                        "group": "mhd",
                        "directions": [
                            {
                                "dayTypeRef": {"b": "a", "c": "a", "d": "a"},
                                "dayTypeEmpty": [],
                                "marks": {"44": "premáva iba 24.12. a 31.12."},
                                "stations": {
                                    "0": {"name": "Martin, žel. stanica", "times": {"a": {"8": [0, "30 44"]}}},
                                    "1": {"name": "Martin, štadión", "times": {"a": {"8": [5, "35 44"]}}},
                                    "2": {"name": "OC Turiec", "times": {}},
                                },
                            },
                            {
                                "dayTypeRef": {"b": "a", "c": "a", "d": "a"},
                                "dayTypeEmpty": [],
                                "marks": {},
                                "stations": {
                                    "0": {"name": "OC Turiec", "times": {"a": {"9": [0]}}},
                                    "1": {"name": "Martin, štadión", "times": {"a": {"9": [6]}}},
                                    "2": {"name": "Martin, žel. stanica", "times": {}},
                                },
                            },
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    out_zip = tmp_path / "mhd_martin_test.zip"
    summary = generate_martin_mhd_gtfs(out_zip, source_path=sample_json, osm_cache_path=cache_path)
    assert summary["routes"] == 1
    assert summary["trips"] == 3
    with zipfile.ZipFile(out_zip) as zf:
        st_csv = zf.read("stop_times.txt").decode("utf-8")
        assert "mt_oc_turiec" in st_csv
        assert "08:11:00" in st_csv  # reverse-direction delta (6 min) inferred for OC Turiec terminal


def test_martin_osm_stop_resolution_and_shapes_offline(tmp_path: Path) -> None:
    synthetic_osm = {
        "elements": [
            {
                "type": "node",
                "id": 501,
                "lat": 49.0660,
                "lon": 18.9260,
                "tags": {"highway": "bus_stop", "name": "Martin, žel. stanica"},
            },
            {
                "type": "node",
                "id": 502,
                "lat": 49.07365,
                "lon": 18.92275,
                "tags": {"highway": "bus_stop", "name": "A. Pietra"},
            },
            {
                "type": "node",
                "id": 503,
                "lat": 49.08074,
                "lon": 18.92233,
                "tags": {"shop": "mall", "name": "OC Turiec"},
            },
            {
                "type": "way",
                "id": 900,
                "tags": {"highway": "secondary", "name": "Kollárova"},
                "geometry": [
                    {"lat": 49.0660, "lon": 18.9260},
                    {"lat": 49.07365, "lon": 18.92275},
                    {"lat": 49.08074, "lon": 18.92233},
                ],
            },
        ]
    }
    cache_gz = tmp_path / "martin_cache.json.gz"
    _write_osm_cache(cache_gz, _compact_osm_payload(synthetic_osm, bbox=MARTIN_MHD_BBOX))
    reloaded = _read_osm_cache(cache_gz)

    syn_stops = resolve_stops_from_osm(["Martin, žel. stanica", "Ambra Pietra", "OC Turiec"], reloaded)
    assert syn_stops["Ambra Pietra"].stop_id == "mt_ambra_pietra"
    assert syn_stops["OC Turiec"].stop_id == "mt_oc_turiec"

    # Committed cache (offline, zero network calls)
    repo_root = Path(__file__).resolve().parent.parent
    committed_cache = repo_root / "config" / "martin_mhd_osm_cache.json.gz"
    assert committed_cache.exists()
    payload = _read_osm_cache(committed_cache)
    assert len(payload.get("elements", [])) > 1000
    router = _OsmRoadRouter(payload["elements"])
    assert len(router.segments) > 1000

    stops = resolve_stops_from_osm(
        [
            "Martin, žel. stanica",
            "Ambra Pietra",
            "OC Turiec",
            "Bystrička, Breziny",
            "Vrútky, žel. stanica",
        ],
        payload,
    )
    assert stops["Ambra Pietra"].stop_id == "mt_ambra_pietra"
    assert stops["Bystrička, Breziny"].stop_id == "mt_bystricka_breziny"
    assert stops["Vrútky, žel. stanica"].stop_id == "mt_vrutky_zel_stanica"

    trip = ParsedTrip(
        route_short_name="1",
        trip_number="0_001",
        direction_id=0,
        calendar_symbols=(),
        wheelchair_accessible=0,
        stop_times=(
            ParsedStopTime("Martin, žel. stanica", 480, 480, False),
            ParsedStopTime("Ambra Pietra", 488, 488, False),
            ParsedStopTime("OC Turiec", 494, 494, False),
            ParsedStopTime("Vrútky, žel. stanica", 505, 505, False),
        ),
        headsign="Vrútky, žel. stanica",
    )
    trip_shapes, shape_rows = build_osm_shapes_for_trips([trip], stops, payload)
    assert 0 in trip_shapes
    assert trip_shapes[0].startswith("shp_mt_")
    assert len(shape_rows) >= 4
