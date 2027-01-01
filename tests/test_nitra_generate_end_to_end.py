"""End-to-end tests for the MHD Nitra generator orchestration (`generate_nitra_mhd_gtfs` + CLI).

The PDF parser and Overpass API are replaced by deterministic synthetic data, so the whole pipeline
(calendar evaluation -> OSM stop resolution -> shapes -> GTFS ZIP -> SQLite -> validator) runs offline.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import pytest

import scripts.generate_nitra_mhd_gtfs as nitra
from scripts.generate_nitra_mhd_gtfs import (
    NITRA_MHD_BBOX,
    ParsedStopTime,
    ParsedTimetableBook,
    ParsedTrip,
    _compact_osm_payload,
    _write_osm_cache,
)
from scripts.gtfs_to_sqlite import build_gtfs_sqlite
from scripts.validate_db import validate_database

LEGENDS: dict[str, str] = {
    "+": "premáva v nedeľu a v štátom uznaný deň pracovného pokoja",
    "X": "premáva v pracovné dni",
}

SYNTHETIC_OSM: dict[str, Any] = {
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

STOPS_OUT = (
    ParsedStopTime("Nitra, Štúrova", 480, 480, False),
    ParsedStopTime("Nitra, Andreja Hlinku, Centro", 486, 486, False),
    ParsedStopTime("Branč, OcÚ", 505, 505, True),
)
STOPS_BACK = (
    ParsedStopTime("Branč, OcÚ", 1020, 1020, False),
    ParsedStopTime("Nitra, Andreja Hlinku, Centro", 1038, 1038, False),
    ParsedStopTime("Nitra, Štúrova", 1044, 1044, False),
)


def _book() -> ParsedTimetableBook:
    return ParsedTimetableBook(
        valid_from=dt.date(2026, 12, 13),
        valid_to=dt.date(2027, 12, 11),
        pdf_sha256="ab" * 32,
        routes={"12": "Nitra – Branč"},
        legend_definitions=LEGENDS,
        route_wheelchair_all={"12": True},
        route_wheelchair_trips={},
        trips=[
            ParsedTrip("12", "1", 0, ("X",), 1, STOPS_OUT, "Branč, OcÚ"),
            ParsedTrip("12", "2", 1, ("+",), 0, STOPS_BACK, "Nitra, Štúrova"),
        ],
        stop_names=tuple(sorted({s.stop_name for s in STOPS_OUT})),
    )


@pytest.fixture
def offline_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    dummy_pdf = tmp_path / "Nitra-2026.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4 synthetic")
    cache = tmp_path / "nitra_osm_cache.json.gz"
    _write_osm_cache(cache, _compact_osm_payload(SYNTHETIC_OSM, bbox=NITRA_MHD_BBOX))
    monkeypatch.setattr(nitra, "parse_timetable_pdf", lambda _path: _book())
    return {"pdf": dummy_pdf, "cache": cache, "out": tmp_path / "out" / "mhd_nitra_gtfs.zip"}


def _read_table(zf: zipfile.ZipFile, name: str) -> list[dict[str, str]]:
    with zf.open(name) as fh:
        return list(csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig")))


def test_generate_nitra_end_to_end_produces_consistent_gtfs(offline_inputs: dict[str, Path]) -> None:
    summary = nitra.generate_nitra_mhd_gtfs(
        offline_inputs["out"],
        pdf_path=offline_inputs["pdf"],
        osm_cache_path=offline_inputs["cache"],
    )

    assert summary["routes"] == 1
    assert summary["trips"] == 2
    assert summary["stop_times"] == 6
    assert summary["stops"] == 3
    assert summary["valid_from"] == "2026-12-13"
    assert summary["valid_to"] == "2027-12-11"
    assert summary["trips_with_osm_shapes"] >= 1
    assert summary["shape_points"] >= 3

    with zipfile.ZipFile(offline_inputs["out"]) as zf:
        names = set(zf.namelist())
        assert {
            "agency.txt",
            "stops.txt",
            "routes.txt",
            "trips.txt",
            "stop_times.txt",
            "calendar.txt",
            "feed_info.txt",
            "shapes.txt",
        } <= names

        stops = {r["stop_id"]: r for r in _read_table(zf, "stops.txt")}
        services = {r["service_id"] for r in _read_table(zf, "calendar.txt")}
        shapes = {r["shape_id"] for r in _read_table(zf, "shapes.txt")}
        trips = _read_table(zf, "trips.txt")
        stop_times = _read_table(zf, "stop_times.txt")

        # Referential integrity between all generated tables
        assert {t["trip_id"] for t in trips} == {"MHD_NR_12_1", "MHD_NR_12_2"}
        assert all(t["service_id"] in services for t in trips)
        assert all(t["shape_id"] in shapes for t in trips if t["shape_id"])
        assert all(st["stop_id"] in stops for st in stop_times)
        assert {r["trip_headsign"] for r in trips} == {"Branč, OcÚ", "Nitra, Štúrova"}

        # First stop: boarding only; last stop: alighting only (pickup_type 1 = none)
        first = [st for st in stop_times if st["trip_id"] == "MHD_NR_12_1"]
        first.sort(key=lambda r: int(r["stop_sequence"]))
        assert first[0]["drop_off_type"] == "1"
        assert first[-1]["pickup_type"] == "1"
        assert first[0]["departure_time"] == "08:00:00"
        assert first[-1]["arrival_time"] == "08:25:00"


def test_generate_nitra_is_deterministic(offline_inputs: dict[str, Path], tmp_path: Path) -> None:
    a = nitra.generate_nitra_mhd_gtfs(
        tmp_path / "a.zip", pdf_path=offline_inputs["pdf"], osm_cache_path=offline_inputs["cache"]
    )
    b = nitra.generate_nitra_mhd_gtfs(
        tmp_path / "b.zip", pdf_path=offline_inputs["pdf"], osm_cache_path=offline_inputs["cache"]
    )
    assert a["zip_sha256"] == b["zip_sha256"]
    assert a["feed_version"] == b["feed_version"] == "20261213-" + ("ab" * 32)[:8]


def test_generated_nitra_zip_builds_and_validates_as_sqlite(offline_inputs: dict[str, Path]) -> None:
    nitra.generate_nitra_mhd_gtfs(
        offline_inputs["out"], pdf_path=offline_inputs["pdf"], osm_cache_path=offline_inputs["cache"]
    )
    db_path = offline_inputs["out"].parent / "nitra.db"
    build_gtfs_sqlite([offline_inputs["out"]], db_path, region_id="sk_nitra_test", timezone="Europe/Bratislava")

    result = validate_database(db_path, smoke_test_stop="Sturova", reference_date=dt.date(2027, 1, 1))
    assert result.ok, result.errors
    assert result.stats["quality"]["valid_coords_pct"] == 100.0
    assert result.stats["quality"]["headsign_coverage_pct"] == 100.0

    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM stop_times").fetchone()[0] == 6
    finally:
        conn.close()


def test_generate_nitra_fetches_and_caches_osm_when_cache_missing(
    offline_inputs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fresh_cache = tmp_path / "fresh" / "cache.json.gz"
    payload = _compact_osm_payload(SYNTHETIC_OSM, bbox=NITRA_MHD_BBOX)
    calls: list[dict[str, float]] = []

    def fake_fetch(bbox: dict[str, float]) -> dict[str, Any]:
        calls.append(bbox)
        return payload

    monkeypatch.setattr(nitra, "fetch_osm_bundle", fake_fetch)
    summary = nitra.generate_nitra_mhd_gtfs(
        offline_inputs["out"], pdf_path=offline_inputs["pdf"], osm_cache_path=fresh_cache
    )
    assert summary["trips"] == 2
    assert calls == [NITRA_MHD_BBOX]
    assert fresh_cache.exists()  # snapshot written for the next offline run


def test_generate_nitra_falls_back_to_cache_when_overpass_fails(
    offline_inputs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_fetch(_bbox: dict[str, float]) -> dict[str, Any]:
        raise RuntimeError("Overpass unreachable")

    monkeypatch.setattr(nitra, "fetch_osm_bundle", failing_fetch)
    summary = nitra.generate_nitra_mhd_gtfs(
        offline_inputs["out"],
        pdf_path=offline_inputs["pdf"],
        osm_cache_path=offline_inputs["cache"],
        refresh_osm_cache=True,
    )
    assert summary["stops"] == 3


def test_generate_nitra_raises_when_overpass_fails_without_cache(
    offline_inputs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def failing_fetch(_bbox: dict[str, float]) -> dict[str, Any]:
        raise RuntimeError("Overpass unreachable")

    monkeypatch.setattr(nitra, "fetch_osm_bundle", failing_fetch)
    with pytest.raises(RuntimeError, match="Overpass unreachable"):
        nitra.generate_nitra_mhd_gtfs(
            offline_inputs["out"],
            pdf_path=offline_inputs["pdf"],
            osm_cache_path=tmp_path / "missing_cache.json.gz",
        )


def test_generate_nitra_downloads_pdf_when_no_local_path(
    offline_inputs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    downloaded: list[str] = []

    def fake_download(url: str, dest: Path, **_kwargs: Any) -> None:
        downloaded.append(url)
        dest.write_bytes(b"%PDF-1.4 downloaded")

    monkeypatch.setattr(nitra, "download_pdf", fake_download)
    nitra.generate_nitra_mhd_gtfs(
        offline_inputs["out"], pdf_url="https://example.test/Nitra.pdf", osm_cache_path=offline_inputs["cache"]
    )
    assert downloaded == ["https://example.test/Nitra.pdf"]


def test_nitra_cli_prints_summary_json_and_returns_zero(
    offline_inputs: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    code = nitra.main(
        [
            "--output",
            str(offline_inputs["out"]),
            "--pdf-path",
            str(offline_inputs["pdf"]),
            "--osm-cache",
            str(offline_inputs["cache"]),
        ]
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["trips"] == 2
    assert offline_inputs["out"].exists()


@pytest.mark.parametrize(("validator_errors", "expected_code"), [(0, 0), (3, 1)])
def test_nitra_cli_exit_code_follows_gtfs_validator_errors(
    offline_inputs: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    validator_errors: int,
    expected_code: int,
) -> None:
    seen: dict[str, Any] = {}

    def fake_validator(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"errors": validator_errors, "warnings": 1}

    monkeypatch.setattr(nitra, "run_gtfs_validator", fake_validator)
    jar = tmp_path / "gtfs-validator-cli.jar"
    jar.write_bytes(b"jar")

    code = nitra.main(
        [
            "--output",
            str(offline_inputs["out"]),
            "--pdf-path",
            str(offline_inputs["pdf"]),
            "--osm-cache",
            str(offline_inputs["cache"]),
            "--validator-jar",
            str(jar),
        ]
    )
    assert code == expected_code
    assert seen["validator_jar_path"] == jar
    assert seen["gtfs_zip_path"] == offline_inputs["out"]
