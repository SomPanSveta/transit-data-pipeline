"""Unit and integration tests for OpenStreetMap route relation shapes enrichment."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from scripts.gtfs_to_sqlite import build_gtfs_sqlite
from scripts.osm_shapes_enricher import (
    DEFAULT_OVERPASS_URLS,
    build_overpass_query,
    enrich_sqlite_shapes_from_osm,
    extract_candidates_from_elements,
    extract_osm_refs,
    fetch_overpass_relations,
    haversine_m,
    is_compatible_route_type,
    match_pattern_to_candidates,
    normalize_route_ref,
    stitch_relation_ways,
)
from scripts.validate_db import validate_database
from tests.test_pipeline import make_gtfs_zip, sample_cz_sk_gtfs_files


def _geom(points: list[tuple[float, float]]) -> list[dict[str, float]]:
    return [{"lat": lat, "lon": lon} for lat, lon in points]


def _make_mock_post_response(
    payload: Any = None,
    *,
    status_code: int = 200,
    raw_Error: Exception | None = None,
) -> MagicMock:
    if raw_Error is not None:
        raise raw_Error
    resp = MagicMock()
    resp.status_code = status_code
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    else:
        resp.raise_for_status.return_value = None
    if isinstance(payload, Exception):
        resp.json.side_effect = payload
    else:
        resp.json.return_value = payload
    return resp


# ---------------------------------------------------------------------------
# 1. Ref normalization, mode compatibility & Overpass QL builder
# ---------------------------------------------------------------------------


def test_ref_normalization_and_extraction() -> None:
    assert normalize_route_ref(" 9 ") == "9"
    assert normalize_route_ref("r 9") == "R9"
    assert normalize_route_ref("n90") == "N90"
    assert normalize_route_ref(None) == ""
    assert extract_osm_refs("S2; s3 , R 9 ; S2") == ("S2", "S3", "R9")
    assert extract_osm_refs("") == ()


def test_mode_compatibility_including_brno_trolleybus_800() -> None:
    assert is_compatible_route_type("tram", 0)
    assert is_compatible_route_type("light_rail", 0)
    assert is_compatible_route_type("tram", 900)
    assert not is_compatible_route_type("tram", 3)

    assert is_compatible_route_type("train", 2)
    assert is_compatible_route_type("train", 106)
    assert not is_compatible_route_type("train", 3)

    # KORDIS JMK Brno uses extended GTFS 800 for trolleybuses; standard feeds use 11 or 3
    assert is_compatible_route_type("trolleybus", 800)
    assert is_compatible_route_type("trolleybus", 11)
    assert is_compatible_route_type("trolleybus", 3)
    assert not is_compatible_route_type("trolleybus", 0)

    assert is_compatible_route_type("bus", 3)
    assert is_compatible_route_type("bus", 700)
    assert not is_compatible_route_type("bus", 0)
    assert not is_compatible_route_type("bus", 2)
    assert not is_compatible_route_type("bus", 800)


def test_build_overpass_query_validates_bbox() -> None:
    bbox = {"min_lat": 48.61, "min_lon": 15.54, "max_lat": 49.64, "max_lon": 17.64}
    q = build_overpass_query(bbox, timeout_sec=45)
    assert '[out:json][timeout:45];' in q
    assert 'relation["type"="route"]["route"~"^(tram|trolleybus|bus|train|light_rail)$"](48.61,15.54,49.64,17.64);' in q
    assert "out geom;" in q
    assert len(DEFAULT_OVERPASS_URLS) >= 3

    with pytest.raises(ValueError, match="Invalid region bbox"):
        build_overpass_query({"min_lat": 50.0, "min_lon": 16.0, "max_lat": 49.0, "max_lon": 17.0})


# ---------------------------------------------------------------------------
# 2. Clean way stitching (reversed ways, first-way flip, platform/stop filtering)
# ---------------------------------------------------------------------------


def test_stitch_relation_ways_handles_reversed_first_and_middle_ways_and_filters_platforms() -> None:
    # True West -> East path along lat=49.1950 from lon 16.6000 -> 16.6300:
    # Way 0 is digitized BACKWARDS (16.6100 -> 16.6000)
    # Way 1 is forward (16.6100 -> 16.6200)
    # Way 2 is digitized BACKWARDS (16.6300 -> 16.6200)
    # Platform & stop members sit off to the side and must be ignored.
    members = [
        {"type": "node", "role": "stop", "lat": 49.1950, "lon": 16.6010},
        {
            "type": "way",
            "role": "platform",
            "geometry": _geom([(49.1999, 16.6000), (49.1999, 16.6050)]),
        },
        {
            "type": "way",
            "role": "platform_entry_only",
            "geometry": _geom([(49.1988, 16.6100), (49.1988, 16.6120)]),
        },
        {
            "type": "way",
            "role": "stop_position",
            "geometry": _geom([(49.1977, 16.6200), (49.1977, 16.6210)]),
        },
        {
            "type": "way",
            "role": "",
            "geometry": _geom([(49.1950, 16.6100), (49.1950, 16.6050), (49.1950, 16.6000)]),
        },
        {
            "type": "way",
            "role": "",
            "geometry": _geom([(49.1950, 16.6100), (49.1950, 16.6150), (49.1950, 16.6200)]),
        },
        {
            "type": "way",
            "role": "",
            "geometry": _geom([(49.1950, 16.6300), (49.1950, 16.6250), (49.1950, 16.6200)]),
        },
    ]

    stitched = stitch_relation_ways(members)
    expected_lons = [16.6000, 16.6050, 16.6100, 16.6150, 16.6200, 16.6250, 16.6300]
    assert len(stitched) == len(expected_lons)
    assert [round(lon, 4) for _, lon in stitched] == expected_lons
    assert all(abs(lat - 49.1950) < 1e-6 for lat, _ in stitched)


def test_stitch_relation_ways_heals_out_of_order_split_way_without_long_jump() -> None:
    # Editor split middle way (16.610 -> 16.620) and appended it at the end of members
    members = [
        {"type": "way", "role": "", "geometry": _geom([(49.1950, 16.6000), (49.1950, 16.6100)])},
        {"type": "way", "role": "", "geometry": _geom([(49.1950, 16.6200), (49.1950, 16.6300)])},
        {"type": "way", "role": "", "geometry": _geom([(49.1950, 16.6200), (49.1950, 16.6100)])},
    ]
    stitched = stitch_relation_ways(members)
    assert [round(lon, 4) for _, lon in stitched] == [16.6000, 16.6100, 16.6200, 16.6300]

    # Unconnected spur 10 km away must NOT create a 10 km jump line across the map
    branched_members = [
        {"type": "way", "role": "", "geometry": _geom([(49.1950, 16.6000), (49.1950, 16.6100)])},
        {"type": "way", "role": "", "geometry": _geom([(49.1950, 16.6100), (49.1950, 16.6250)])},
        {"type": "way", "role": "", "geometry": _geom([(49.3000, 16.8000), (49.3000, 16.8050)])},
    ]
    primary = stitch_relation_ways(branched_members)
    assert [round(lon, 4) for _, lon in primary] == [16.6000, 16.6100, 16.6250]


# ---------------------------------------------------------------------------
# 3. Direction matching, terminal loop trimming & regional disambiguation
# ---------------------------------------------------------------------------


def _sample_tram9_elements() -> list[dict[str, Any]]:
    """Synthetic Brno Tram 9 forward & reverse relations with terminal loops + unrelated Olomouc line 9."""
    # Forward relation 384540: depot loop at west (16.590 -> 16.595) -> stops at 16.600, 16.6083 (Nám. Svobody),
    # 16.620, 16.630 -> terminal loop overshoot at east (16.630 -> 16.638)
    fwd_pts = [
        (49.1952, 16.5900),
        (49.1952, 16.5950),
        (49.1952, 16.6000),
        (49.1952, 16.6040),
        (49.1952, 16.6083),  # Náměstí Svobody
        (49.1952, 16.6140),
        (49.1952, 16.6200),
        (49.1952, 16.6250),
        (49.1952, 16.6300),
        (49.1952, 16.6350),
        (49.1952, 16.6380),
    ]
    rev_pts = list(reversed(fwd_pts))

    # Unrelated same-numbered tram/bus line "9" 60 km away (Olomouc)
    olomouc_pts = [
        (49.5938, 17.2500),
        (49.5938, 17.2600),
        (49.5938, 17.2700),
        (49.5938, 17.2800),
    ]

    return [
        {
            "type": "relation",
            "id": 999999,
            "tags": {"type": "route", "route": "tram", "ref": "9"},
            "members": [{"type": "way", "role": "", "geometry": _geom(olomouc_pts)}],
        },
        {
            "type": "relation",
            "id": 384540,
            "tags": {"type": "route", "route": "tram", "ref": "9"},
            "members": [{"type": "way", "role": "", "geometry": _geom(fwd_pts)}],
        },
        {
            "type": "relation",
            "id": 5329879,
            "tags": {"type": "route", "route": "tram", "ref": "9"},
            "members": [{"type": "way", "role": "", "geometry": _geom(rev_pts)}],
        },
    ]


def test_direction_matching_and_terminal_trimming() -> None:
    elements = _sample_tram9_elements()
    candidates = extract_candidates_from_elements(elements)
    assert len(candidates) == 3

    # GTFS stops slightly offset (~12 m north) from track centerline, between lon 16.6000 and 16.6300
    fwd_stops = [
        (49.19530, 16.6000),
        (49.19530, 16.6083),
        (49.19530, 16.6200),
        (49.19530, 16.6300),
    ]
    rev_stops = list(reversed(fwd_stops))

    fwd_match = match_pattern_to_candidates(fwd_stops, gtfs_route_type=0, candidates=candidates)
    assert fwd_match is not None
    assert fwd_match.relation_id == "384540"
    assert fwd_match.median_dist_m < 25.0
    # Confirm terminal loops (< 16.6000 and > 16.6300) were trimmed off cleanly!
    assert fwd_match.trimmed_coords[0] == (49.1952, 16.6)
    assert fwd_match.trimmed_coords[-1] == (49.1952, 16.63)
    assert all(16.6000 <= lon <= 16.6300 for _, lon in fwd_match.trimmed_coords)

    rev_match = match_pattern_to_candidates(rev_stops, gtfs_route_type=0, candidates=candidates)
    assert rev_match is not None
    assert rev_match.relation_id == "5329879"
    assert rev_match.trimmed_coords[0] == (49.1952, 16.63)
    assert rev_match.trimmed_coords[-1] == (49.1952, 16.6)


def test_opposite_direction_and_distant_same_ref_never_misassign() -> None:
    # Only the forward West->East relation (384540) and Olomouc relation (999999) exist
    only_fwd_elements = [el for el in _sample_tram9_elements() if el["id"] != 5329879]
    candidates = extract_candidates_from_elements(only_fwd_elements)

    # Reverse East->West GTFS trip MUST NOT mis-assign to the forward West->East polyline
    rev_stops = [
        (49.19530, 16.6300),
        (49.19530, 16.6200),
        (49.19530, 16.6083),
        (49.19530, 16.6000),
    ]
    assert match_pattern_to_candidates(rev_stops, gtfs_route_type=0, candidates=candidates) is None

    # Unrelated Brno stops 5 km south with ref="9" MUST NOT match either polyline
    unrelated_stops = [
        (49.1400, 16.6000),
        (49.1400, 16.6100),
        (49.1400, 16.6200),
    ]
    assert match_pattern_to_candidates(unrelated_stops, gtfs_route_type=0, candidates=candidates) is None

    # Incompatible mode (GTFS train route_type=2 vs OSM tram) MUST NOT match
    fwd_stops = list(reversed(rev_stops))
    assert match_pattern_to_candidates(fwd_stops, gtfs_route_type=2, candidates=candidates) is None


def test_ptv1_bidirectional_relation_supports_both_directions() -> None:
    ptv1_element = {
        "type": "relation",
        "id": 109001,
        "tags": {
            "type": "route",
            "route": "bus",
            "ref": "109",
            "public_transport:version": "1",
        },
        "members": [
            {"type": "way", "role": "", "geometry": _geom([(49.10, 16.60), (49.10, 16.62), (49.10, 16.65)])},
        ],
    }
    candidates = extract_candidates_from_elements([ptv1_element])
    assert len(candidates) == 2

    fwd_stops = [(49.1001, 16.60), (49.1001, 16.62), (49.1001, 16.65)]
    rev_stops = list(reversed(fwd_stops))

    m_fwd = match_pattern_to_candidates(fwd_stops, gtfs_route_type=3, candidates=candidates)
    m_rev = match_pattern_to_candidates(rev_stops, gtfs_route_type=3, candidates=candidates)
    assert m_fwd is not None and m_fwd.trimmed_coords[0][1] == 16.60
    assert m_rev is not None and m_rev.trimmed_coords[0][1] == 16.65


# ---------------------------------------------------------------------------
# 4. Overpass mirror fallback & SQLite end-to-end enrichment + resilience
# ---------------------------------------------------------------------------


def test_fetch_overpass_relations_mirror_fallback_and_failure() -> None:
    bbox = {"min_lat": 48.61, "min_lon": 15.54, "max_lat": 49.64, "max_lon": 17.64}
    mirrors = ("https://mirror1.test/api", "https://mirror2.test/api", "https://mirror3.test/api")

    # Mirror 1 returns HTTP 504, Mirror 2 returns Overpass soft-200 timeout remark, Mirror 3 succeeds
    session = MagicMock(spec=requests.Session)
    session.post.side_effect = [
        _make_mock_post_response(status_code=504),
        _make_mock_post_response({"elements": [], "remark": "runtime error: Query timed out"}),
        _make_mock_post_response({"elements": _sample_tram9_elements()}),
    ]

    elems = fetch_overpass_relations(
        bbox,
        overpass_urls=mirrors,
        session=session,
        max_rounds=1,
        backoff_sec=0.0,
    )
    assert len(elems) == 3
    assert session.post.call_count == 3

    # All mirrors fail -> raises RuntimeError
    fail_session = MagicMock(spec=requests.Session)
    fail_session.post.side_effect = requests.ConnectionError("DNS unreachable")
    with pytest.raises(RuntimeError, match="All Overpass API mirrors failed"):
        fetch_overpass_relations(
            bbox,
            overpass_urls=("https://mirror1.test/api", "https://mirror2.test/api"),
            session=fail_session,
            max_rounds=2,
            backoff_sec=0.0,
        )
    assert fail_session.post.call_count == 4


def _gtfs_files_without_shapes() -> dict[str, str]:
    files = sample_cz_sk_gtfs_files()
    del files["shapes.txt"]
    files["stops.txt"] = (
        "stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station,platform_code,zone_id,wheelchair_boarding\n"
        "S_WEST,Západ,49.19530,16.60000,0,,,100,1\n"
        "S_NAM,Náměstí Svobody,49.19530,16.60830,0,,,100,1\n"
        "S_HLAVNI,Hlavní nádraží,49.19530,16.62000,0,,,100,1\n"
        "S_EAST,Juliánov,49.19530,16.63000,0,,,100,1\n"
    )
    files["routes.txt"] = (
        "route_id,agency_id,route_short_name,route_long_name,route_type,route_color,route_text_color\n"
        "L9D99,DPMB,9,Čertova rokle - Juliánov,0,E30613,FFFFFF\n"
    )
    files["trips.txt"] = (
        "route_id,service_id,trip_id,trip_headsign,direction_id,block_id,shape_id,wheelchair_accessible,bikes_allowed\n"
        "L9D99,SVC_WK,T9_FWD,Juliánov,0,B1,,1,1\n"
        "L9D99,SVC_WK,T9_REV,Čertova rokle,1,B2,,1,1\n"
    )
    files["stop_times.txt"] = (
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type\n"
        "T9_FWD,08:00:00,08:00:30,S_WEST,1,0,0\n"
        "T9_FWD,08:04:00,08:04:30,S_NAM,2,0,0\n"
        "T9_FWD,08:08:00,08:08:30,S_HLAVNI,3,0,0\n"
        "T9_FWD,08:12:00,08:12:30,S_EAST,4,0,0\n"
        "T9_REV,09:00:00,09:00:30,S_EAST,1,0,0\n"
        "T9_REV,09:04:00,09:04:30,S_HLAVNI,2,0,0\n"
        "T9_REV,09:08:00,09:08:30,S_NAM,3,0,0\n"
        "T9_REV,09:12:00,09:12:30,S_WEST,4,0,0\n"
    )
    files["transfers.txt"] = "from_stop_id,to_stop_id,transfer_type,min_transfer_time\n"
    return files


def test_build_gtfs_sqlite_enriches_shapes_and_passes_validation(tmp_path: Path) -> None:
    gtfs_zip = make_gtfs_zip(tmp_path / "brno_no_shapes.zip", _gtfs_files_without_shapes())
    out_db = tmp_path / "brno.db"
    out_gz = tmp_path / "brno.db.gz"
    bbox = {"min_lat": 48.61, "min_lon": 15.54, "max_lat": 49.64, "max_lon": 17.64}

    osm_session = MagicMock(spec=requests.Session)
    osm_session.post.return_value = _make_mock_post_response({"elements": _sample_tram9_elements()})

    result = build_gtfs_sqlite(
        gtfs_zip_path=gtfs_zip,
        output_db_path=out_db,
        region_id="cz_brno_jmk",
        timezone="Europe/Prague",
        output_gz_path=out_gz,
        enrich_osm_shapes=True,
        bbox=bbox,
        overpass_urls=("https://overpass.test/api/interpreter",),
        osm_session=osm_session,
    )

    assert result.counts["shapes"] > 0
    val = validate_database(out_gz, smoke_test_stop="Hlavni nadrazi", reference_date=dt.date(2026, 6, 1))
    assert val.ok, val.errors

    conn = sqlite3.connect(str(out_db))
    try:
        fwd_shape = conn.execute("SELECT shape_id FROM trips WHERE trip_id='T9_FWD';").fetchone()[0]
        rev_shape = conn.execute("SELECT shape_id FROM trips WHERE trip_id='T9_REV';").fetchone()[0]
        assert fwd_shape is not None and fwd_shape.startswith("osm_384540_")
        assert rev_shape is not None and rev_shape.startswith("osm_5329879_")
        assert fwd_shape != rev_shape

        fwd_pts = conn.execute(
            "SELECT shape_pt_sequence, shape_pt_lat, shape_pt_lon, shape_dist_traveled "
            "FROM shapes WHERE shape_id=? ORDER BY shape_pt_sequence;",
            (fwd_shape,),
        ).fetchall()
        assert len(fwd_pts) >= 4
        assert fwd_pts[0][0] == 1
        assert fwd_pts[0][3] == 0.0
        assert fwd_pts[-1][3] > 1500.0
        # Verify Náměstí Svobody (49.1952, 16.6083) is within <25 m of stored offline shape
        min_nam_dist = min(haversine_m((49.1952, 16.6083), (lat, lon)) for _, lat, lon, _ in fwd_pts)
        assert min_nam_dist < 25.0
    finally:
        conn.close()


def test_build_gtfs_sqlite_preserves_existing_official_shapes_untouched(tmp_path: Path) -> None:
    gtfs_zip = make_gtfs_zip(tmp_path / "with_official_shapes.zip", sample_cz_sk_gtfs_files())
    out_db = tmp_path / "official.db"
    bbox = {"min_lat": 48.61, "min_lon": 15.54, "max_lat": 49.64, "max_lon": 17.64}

    osm_session = MagicMock(spec=requests.Session)
    osm_session.post.side_effect = AssertionError("Overpass must NOT be called when official shapes.txt exists")

    result = build_gtfs_sqlite(
        gtfs_zip_path=gtfs_zip,
        output_db_path=out_db,
        region_id="cz_brno_jmk",
        enrich_osm_shapes=True,
        bbox=bbox,
        osm_session=osm_session,
    )
    assert result.counts["shapes"] == 3
    conn = sqlite3.connect(str(out_db))
    try:
        shape_ids = {r[0] for r in conn.execute("SELECT DISTINCT shape_id FROM shapes;").fetchall()}
        assert shape_ids == {"SH1"}
    finally:
        conn.close()


def test_build_gtfs_sqlite_graceful_nonfatal_fallback_when_overpass_down(tmp_path: Path) -> None:
    gtfs_zip = make_gtfs_zip(tmp_path / "brno_no_shapes.zip", _gtfs_files_without_shapes())
    out_db = tmp_path / "brno_fallback.db"
    out_gz = tmp_path / "brno_fallback.db.gz"
    bbox = {"min_lat": 48.61, "min_lon": 15.54, "max_lat": 49.64, "max_lon": 17.64}

    down_session = MagicMock(spec=requests.Session)
    down_session.post.side_effect = requests.Timeout("Overpass 45s timeout at 02:00 UTC")

    # Directly test enrich_sqlite_shapes_from_osm with 0s backoff + full build_gtfs_sqlite resilience
    result = build_gtfs_sqlite(
        gtfs_zip_path=gtfs_zip,
        output_db_path=out_db,
        region_id="cz_brno_jmk",
        output_gz_path=out_gz,
        enrich_osm_shapes=True,
        bbox=bbox,
        overpass_urls=("https://down1.test/api",),
        osm_session=down_session,
    )
    assert result.counts["shapes"] == 0
    val = validate_database(out_gz, smoke_test_stop="Hlavni nadrazi", reference_date=dt.date(2026, 6, 1))
    assert val.ok, val.errors

    conn = sqlite3.connect(str(out_db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM shapes;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM trips WHERE shape_id IS NOT NULL;").fetchone()[0] == 0
        # Also verify direct call with backoff_sec=0 returns empty summary cleanly
        summary = enrich_sqlite_shapes_from_osm(
            conn,
            bbox,
            region_id="cz_brno_jmk",
            overpass_urls=("https://down1.test/api", "https://down2.test/api"),
            session=down_session,
            max_rounds=1,
            backoff_sec=0.0,
        )
        assert summary.shapes_inserted == 0
    finally:
        conn.close()


def test_regions_json_enables_osm_shapes_for_brno() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cfg = json.loads((repo_root / "config" / "regions.json").read_text(encoding="utf-8"))
    brno = next(r for r in cfg["regions"] if r["id"] == "cz_brno_jmk")
    assert brno.get("enrich_osm_shapes") is True


def test_short_turn_trip_trims_to_intermediate_terminals() -> None:
    elements = _sample_tram9_elements()
    candidates = extract_candidates_from_elements(elements)

    # Short-turn trip serving only middle stops (16.6083 -> 16.6200)
    short_turn_stops = [
        (49.19530, 16.6083),
        (49.19530, 16.6140),
        (49.19530, 16.6200),
    ]
    match = match_pattern_to_candidates(short_turn_stops, gtfs_route_type=0, candidates=candidates)
    assert match is not None
    assert match.relation_id == "384540"
    assert match.trimmed_coords[0] == (49.1952, 16.6083)
    assert match.trimmed_coords[-1] == (49.1952, 16.62)

