"""End-to-end (offline) tests for the Trenčín, Trnava, Banská Bystrica and Poprad MHD generators.

Each city's PDF parser is replaced by a deterministic synthetic timetable book, while the *committed* OSM
snapshot (`config/<city>_mhd_osm_cache.json.gz`) is used for real stop resolution and road-network shapes. This
exercises the whole orchestration: calendars -> stops -> shapes -> GTFS ZIP -> SQLite -> validator -> CLI.
"""

from __future__ import annotations

import csv
import datetime as dt
import importlib
import io
import json
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from scripts.gtfs_to_sqlite import build_gtfs_sqlite
from scripts.validate_db import validate_database

REPO_ROOT = Path(__file__).resolve().parent.parent

LEGENDS: dict[str, str] = {
    "+": "premáva v nedeľu a v štátom uznaný deň pracovného pokoja",
    "X": "premáva v pracovné dni",
}


@dataclass(frozen=True)
class CitySpec:
    key: str
    prefix: str  # GTFS id prefix, e.g. MHD_TN
    stops: tuple[str, str, str]  # three real stops resolvable from the committed OSM snapshot
    smoke_stop: str  # ASCII query for the FTS smoke test
    parse_attr: str
    parse_result: Callable[[Any], Any]  # wraps the book into the parser's real return shape
    uses_pdf_path: bool  # Trenčín takes --pdf-path, the others --source-dir
    dummy_pdf_name: str  # file name matched by the city's local-PDF glob
    route_types: dict[str, int] | None = None
    route_agencies: dict[str, str] | None = None


CITIES: tuple[CitySpec, ...] = (
    CitySpec(
        key="trencin",
        prefix="MHD_TN",
        stops=("Sihoť IV", "Legionárska", "Ivana Krasku"),
        smoke_stop="Legionarska",
        parse_attr="parse_timetable_pdf",
        parse_result=lambda book: book,
        uses_pdf_path=True,
        dummy_pdf_name="Trencin-2027.pdf",
    ),
    CitySpec(
        key="trnava",
        prefix="MHD_TT",
        stops=("Šrobárova", "F. Urbánka", "BOGE"),
        smoke_stop="Srobarova",
        parse_attr="parse_trnava_timetable_pdfs",
        parse_result=lambda book: (book, set()),
        uses_pdf_path=False,
        dummy_pdf_name="2071_test.pdf",
    ),
    CitySpec(
        key="banska_bystrica",
        prefix="MHD_BB",
        stops=("Železničná stanica", "Námestie Štefana Moysesa", "Švermova, Europa SC"),
        smoke_stop="Zeleznicna",
        parse_attr="parse_banska_bystrica_pdfs",
        parse_result=lambda book: (book, {"12": 11}, {"12": "DPMBB"}),
        uses_pdf_path=False,
        dummy_pdf_name="lV_06011_test.pdf",
    ),
    CitySpec(
        key="poprad",
        prefix="MHD_PP",
        stops=("Autobusová stanica", "Juh, nemocnica", "Letisko Poprad-Tatry"),
        smoke_stop="Autobusova",
        parse_attr="parse_timetable_pdfs",
        parse_result=lambda book: book,
        uses_pdf_path=False,
        dummy_pdf_name="1.pdf",
    ),
)


def _module(spec: CitySpec) -> ModuleType:
    return importlib.import_module(f"scripts.generate_{spec.key}_mhd_gtfs")


def _generate_fn(spec: CitySpec) -> Callable[..., dict[str, Any]]:
    return getattr(_module(spec), f"generate_{spec.key}_mhd_gtfs")


def _book(spec: CitySpec) -> Any:
    mod = _module(spec)
    a, b, c = spec.stops
    out = (
        mod.ParsedStopTime(a, 480, 480, False),
        mod.ParsedStopTime(b, 486, 486, False),
        mod.ParsedStopTime(c, 505, 505, True),
    )
    back = (
        mod.ParsedStopTime(c, 1020, 1020, False),
        mod.ParsedStopTime(b, 1038, 1038, False),
        mod.ParsedStopTime(a, 1044, 1044, False),
    )
    return mod.ParsedTimetableBook(
        valid_from=dt.date(2026, 12, 13),
        valid_to=dt.date(2027, 12, 11),
        pdf_sha256="cd" * 32,
        routes={"12": "Test – Okruh"},
        legend_definitions=LEGENDS,
        route_wheelchair_all={"12": True},
        route_wheelchair_trips={},
        trips=[
            mod.ParsedTrip("12", "1", 0, ("X",), 1, out, c),
            mod.ParsedTrip("12", "2", 1, ("+",), 0, back, a),
        ],
        stop_names=tuple(sorted({a, b, c})),
    )


