"""Safety-gate tests for `scripts/validate_db.py`: corrupt/expired/low-quality databases must be rejected so a
bad upstream feed can never overwrite a healthy region in the rolling `data-v1` release."""

from __future__ import annotations

import datetime as dt
import gzip
import json
import shutil
import zipfile
from pathlib import Path

import pytest

from scripts import validate_db
from scripts.gtfs_to_sqlite import build_gtfs_sqlite
from scripts.validate_db import validate_database

REF = dt.date(2027, 1, 1)


def _feed(tmp_path: Path, *, valid_to: str = "20271231", bad_stops: int = 0) -> Path:
    stops = ["stop_id,stop_name,stop_lat,stop_lon"]
    stops += [
        "A,Hlavná stanica,48.14860,17.10770",
        "B,Račianske mýto,48.16650,17.13020",
    ]
    stops += [f"BAD{i},Neplatná {i},0.0,0.0" for i in range(bad_stops)]
    files = {
        "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\nDPB,DPB,https://dpb.sk,Europe/Bratislava\n",
        "stops.txt": "\n".join(stops) + "\n",
        "routes.txt": "route_id,agency_id,route_short_name,route_type\nR1,DPB,1,0\n",
        "trips.txt": "route_id,service_id,trip_id,trip_headsign\nR1,S,T1,Račianske mýto\n",
        "stop_times.txt": (
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
            "T1,08:00:00,08:00:00,A,1\nT1,08:10:00,08:10:00,B,2\n"
        ),
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            f"S,1,1,1,1,1,1,1,20260101,{valid_to}\n"
        ),
    }
    zip_path = tmp_path / "feed.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    db_path = tmp_path / "feed.db"
    build_gtfs_sqlite([zip_path], db_path, region_id="unit_test_region", timezone="Europe/Bratislava")
    return db_path


def test_healthy_database_passes_and_reports_quality_metrics(tmp_path: Path) -> None:
    result = validate_database(_feed(tmp_path), smoke_test_stop="Hlavna", reference_date=REF)
    assert result.ok, result.errors
    assert result.stats["quality"]["valid_coords_pct"] == 100.0
    assert result.stats["smoke_test_matches"][0]["stop_name"] == "Hlavná stanica"


def test_missing_empty_and_corrupt_files_are_rejected(tmp_path: Path) -> None:
    missing = validate_database(tmp_path / "nope.db", reference_date=REF)
    assert not missing.ok and "does not exist" in missing.errors[0]

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert "empty" in validate_database(empty, reference_date=REF).errors[0]

    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"this is not a sqlite database" * 100)
    assert not validate_database(garbage, reference_date=REF).ok


def test_gzip_databases_are_decompressed_and_bad_archives_rejected(tmp_path: Path) -> None:
    db = _feed(tmp_path)
    gz = tmp_path / "feed.db.gz"
    with db.open("rb") as src, gzip.open(gz, "wb") as dst:
        shutil.copyfileobj(src, dst)
    assert validate_database(gz, smoke_test_stop="Racianske", reference_date=REF).ok

    assert "does not exist" in validate_database(tmp_path / "missing.db.gz", reference_date=REF).errors[0]

    bad_gz = tmp_path / "bad.db.gz"
    bad_gz.write_bytes(b"not gzip at all")
    assert "Failed to decompress" in validate_database(bad_gz, reference_date=REF).errors[0]


def test_expired_feed_is_rejected_unless_explicitly_allowed(tmp_path: Path) -> None:
    db = _feed(tmp_path, valid_to="20261201")
    strict = validate_database(db, reference_date=REF)
    assert not strict.ok
    assert any("expired" in e for e in strict.errors)

    lenient = validate_database(db, reference_date=REF, allow_expired=True)
    assert lenient.ok
    assert any("expired" in w for w in lenient.warnings)


def test_stops_with_invalid_coordinates_fail_the_quality_gate(tmp_path: Path) -> None:
    db = _feed(tmp_path, bad_stops=4)  # 2 valid of 6 stops -> 33 % valid
    result = validate_database(db, reference_date=REF, min_valid_coords_pct=90.0)
    assert not result.ok
    assert any("invalid/out-of-bounds stop coordinates" in e for e in result.errors)
    assert result.stats["quality"]["valid_coords_pct"] < 40

    relaxed = validate_database(db, reference_date=REF, min_valid_coords_pct=20.0)
    assert relaxed.ok
    assert any("Stop coordinates below" in w for w in relaxed.warnings)


def test_smoke_test_failures_are_reported(tmp_path: Path) -> None:
    db = _feed(tmp_path)
    no_match = validate_database(db, smoke_test_stop="Zzzzzz", reference_date=REF)
    assert not no_match.ok and "returned 0 matches" in no_match.errors[0]

    bad_query = validate_database(db, smoke_test_stop="!!!", reference_date=REF)
    assert not bad_query.ok and "Invalid smoke_test_stop" in bad_query.errors[0]


def test_cli_exit_codes_and_json_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _feed(tmp_path)
    assert validate_db.main(["--db", str(good), "--reference-date", "20270101", "--smoke-test-stop", "Hlavna"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["errors"] == []

    sub = tmp_path / "expired"
    sub.mkdir()
    expired = _feed(sub, valid_to="20261201")
    assert validate_db.main(["--db", str(expired), "--reference-date", "20270101"]) == 1
    assert validate_db.main(["--db", str(expired), "--reference-date", "20270101", "--allow-expired"]) == 0
    capsys.readouterr()

    assert validate_db.main(["--db", str(good), "--reference-date", "2027-01-01"]) == 2
    assert "Invalid --reference-date" in capsys.readouterr().err