@pytest.fixture(params=CITIES, ids=lambda s: s.key)
def city(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    spec: CitySpec = request.param
    mod = _module(spec)
    book = _book(spec)
    monkeypatch.setattr(mod, spec.parse_attr, lambda *_a, **_k: spec.parse_result(book))

    src_dir = tmp_path / "pdfs"
    src_dir.mkdir()
    pdf = src_dir / spec.dummy_pdf_name
    pdf.write_bytes(b"%PDF-1.4 synthetic")

    cache = REPO_ROOT / "config" / f"{spec.key}_mhd_osm_cache.json.gz"
    assert cache.exists(), f"committed OSM snapshot missing for {spec.key}"

    def run(out_zip: Path) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"osm_cache_path": cache}
        if spec.uses_pdf_path:
            kwargs["pdf_path"] = pdf
        else:
            kwargs["source_paths"] = [pdf]
        return _generate_fn(spec)(out_zip, **kwargs)

    return {"spec": spec, "module": mod, "run": run, "src_dir": src_dir, "pdf": pdf, "cache": cache, "out": tmp_path / "o" / "x.zip"}


def _table(zf: zipfile.ZipFile, name: str) -> list[dict[str, str]]:
    with zf.open(name) as fh:
        return list(csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig")))


def test_generator_end_to_end_is_consistent_and_deterministic(city: dict[str, Any], tmp_path: Path) -> None:
    spec: CitySpec = city["spec"]
    summary = city["run"](city["out"])

    assert summary["routes"] == 1
    assert summary["trips"] == 2
    assert summary["stop_times"] == 6
    assert summary["stops"] == 3
    assert summary["valid_from"] == "2026-12-13"
    assert summary["valid_to"] == "2027-12-11"
    assert summary["trips_with_osm_shapes"] >= 1

    with zipfile.ZipFile(city["out"]) as zf:
        assert {
            "agency.txt",
            "stops.txt",
            "routes.txt",
            "trips.txt",
            "stop_times.txt",
            "calendar.txt",
            "feed_info.txt",
            "shapes.txt",
        } <= set(zf.namelist())
        stops = {r["stop_id"] for r in _table(zf, "stops.txt")}
        services = {r["service_id"] for r in _table(zf, "calendar.txt")}
        shapes = {r["shape_id"] for r in _table(zf, "shapes.txt")}
        agencies = {r["agency_id"] for r in _table(zf, "agency.txt")}
        routes = _table(zf, "routes.txt")
        trips = _table(zf, "trips.txt")
        stop_times = _table(zf, "stop_times.txt")

        assert {t["trip_id"] for t in trips} == {f"{spec.prefix}_12_1", f"{spec.prefix}_12_2"}
        assert all(t["service_id"] in services for t in trips)
        assert all(t["shape_id"] in shapes for t in trips if t["shape_id"])
        assert all(st["stop_id"] in stops for st in stop_times)
        assert all(r["agency_id"] in agencies for r in routes)

        first = sorted(
            (st for st in stop_times if st["trip_id"] == f"{spec.prefix}_12_1"),
            key=lambda r: int(r["stop_sequence"]),
        )
        assert first[0]["departure_time"] == "08:00:00"
        assert first[-1]["arrival_time"] == "08:25:00"
        assert first[0]["drop_off_type"] == "1"  # cannot alight at the first stop
        assert first[-1]["pickup_type"] == "1"  # cannot board at the terminus

    again = city["run"](tmp_path / "again.zip")
    assert again["zip_sha256"] == summary["zip_sha256"]
    assert again["feed_version"] == summary["feed_version"]


def test_generator_output_builds_and_validates_as_sqlite(city: dict[str, Any], tmp_path: Path) -> None:
    spec: CitySpec = city["spec"]
    city["run"](city["out"])
    db = tmp_path / f"{spec.key}.db"
    build_gtfs_sqlite([city["out"]], db, region_id=f"test_{spec.key}", timezone="Europe/Bratislava")

    result = validate_database(db, smoke_test_stop=spec.smoke_stop, reference_date=dt.date(2027, 1, 1))
    assert result.ok, result.errors
    assert result.stats["quality"]["valid_coords_pct"] == 100.0
    assert result.stats["counts"]["trips"] == 2
    assert result.stats["counts"]["stop_times"] == 6


def test_generator_cli_prints_summary_and_reports_validator_failures(
    city: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    spec: CitySpec = city["spec"]
    mod = city["module"]
    out = city["out"]
    argv = ["--output", str(out), "--osm-cache", str(city["cache"])]
    argv += ["--pdf-path", str(city["pdf"])] if spec.uses_pdf_path else ["--source-dir", str(city["src_dir"])]

    assert mod.main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["trips"] == 2

    monkeypatch.setattr(mod, "run_gtfs_validator", lambda **_k: {"errors": 4, "warnings": 0})
    jar = tmp_path / "validator.jar"
    jar.write_bytes(b"jar")
    assert mod.main([*argv, "--validator-jar", str(jar)]) == 1
    monkeypatch.setattr(mod, "run_gtfs_validator", lambda **_k: {"errors": 0, "warnings": 2})
    assert mod.main([*argv, "--validator-jar", str(jar)]) == 0
