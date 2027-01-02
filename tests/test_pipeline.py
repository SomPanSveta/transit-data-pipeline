"""Comprehensive test suite for transit-data-pipeline (schema_version = 1)."""

from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import io
import json
import sqlite3
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from scripts.build_pipeline import run_pipeline
from scripts.gtfs_to_sqlite import (
    SCHEMA_VERSION,
    build_gtfs_sqlite,
    compute_file_sha256,
    normalize_ascii,
    parse_gtfs_time,
)
from scripts.validate_db import validate_database

# ---------------------------------------------------------------------------
# Helpers to construct synthetic GTFS ZIP fixtures
# ---------------------------------------------------------------------------


def make_gtfs_zip(
    dest: Path,
    files: dict[str, str],
    *,
    bom_files: set[str] | None = None,
    prefix: str = "",
) -> Path:
    """Create a GTFS ZIP archive from a mapping of filename -> CSV content."""
    bom_set = bom_files or set()
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            raw = content.encode("utf-8-sig" if name in bom_set else "utf-8")
            zf.writestr(f"{prefix}{name}", raw)
    return dest


def sample_cz_sk_gtfs_files(
    *,
    valid_from: str = "20260101",
    valid_to: str = "20271231",
    include_feed_info: bool = True,
) -> dict[str, str]:
    files = {
        "agency.txt": (
            "agency_id,agency_name,agency_url,agency_timezone\n"
            "DPMB,Dopravní podnik města Brna,https://www.dpmb.cz,Europe/Prague\n"
        ),
        "stops.txt": (
            "stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station,platform_code,zone_id,wheelchair_boarding\n"
            "S_CESKA,Česká,49.19721987,16.60543219,0,P_CESKA,1,100,1\n"
            "P_CESKA,Česká,49.19722000,16.60543000,1,,,100,1\n"
            "S_HLAVNI,Hlavní nádraží,49.19055555,16.61299999,0,,2,100,1\n"
            "S_TRENCIN,Trenčín,48.89451999,18.04436111,0,,A,1,2\n"
            "S_TN_ZEL,Železničná stanica Trenčín,48.89511111,18.05399999,0,,1,1,1\n"
        ),
        "routes.txt": (
            "route_id,agency_id,route_short_name,route_long_name,route_type,route_color,route_text_color\n"
            "R1,DPMB,1,Řečkovice - Bystrc,0,E30613,FFFFFF\n"
            "RN99,DPMB,N99,Noční linka,3,000000,FFFF00\n"
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,trip_headsign,direction_id,block_id,shape_id,wheelchair_accessible,bikes_allowed\n"
            "R1,SVC_WK,T1,Hlavní nádraží,0,B1,SH1,1,1\n"
            "RN99,SVC_NIGHT,T_NIGHT,Česká,1,B2,SH1,1,0\n"
        ),
        "stop_times.txt": (
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type,shape_dist_traveled\n"
            "T1,08:05:00,08:06:00,S_CESKA,1,0,0,0.0\n"
            "T1,08:12:30,08:13:00,S_HLAVNI,2,0,0,1.45\n"
            "T_NIGHT,24:05:00,24:05:30,S_HLAVNI,1,0,0,0.0\n"
            "T_NIGHT,25:15:00,25:16:00,S_CESKA,2,0,1,2.5\n"
        ),
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            f"SVC_WK,1,1,1,1,1,0,0,{valid_from},{valid_to}\n"
        ),
        "calendar_dates.txt": (
            "service_id,date,exception_type\n"
            "SVC_WK,20261225,2\n"
            f"SVC_NIGHT,{valid_to},1\n"
        ),
        "shapes.txt": (
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence,shape_dist_traveled\n"
            "SH1,49.19721987,16.60543219,1,0.0\n"
            "SH1,49.19400111,16.60900999,2,0.75\n"
            "SH1,49.19055555,16.61299999,3,1.45\n"
        ),
        "transfers.txt": (
            "from_stop_id,to_stop_id,transfer_type,min_transfer_time\n"
            "S_CESKA,S_HLAVNI,2,180\n"
            "S_TRENCIN,S_TN_ZEL,2,240\n"
        ),
    }
    if include_feed_info:
        files["feed_info.txt"] = (
            "feed_publisher_name,feed_publisher_url,feed_lang,feed_start_date,feed_end_date,feed_version\n"
            f"IDS JMK,https://www.idsjmk.cz,cs,{valid_from},{valid_to},2026.12.30\n"
        )
    return files


# ---------------------------------------------------------------------------
# 1. GTFS time parsing & normalization tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("00:00:00", 0),
        ("6:05:00", 21_900),
        ("08:30:15", 30_615),
        ("23:59:59", 86_399),
        ("24:00:00", 86_400),
        ("25:15:00", 90_900),
        (" 27:45:30 ", 99_930),
    ],
)
def test_parse_gtfs_time_valid(raw: str, expected: int) -> None:
    assert parse_gtfs_time(raw) == expected


@pytest.mark.parametrize("raw", ["", "12:30", "12:60:00", "12:00:60", "-1:00:00", "abc"])
def test_parse_gtfs_time_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_gtfs_time(raw)


def test_normalize_ascii_cz_sk_diacritics() -> None:
    assert normalize_ascii("Trenčín") == "trencin"
    assert normalize_ascii("Česká") == "ceska"
    assert normalize_ascii("Železničná   stanica") == "zeleznicna stanica"
    assert normalize_ascii("Hlavní nádraží") == "hlavni nadrazi"


# ---------------------------------------------------------------------------
# 2. GTFS -> SQLite builder tests (BOM, FTS5, schema, WITHOUT ROWID, gzip)
# ---------------------------------------------------------------------------


def test_build_gtfs_sqlite_full_schema_bom_and_fts5(tmp_path: Path) -> None:
    gtfs_zip = make_gtfs_zip(
        tmp_path / "feed_bom.zip",
        sample_cz_sk_gtfs_files(),
        bom_files={"stops.txt", "stop_times.txt", "routes.txt", "feed_info.txt"},
        prefix="nested_gtfs/",
    )
    out_db = tmp_path / "region_test.db"
    out_gz = tmp_path / "region_test.db.gz"

    result = build_gtfs_sqlite(
        gtfs_zip_path=gtfs_zip,
        output_db_path=out_db,
        region_id="cz_brno_jmk",
        timezone="Europe/Prague",
        output_gz_path=out_gz,
    )

    assert out_db.exists()
    assert out_gz.exists()
    assert result.counts["stops"] == 5
    assert result.counts["routes"] == 2
    assert result.counts["trips"] == 2
    assert result.counts["stop_times"] == 4
    assert result.counts["calendar"] == 1
    assert result.counts["calendar_dates"] == 2
    assert result.counts["shapes"] == 3
    assert result.counts["transfers"] == 2
    assert result.valid_from == "20260101"
    assert result.valid_to == "20271231"
    assert result.feed_version == "2026.12.30"

    # Verify SHA-256 of both uncompressed .db and compressed .db.gz
    assert result.db_sha256 == compute_file_sha256(out_db)
    assert result.gz_sha256 == compute_file_sha256(out_gz)
    assert result.uncompressed_size_bytes == out_db.stat().st_size
    assert result.compressed_size_bytes == out_gz.stat().st_size

    # Verify gzip decompresses byte-identically to .db
    with gzip.open(out_gz, "rb") as fh:
        assert hashlib.sha256(fh.read()).hexdigest() == result.db_sha256

    conn = sqlite3.connect(str(out_db))
    try:
        assert conn.execute("PRAGMA page_size;").fetchone()[0] == 4096
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "delete"
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"

        # Verify WITHOUT ROWID on stop_times and shapes
        for tbl in ("stop_times", "shapes"):
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?;", (tbl,)
            ).fetchone()[0]
            assert "WITHOUT ROWID" in ddl.upper()

        # Verify coordinate rounding to 5 decimal places
        lat, lon, ascii_name = conn.execute(
            "SELECT stop_lat, stop_lon, stop_name_ascii FROM stops WHERE stop_id='S_CESKA';"
        ).fetchone()
        assert lat == 49.19722
        assert lon == 16.60543
        assert ascii_name == "ceska"

        sh_lat, sh_lon = conn.execute(
            "SELECT shape_pt_lat, shape_pt_lon FROM shapes WHERE shape_id='SH1' AND shape_pt_sequence=1;"
        ).fetchone()
        assert sh_lat == 49.19722
        assert sh_lon == 16.60543

        # Verify >=24:00:00 stop_times parsing (25:15:00 -> 90900)
        arr, dep = conn.execute(
            "SELECT arrival_sec, departure_sec FROM stop_times WHERE trip_id='T_NIGHT' AND stop_sequence=2;"
        ).fetchone()
        assert arr == 90_900
        assert dep == 90_960

        # Verify transfers
        tr_type, min_time = conn.execute(
            "SELECT transfer_type, min_transfer_time FROM transfers WHERE from_stop_id='S_TRENCIN';"
        ).fetchone()
        assert tr_type == 2
        assert min_time == 240

        # Verify Czech & Slovak diacritics FTS5 search
        tn_rows = conn.execute(
            "SELECT stop_id, stop_name FROM stops_fts WHERE stops_fts MATCH 'trencin*';"
        ).fetchall()
        assert any(name == "Trenčín" for _, name in tn_rows)

        cz_rows = conn.execute(
            "SELECT stop_id, stop_name FROM stops_fts WHERE stops_fts MATCH 'ceska*';"
        ).fetchall()
        assert any(name == "Česká" for _, name in cz_rows)

        # Also verify searching WITH diacritics works via unicode61 remove_diacritics 2
        diac_rows = conn.execute(
            "SELECT stop_id, stop_name FROM stops_fts WHERE stops_fts MATCH 'Železničná*';"
        ).fetchall()
        assert any(sid == "S_TN_ZEL" for sid, _ in diac_rows)
    finally:
        conn.close()


def test_validity_dates_computed_without_feed_info(tmp_path: Path) -> None:
    files = sample_cz_sk_gtfs_files(
        valid_from="20260301", valid_to="20260930", include_feed_info=False
    )
    # Add a later exception_type=1 date in calendar_dates.txt to verify max spans both tables
    files["calendar_dates.txt"] += "SVC_NIGHT,20261115,1\n"
    gtfs_zip = make_gtfs_zip(tmp_path / "no_feed_info.zip", files)
    out_db = tmp_path / "no_feed_info.db"

    result = build_gtfs_sqlite(gtfs_zip, out_db, region_id="sk_trencin_tsk")
    assert result.valid_from == "20260301"
    assert result.valid_to == "20261115"
    assert result.feed_publisher_name == "Dopravní podnik města Brna"
    assert result.timezone == "Europe/Prague"


def test_load_shapes_drops_sentinel_and_out_of_range_coordinates(tmp_path: Path) -> None:
    files = sample_cz_sk_gtfs_files()
    files["shapes.txt"] = (
        "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
        "SHP_1,-1.0,-1.0,1\n"
        "SHP_1,48.89867,18.07789,2\n"
        "SHP_1,0.0,0.0,3\n"
        "SHP_1,48.89595,18.05157,4\n"
        "SHP_1,95.0,18.0,5\n"
        "SHP_1,48.89118,18.03761,6\n"
    )
    gtfs_zip = make_gtfs_zip(tmp_path / "sentinel_shapes.zip", files)
    out_db = tmp_path / "sentinel_shapes.db"

    result = build_gtfs_sqlite(gtfs_zip, out_db, region_id="sk_trencin_tsk")
    assert result.counts["shapes"] == 3

    conn = sqlite3.connect(str(out_db))
    try:
        rows = conn.execute(
            "SELECT shape_pt_sequence, shape_pt_lat, shape_pt_lon "
            "FROM shapes WHERE shape_id = 'SHP_1' ORDER BY shape_pt_sequence"
        ).fetchall()
    finally:
        conn.close()

    assert [r[0] for r in rows] == [2, 4, 6]
    assert all(abs(r[1]) > 1.0 and abs(r[2]) > 1.0 for r in rows)


# ---------------------------------------------------------------------------
# 3. validate_db.py pass / fail tests
# ---------------------------------------------------------------------------


def test_validate_db_passes_for_db_and_gz(tmp_path: Path) -> None:
    gtfs_zip = make_gtfs_zip(tmp_path / "ok.zip", sample_cz_sk_gtfs_files())
    out_db = tmp_path / "ok.db"
    out_gz = tmp_path / "ok.db.gz"
    build_gtfs_sqlite(gtfs_zip, out_db, region_id="cz_brno_jmk", output_gz_path=out_gz)

    ref_date = dt.date(2026, 6, 1)
    res_db = validate_database(out_db, smoke_test_stop="ceska", reference_date=ref_date)
    assert res_db.ok, res_db.errors

    res_gz = validate_database(out_gz, smoke_test_stop="trencin", reference_date=ref_date)
    assert res_gz.ok, res_gz.errors


def test_validate_db_fails_on_expired_feed_unless_allowed(tmp_path: Path) -> None:
    gtfs_zip = make_gtfs_zip(
        tmp_path / "expired.zip",
        sample_cz_sk_gtfs_files(valid_from="20250101", valid_to="20251231"),
    )
    out_db = tmp_path / "expired.db"
    build_gtfs_sqlite(gtfs_zip, out_db, region_id="cz_brno_jmk")

    ref_date = dt.date(2026, 6, 1)
    res_fail = validate_database(out_db, smoke_test_stop="ceska", reference_date=ref_date)
    assert not res_fail.ok
    assert any("expired" in err.lower() for err in res_fail.errors)

    res_ok = validate_database(
        out_db, smoke_test_stop="ceska", allow_expired=True, reference_date=ref_date
    )
    assert res_ok.ok, res_ok.errors
    assert any("expired" in w.lower() for w in res_ok.warnings)


def test_validate_db_fails_on_missing_smoke_stop_bad_version_and_empty_table(
    tmp_path: Path,
) -> None:
    gtfs_zip = make_gtfs_zip(tmp_path / "feed.zip", sample_cz_sk_gtfs_files())
    out_db = tmp_path / "feed.db"
    build_gtfs_sqlite(gtfs_zip, out_db, region_id="cz_brno_jmk")

    ref_date = dt.date(2026, 6, 1)

    # 1) Missing smoke-test stop
    res_stop = validate_database(out_db, smoke_test_stop="nonexistent_stop_xyz", reference_date=ref_date)
    assert not res_stop.ok
    assert any("0 matches" in err for err in res_stop.errors)

    # 2) Wrong user_version + empty stop_times
    conn = sqlite3.connect(str(out_db))
    conn.execute("PRAGMA user_version = 99;")
    conn.execute("DELETE FROM stop_times;")
    conn.commit()
    conn.close()

    res_broken = validate_database(out_db, smoke_test_stop="ceska", reference_date=ref_date)
    assert not res_broken.ok
    assert any("user_version" in err for err in res_broken.errors)
    assert any("stop_times" in err for err in res_broken.errors)


def test_validate_db_fails_on_corrupt_gzip(tmp_path: Path) -> None:
    bad_gz = tmp_path / "corrupt.db.gz"
    bad_gz.write_bytes(b"not a valid gzip stream at all")
    res = validate_database(bad_gz)
    assert not res.ok
    assert any("decompress" in err.lower() for err in res.errors)


# ---------------------------------------------------------------------------
# 4. build_pipeline.py Smart Skip & corrupt-upstream fallback tests
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int = 65536):
        stream = io.BytesIO(self._body)
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            yield chunk

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def _write_test_regions_config(path: Path) -> Path:
    cfg = {
        "schema_version": 1,
        "release_tag": "data-v1",
        "regions": [
            {
                "id": "cz_brno_jmk",
                "enabled": True,
                "country": "CZ",
                "timezone": "Europe/Prague",
                "name": {"cs": "Brno (IDS JMK)", "sk": "Brno (IDS JMK)"},
                "bbox": {"min_lat": 48.61, "min_lon": 15.54, "max_lat": 49.64, "max_lon": 17.64},
                "gtfs_url": "https://example.test/brno.zip",
                "smoke_test_stop": "ceska",
                "db_filename": "region_cz_brno_jmk.db.gz",
            },
            {
                "id": "sk_trencin_tsk",
                "enabled": True,
                "country": "SK",
                "timezone": "Europe/Bratislava",
                "name": {"cs": "Trenčín (TSK)", "sk": "Trenčín (TSK)"},
                "bbox": {"min_lat": 48.47, "min_lon": 17.34, "max_lat": 49.33, "max_lon": 18.82},
                "gtfs_url": "https://example.test/trencin.zip",
                "smoke_test_stop": "trencin",
                "db_filename": "region_sk_trencin_tsk.db.gz",
            },
            {
                "id": "cz_national",
                "enabled": False,
                "country": "CZ",
                "timezone": "Europe/Prague",
                "name": {"cs": "CZ National", "sk": "CZ National"},
                "bbox": {"min_lat": 48.55, "min_lon": 12.09, "max_lat": 51.06, "max_lon": 18.86},
                "gtfs_url": "https://example.test/cz_national.zip",
                "smoke_test_stop": "praha",
                "db_filename": "region_cz_national.db.gz",
            },
        ],
    }
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


def test_pipeline_initial_build_smart_skip_and_fallback(tmp_path: Path) -> None:
    cfg_path = _write_test_regions_config(tmp_path / "regions.json")
    valid_zip_bytes = make_gtfs_zip(tmp_path / "src.zip", sample_cz_sk_gtfs_files()).read_bytes()
    ref_date = dt.date(2026, 6, 1)

    # --- Run 1: Initial build (both enabled regions built, disabled ignored) ---
    session1 = MagicMock(spec=requests.Session)
    session1.headers = {}
    session1.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"v1-etag"', "Last-Modified": "Tue, 01 Jun 2026 00:00:00 GMT"},
        body=valid_zip_bytes,
    )

    out1 = tmp_path / "out1"
    manifest1, statuses1, code1 = run_pipeline(
        config_path=cfg_path,
        out_dir=out1,
        release_base_url="https://github.com/org/repo/releases/download/data-v1",
        reference_date=ref_date,
        session=session1,
    )
    assert code1 == 0
    assert statuses1 == {"cz_brno_jmk": "rebuilt", "sk_trencin_tsk": "rebuilt"}
    assert "cz_national" not in manifest1["regions"]
    assert (out1 / "region_cz_brno_jmk.db.gz").exists()
    assert (out1 / "region_sk_trencin_tsk.db.gz").exists()
    assert (out1 / "manifest.json").exists()

    # Check exact manifest contract fields
    brno_entry = manifest1["regions"]["cz_brno_jmk"]
    required_keys = {
        "id",
        "country",
        "name",
        "version",
        "source_etag",
        "source_sha256",
        "db_url",
        "db_sha256",
        "compressed_size_bytes",
        "uncompressed_size_bytes",
        "valid_from",
        "valid_to",
        "updated_at",
    }
    assert required_keys.issubset(brno_entry.keys())
    assert manifest1["schema_version"] == 1
    assert brno_entry["db_url"] == "https://github.com/org/repo/releases/download/data-v1/region_cz_brno_jmk.db.gz"

    # --- Run 2: HTTP HEAD Smart Skip (same ETag -> GET must NOT be called!) ---
    session2 = MagicMock(spec=requests.Session)
    session2.headers = {}
    session2.head.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"v1-etag"', "Last-Modified": "Tue, 01 Jun 2026 00:00:00 GMT"}
    )
    session2.get.side_effect = AssertionError("GET should not be called on HTTP HEAD Smart Skip")

    out2 = tmp_path / "out2"
    manifest2, statuses2, code2 = run_pipeline(
        config_path=cfg_path,
        out_dir=out2,
        previous_manifest_path=out1 / "manifest.json",
        release_base_url="https://github.com/org/repo/releases/download/data-v1",
        reference_date=ref_date,
        session=session2,
    )
    assert code2 == 0
    assert statuses2 == {"cz_brno_jmk": "skipped_head", "sk_trencin_tsk": "skipped_head"}
    assert not (out2 / "region_cz_brno_jmk.db.gz").exists()
    assert manifest2["regions"]["cz_brno_jmk"]["db_sha256"] == brno_entry["db_sha256"]

    # --- Run 3: Source SHA-256 Smart Skip (HEAD 405, GET returns identical ZIP) ---
    session3 = MagicMock(spec=requests.Session)
    session3.headers = {}
    session3.head.side_effect = lambda url, **kw: FakeResponse(status_code=405)
    session3.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"v2-retagged"'},
        body=valid_zip_bytes,
    )

    out3 = tmp_path / "out3"
    manifest3, statuses3, code3 = run_pipeline(
        config_path=cfg_path,
        out_dir=out3,
        previous_manifest_path=out1 / "manifest.json",
        release_base_url="https://github.com/org/repo/releases/download/data-v1",
        reference_date=ref_date,
        session=session3,
    )
    assert code3 == 0
    assert statuses3 == {"cz_brno_jmk": "skipped_sha256", "sk_trencin_tsk": "skipped_sha256"}
    assert manifest3["regions"]["cz_brno_jmk"]["source_etag"] == '"v2-retagged"'
    assert not (out3 / "region_cz_brno_jmk.db.gz").exists()

    # --- Run 4: Corrupt upstream ZIP & HTTP 500 -> Fallback to previous manifest ---
    session4 = MagicMock(spec=requests.Session)
    session4.headers = {}
    session4.head.side_effect = lambda url, **kw: FakeResponse(headers={"ETag": '"new-broken"'})

    def get_broken(url: str, **kw: Any) -> FakeResponse:
        if "brno" in url:
            return FakeResponse(headers={"ETag": '"new-broken"'}, body=b"CORRUPT_NOT_A_ZIP")
        return FakeResponse(status_code=500)

    session4.get.side_effect = get_broken

    out4 = tmp_path / "out4"
    manifest4, statuses4, code4 = run_pipeline(
        config_path=cfg_path,
        out_dir=out4,
        previous_manifest_path=out1 / "manifest.json",
        release_base_url="https://github.com/org/repo/releases/download/data-v1",
        reference_date=ref_date,
        session=session4,
    )
    assert code4 == 0
    assert statuses4 == {"cz_brno_jmk": "fallback_previous", "sk_trencin_tsk": "fallback_previous"}
    assert not (out4 / "region_cz_brno_jmk.db.gz").exists()
    assert not (out4 / "region_sk_trencin_tsk.db.gz").exists()
    assert manifest4["regions"]["cz_brno_jmk"] == brno_entry
    assert manifest4["regions"]["sk_trencin_tsk"] == manifest1["regions"]["sk_trencin_tsk"]

    # --- Run 5: Single region force rebuild preserves other region from previous manifest ---
    session5 = MagicMock(spec=requests.Session)
    session5.headers = {}
    session5.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"v1-etag"'},
        body=valid_zip_bytes,
    )

    out5 = tmp_path / "out5"
    manifest5, statuses5, code5 = run_pipeline(
        config_path=cfg_path,
        out_dir=out5,
        previous_manifest_path=out1 / "manifest.json",
        region_id_filter="cz_brno_jmk",
        force_rebuild=True,
        release_base_url="https://github.com/org/repo/releases/download/data-v1",
        reference_date=ref_date,
        session=session5,
    )
    assert code5 == 0
    assert statuses5 == {"cz_brno_jmk": "rebuilt"}
    assert (out5 / "region_cz_brno_jmk.db.gz").exists()
    assert not (out5 / "region_sk_trencin_tsk.db.gz").exists()
    assert "sk_trencin_tsk" in manifest5["regions"]
    assert manifest5["regions"]["sk_trencin_tsk"] == manifest1["regions"]["sk_trencin_tsk"]


def test_pipeline_validation_failure_and_last_modified_skip(tmp_path: Path) -> None:
    cfg_path = _write_test_regions_config(tmp_path / "regions.json")
    valid_zip_bytes = make_gtfs_zip(tmp_path / "valid.zip", sample_cz_sk_gtfs_files()).read_bytes()
    ref_date = dt.date(2026, 6, 1)

    # Initial build with Last-Modified only (no ETag)
    s_init = MagicMock(spec=requests.Session)
    s_init.headers = {}
    s_init.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"Last-Modified": "Wed, 01 Jun 2026 01:00:00 GMT"},
        body=valid_zip_bytes,
    )
    out_init = tmp_path / "out_init"
    manifest_init, _, code_init = run_pipeline(
        config_path=cfg_path,
        out_dir=out_init,
        region_id_filter="cz_brno_jmk",
        reference_date=ref_date,
        session=s_init,
    )
    assert code_init == 0
    assert manifest_init["regions"]["cz_brno_jmk"]["source_etag"] is None
    assert manifest_init["regions"]["cz_brno_jmk"]["source_last_modified"] == "Wed, 01 Jun 2026 01:00:00 GMT"

    # Smart Skip via Last-Modified when ETag is absent
    s_skip = MagicMock(spec=requests.Session)
    s_skip.headers = {}
    s_skip.head.side_effect = lambda url, **kw: FakeResponse(
        headers={"Last-Modified": "Wed, 01 Jun 2026 01:00:00 GMT"}
    )
    s_skip.get.side_effect = AssertionError("GET should not be called when Last-Modified matches")
    out_skip = tmp_path / "out_skip"
    _, statuses_skip, code_skip = run_pipeline(
        config_path=cfg_path,
        out_dir=out_skip,
        previous_manifest_path=out_init / "manifest.json",
        region_id_filter="cz_brno_jmk",
        reference_date=ref_date,
        session=s_skip,
    )
    assert code_skip == 0
    assert statuses_skip == {"cz_brno_jmk": "skipped_head"}

    # Valid ZIP structure but empty stop_times.txt -> fails validate_db -> falls back to previous
    broken_files = sample_cz_sk_gtfs_files()
    broken_files["stop_times.txt"] = "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
    broken_zip_bytes = make_gtfs_zip(tmp_path / "empty_st.zip", broken_files).read_bytes()

    s_bad_val = MagicMock(spec=requests.Session)
    s_bad_val.headers = {}
    s_bad_val.head.side_effect = lambda url, **kw: FakeResponse(
        headers={"Last-Modified": "Thu, 02 Jun 2026 01:00:00 GMT"}
    )
    s_bad_val.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"Last-Modified": "Thu, 02 Jun 2026 01:00:00 GMT"},
        body=broken_zip_bytes,
    )
    out_fb = tmp_path / "out_fb"
    manifest_fb, statuses_fb, code_fb = run_pipeline(
        config_path=cfg_path,
        out_dir=out_fb,
        previous_manifest_path=out_init / "manifest.json",
        region_id_filter="cz_brno_jmk",
        reference_date=ref_date,
        session=s_bad_val,
    )
    assert code_fb == 0
    assert statuses_fb == {"cz_brno_jmk": "fallback_previous"}
    assert not (out_fb / "region_cz_brno_jmk.db.gz").exists()
    assert manifest_fb["regions"]["cz_brno_jmk"] == manifest_init["regions"]["cz_brno_jmk"]


def test_pipeline_fails_nonzero_without_previous_manifest(tmp_path: Path) -> None:
    cfg_path = _write_test_regions_config(tmp_path / "regions.json")
    s_fail = MagicMock(spec=requests.Session)
    s_fail.headers = {}
    s_fail.get.side_effect = lambda url, **kw: FakeResponse(status_code=503)

    out_dir = tmp_path / "out_fail"
    manifest, statuses, exit_code = run_pipeline(
        config_path=cfg_path,
        out_dir=out_dir,
        region_id_filter="cz_brno_jmk",
        session=s_fail,
    )
    assert exit_code == 1
    assert statuses == {"cz_brno_jmk": "failed_no_previous"}
    assert "cz_brno_jmk" not in manifest["regions"]


# ---------------------------------------------------------------------------
# 5. Multi-ZIP merge (gtfs_urls) tests: no ID collisions, FTS4, Smart Skip
# ---------------------------------------------------------------------------


def _sample_second_feed_colliding_ids(
    *,
    valid_from: str = "20260201",
    valid_to: str = "20280331",
) -> dict[str, str]:
    """Second GTFS feed reusing identical IDs (S_CESKA, R1, T1, SVC_WK, SH1) to test prefixing."""
    return {
        "agency.txt": (
            "agency_id,agency_name,agency_url,agency_timezone\n"
            "DPMB,Transdev Trenčín MHD,https://www.transdev.sk,Europe/Bratislava\n"
        ),
        "stops.txt": (
            "stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station,platform_code,zone_id,wheelchair_boarding\n"
            "S_CESKA,Mierové námestie,48.89420,18.04110,0,P_CESKA,A,1,1\n"
            "P_CESKA,Mierové námestie,48.89420,18.04110,1,,,1,1\n"
            "S_HLAVNI,Sihoť IV,48.90250,18.06120,0,,1,1,1\n"
        ),
        "routes.txt": (
            "route_id,agency_id,route_short_name,route_long_name,route_type,route_color,route_text_color\n"
            "R1,DPMB,11,Mierové námestie - Sihoť IV,3,0055AA,FFFFFF\n"
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,trip_headsign,direction_id,block_id,shape_id,wheelchair_accessible,bikes_allowed\n"
            "R1,SVC_WK,T1,Sihoť IV,0,B1,SH1,1,1\n"
        ),
        "stop_times.txt": (
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type,shape_dist_traveled\n"
            "T1,09:00:00,09:00:30,S_CESKA,1,0,0,0.0\n"
            "T1,09:10:00,09:10:00,S_HLAVNI,2,0,0,2.1\n"
        ),
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            f"SVC_WK,1,1,1,1,1,1,1,{valid_from},{valid_to}\n"
        ),
        "calendar_dates.txt": (
            "service_id,date,exception_type\n"
            "SVC_WK,20261224,2\n"
        ),
        "shapes.txt": (
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence,shape_dist_traveled\n"
            "SH1,48.89420,18.04110,1,0.0\n"
            "SH1,48.90250,18.06120,2,2.1\n"
        ),
        "transfers.txt": (
            "from_stop_id,to_stop_id,transfer_type,min_transfer_time\n"
            "S_CESKA,S_HLAVNI,2,120\n"
        ),
        "feed_info.txt": (
            "feed_publisher_name,feed_publisher_url,feed_lang,feed_start_date,feed_end_date,feed_version\n"
            f"Transdev SK,https://www.transdev.sk,sk,{valid_from},{valid_to},2026.12.31\n"
        ),
    }


def test_build_gtfs_sqlite_multi_zip_merge_no_collisions_and_fts4(tmp_path: Path) -> None:
    zip_a = make_gtfs_zip(tmp_path / "feed_a.zip", sample_cz_sk_gtfs_files())
    zip_b = make_gtfs_zip(tmp_path / "feed_b.zip", _sample_second_feed_colliding_ids())
    out_db = tmp_path / "merged.db"
    out_gz = tmp_path / "merged.db.gz"

    result = build_gtfs_sqlite(
        gtfs_zip_path=[zip_a, zip_b],
        output_db_path=out_db,
        region_id="sk_trencin_tsk",
        timezone="Europe/Bratislava",
        output_gz_path=out_gz,
    )

    # Sum of counts from both feeds (zero overwritten rows despite identical source IDs)
    assert result.counts["stops"] == 5 + 3
    assert result.counts["routes"] == 2 + 1
    assert result.counts["trips"] == 2 + 1
    assert result.counts["stop_times"] == 4 + 2
    assert result.counts["calendar"] == 1 + 1
    assert result.counts["calendar_dates"] == 2 + 1
    assert result.counts["shapes"] == 3 + 2
    assert result.counts["transfers"] == 2 + 1
    assert result.valid_from == "20260101"
    assert result.valid_to == "20280331"
    assert "IDS JMK" in result.feed_publisher_name
    assert "Transdev SK" in result.feed_publisher_name

    conn = sqlite3.connect(str(out_db))
    try:
        # Confirm stops_fts is FTS4 for universal Android SQLite compatibility
        fts_ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='stops_fts';"
        ).fetchone()[0]
        assert "USING fts4(" in fts_ddl.lower() or "using fts4(" in fts_ddl.lower()
        assert "notindexed=stop_id" in fts_ddl.lower()
        assert "tokenize=unicode61" in fts_ddl.lower()

        # Confirm both feeds' colliding IDs coexist with f0_ and f1_ prefixes
        stop_ids = {row[0] for row in conn.execute("SELECT stop_id FROM stops;").fetchall()}
        assert "f0_S_CESKA" in stop_ids
        assert "f1_S_CESKA" in stop_ids
        assert "f0_P_CESKA" in stop_ids
        assert "f1_P_CESKA" in stop_ids

        # Confirm foreign-key consistency across trips -> routes, calendar, shapes, stop_times
        f1_parent = conn.execute(
            "SELECT parent_station FROM stops WHERE stop_id='f1_S_CESKA';"
        ).fetchone()[0]
        assert f1_parent == "f1_P_CESKA"

        f1_trip = conn.execute(
            "SELECT route_id, service_id, shape_id FROM trips WHERE trip_id='f1_T1';"
        ).fetchone()
        assert f1_trip == ("f1_R1", "f1_SVC_WK", "f1_SH1")

        f1_st_stops = [
            row[0]
            for row in conn.execute(
                "SELECT stop_id FROM stop_times WHERE trip_id='f1_T1' ORDER BY stop_sequence;"
            ).fetchall()
        ]
        assert f1_st_stops == ["f1_S_CESKA", "f1_S_HLAVNI"]

        # Confirm FTS4 search finds stops from BOTH merged feeds (ASCII & diacritics)
        from_feed0 = conn.execute(
            "SELECT stop_id, stop_name FROM stops_fts WHERE stops_fts MATCH 'trencin*';"
        ).fetchall()
        assert any(sid == "f0_S_TRENCIN" for sid, _ in from_feed0)

        from_feed1 = conn.execute(
            "SELECT stop_id, stop_name FROM stops_fts WHERE stops_fts MATCH 'sihot*';"
        ).fetchall()
        assert any(sid == "f1_S_HLAVNI" and name == "Sihoť IV" for sid, name in from_feed1)
    finally:
        conn.close()

    # Validate merged DB via validate_database against stops from both feeds
    ref_date = dt.date(2026, 6, 1)
    assert validate_database(out_gz, smoke_test_stop="trencin", reference_date=ref_date).ok
    assert validate_database(out_gz, smoke_test_stop="Mierove namestie", reference_date=ref_date).ok


def test_pipeline_multi_zip_gtfs_urls_combined_smart_skip(tmp_path: Path) -> None:
    cfg = {
        "schema_version": 1,
        "release_tag": "data-v1",
        "regions": [
            {
                "id": "sk_trencin_tsk",
                "enabled": True,
                "country": "SK",
                "timezone": "Europe/Bratislava",
                "name": {"cs": "Trenčín (TSK + MHD)", "sk": "Trenčín (TSK + MHD)"},
                "bbox": {"min_lat": 48.47, "min_lon": 17.34, "max_lat": 49.33, "max_lon": 18.82},
                "gtfs_urls": [
                    "https://example.test/sad-trencin.zip",
                    "https://example.test/mhd-trencin.zip",
                ],
                "smoke_test_stop": "sihot",
                "db_filename": "region_sk_trencin_tsk.db.gz",
            }
        ],
    }
    cfg_path = tmp_path / "regions_multi.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    zip_a_bytes = make_gtfs_zip(tmp_path / "a.zip", sample_cz_sk_gtfs_files()).read_bytes()
    zip_b_bytes = make_gtfs_zip(tmp_path / "b.zip", _sample_second_feed_colliding_ids()).read_bytes()
    ref_date = dt.date(2026, 6, 1)

    # Run 1: Initial multi-ZIP build
    s1 = MagicMock(spec=requests.Session)
    s1.headers = {}
    s1.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"etag-a"' if "sad-" in url else '"etag-b"'},
        body=zip_a_bytes if "sad-" in url else zip_b_bytes,
    )
    out1 = tmp_path / "out1"
    manifest1, statuses1, code1 = run_pipeline(
        config_path=cfg_path,
        out_dir=out1,
        reference_date=ref_date,
        session=s1,
    )
    assert code1 == 0
    assert statuses1 == {"sk_trencin_tsk": "rebuilt"}
    entry1 = manifest1["regions"]["sk_trencin_tsk"]
    assert entry1["source_etag"] == '"etag-a"|"etag-b"'

    # Run 2: Both ETags unchanged -> skipped_head (no GET)
    s2 = MagicMock(spec=requests.Session)
    s2.headers = {}
    s2.head.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"etag-a"' if "sad-" in url else '"etag-b"'}
    )
    s2.get.side_effect = AssertionError("GET should not be called when combined ETag matches")
    out2 = tmp_path / "out2"
    _, statuses2, code2 = run_pipeline(
        config_path=cfg_path,
        out_dir=out2,
        previous_manifest_path=out1 / "manifest.json",
        reference_date=ref_date,
        session=s2,
    )
    assert code2 == 0
    assert statuses2 == {"sk_trencin_tsk": "skipped_head"}

    # Run 3: Feed B ETag changed but bytes identical -> skipped_sha256
    s3 = MagicMock(spec=requests.Session)
    s3.headers = {}
    s3.head.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"etag-a"' if "sad-" in url else '"etag-b-v2"'}
    )
    s3.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"etag-a"' if "sad-" in url else '"etag-b-v2"'},
        body=zip_a_bytes if "sad-" in url else zip_b_bytes,
    )
    out3 = tmp_path / "out3"
    manifest3, statuses3, code3 = run_pipeline(
        config_path=cfg_path,
        out_dir=out3,
        previous_manifest_path=out1 / "manifest.json",
        reference_date=ref_date,
        session=s3,
    )
    assert code3 == 0
    assert statuses3 == {"sk_trencin_tsk": "skipped_sha256"}
    assert manifest3["regions"]["sk_trencin_tsk"]["source_etag"] == '"etag-a"|"etag-b-v2"'

    # Run 4: Feed B content actually changes -> rebuilt with new combined source_sha256
    updated_b_files = _sample_second_feed_colliding_ids(valid_to="20280630")
    zip_b_v2_bytes = make_gtfs_zip(tmp_path / "b_v2.zip", updated_b_files).read_bytes()
    s4 = MagicMock(spec=requests.Session)
    s4.headers = {}
    s4.head.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"etag-a"' if "sad-" in url else '"etag-b-v3"'}
    )
    s4.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"etag-a"' if "sad-" in url else '"etag-b-v3"'},
        body=zip_a_bytes if "sad-" in url else zip_b_v2_bytes,
    )
    out4 = tmp_path / "out4"
    manifest4, statuses4, code4 = run_pipeline(
        config_path=cfg_path,
        out_dir=out4,
        previous_manifest_path=out3 / "manifest.json",
        reference_date=ref_date,
        session=s4,
    )
    assert code4 == 0
    assert statuses4 == {"sk_trencin_tsk": "rebuilt"}
    assert manifest4["regions"]["sk_trencin_tsk"]["source_sha256"] != entry1["source_sha256"]
    assert manifest4["regions"]["sk_trencin_tsk"]["valid_to"] == "20280630"


def test_regions_json_phase3_enabled_regions() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cfg = json.loads((repo_root / "config" / "regions.json").read_text(encoding="utf-8"))
    enabled_ids = {r["id"] for r in cfg["regions"] if r.get("enabled")}
    assert enabled_ids == {
        "cz_brno_jmk",
        "sk_trencin_tsk",
        "cz_national_bus",
        "cz_national_rail",
        "cz_praha_pid",
        "cz_zlin_idzk",
        "cz_plzen_pmdp",
        "cz_olomouc_dpmo",
        "sk_national_rail",
        "sk_bratislava_idsbk",
        "sk_kosice_ksk",
        "sk_zilina_zsk",
        "sk_presov_psk",
        "sk_banska_bystrica_bbsk",
        "sk_nitra_nsk",
        "sk_trnava_ttsk",
    }
    zssk = next(r for r in cfg["regions"] if r["id"] == "sk_national_rail")
    assert zssk.get("slovensko_sk_dataset_id") == "ebeeedf1-aca2-451a-bdc0-35d536714888"
    assert not zssk.get("allow_expired")

    # Newly added regions must not require allow_expired and must have valid metadata
    for rid in (
        "cz_national_bus",
        "cz_zlin_idzk",
        "cz_plzen_pmdp",
        "cz_olomouc_dpmo",
        "sk_bratislava_idsbk",
        "sk_kosice_ksk",
        "sk_zilina_zsk",
        "sk_presov_psk",
        "sk_banska_bystrica_bbsk",
        "sk_nitra_nsk",
        "sk_trnava_ttsk",
    ):
        reg = next(r for r in cfg["regions"] if r["id"] == rid)
        assert not reg.get("allow_expired", False), f"{rid} should not need allow_expired"
        assert reg["country"] in ("CZ", "SK")
        assert reg["timezone"] in ("Europe/Prague", "Europe/Bratislava")
        assert "cs" in reg["name"] and "sk" in reg["name"]
        assert reg["smoke_test_stop"]
        assert reg["db_filename"] == f"region_{rid}.db.gz"
        bbox = reg["bbox"]
        assert bbox["min_lat"] < bbox["max_lat"]
        assert bbox["min_lon"] < bbox["max_lon"]


def test_pipeline_per_region_allow_expired(tmp_path: Path) -> None:
    cfg = {
        "schema_version": 1,
        "release_tag": "data-v1",
        "regions": [
            {
                "id": "sk_national_rail",
                "enabled": True,
                "country": "SK",
                "timezone": "Europe/Bratislava",
                "name": {"cs": "SK Rail", "sk": "SK Rail"},
                "bbox": {"min_lat": 47.73, "min_lon": 16.83, "max_lat": 49.61, "max_lon": 22.57},
                "gtfs_url": "https://example.test/zssk.zip",
                "allow_expired": True,
                "smoke_test_stop": "trencin",
                "db_filename": "region_sk_national_rail.db.gz",
            }
        ],
    }
    cfg_path = tmp_path / "regions_expired.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    expired_zip_bytes = make_gtfs_zip(
        tmp_path / "expired.zip",
        sample_cz_sk_gtfs_files(valid_from="20251214", valid_to="20261212"),
    ).read_bytes()
    ref_date = dt.date(2026, 12, 30)

    # Run 1: Global allow_expired=False, but per-region allow_expired=True allows build
    s1 = MagicMock(spec=requests.Session)
    s1.headers = {}
    s1.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"zssk-v1"'},
        body=expired_zip_bytes,
    )
    out1 = tmp_path / "out1"
    manifest1, statuses1, code1 = run_pipeline(
        config_path=cfg_path,
        out_dir=out1,
        allow_expired=False,
        reference_date=ref_date,
        session=s1,
    )
    assert code1 == 0
    assert statuses1 == {"sk_national_rail": "rebuilt"}
    assert manifest1["regions"]["sk_national_rail"]["valid_to"] == "20261212"
    assert (out1 / "region_sk_national_rail.db.gz").exists()

    # Run 2: Subsequent Smart Skip also honors per-region allow_expired=True
    s2 = MagicMock(spec=requests.Session)
    s2.headers = {}
    s2.head.side_effect = lambda url, **kw: FakeResponse(headers={"ETag": '"zssk-v1"'})
    s2.get.side_effect = AssertionError("GET should not be called on Smart Skip")
    out2 = tmp_path / "out2"
    _, statuses2, code2 = run_pipeline(
        config_path=cfg_path,
        out_dir=out2,
        previous_manifest_path=out1 / "manifest.json",
        allow_expired=False,
        reference_date=ref_date,
        session=s2,
    )
    assert code2 == 0
    assert statuses2 == {"sk_national_rail": "skipped_head"}


def test_data_quality_cleanup_headsign_backfill_and_cross_feed_transfers(tmp_path: Path) -> None:
    from scripts.gtfs_to_sqlite import clean_display_name

    assert clean_display_name("Praha,Obora   Hvězda") == "Praha, Obora Hvězda"
    assert clean_display_name("Brno , hlavní") == "Brno, hlavní"
    assert clean_display_name("Linka 1,5") == "Linka 1,5"

    # Feed 0: stop A at (48.8945, 18.0444) with missing trip_headsign
    f0 = sample_cz_sk_gtfs_files()
    f0["stops.txt"] = (
        "stop_id,stop_name,stop_lat,stop_lon,location_type\n"
        'S1,"Trenčín,aut. st.",48.89450,18.04440,0\n'
        'S2,"Trenčín ,  žel. st.",48.89900,18.05300,0\n'
    )
    f0["trips.txt"] = (
        "route_id,service_id,trip_id,trip_headsign,direction_id\n"
        "R1,SVC_WK,T1,,0\n"
    )
    f0["stop_times.txt"] = (
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
        "T1,08:00:00,08:00:00,S1,1\n"
        "T1,08:10:00,08:10:00,S2,2\n"
    )
    f0["transfers.txt"] = "from_stop_id,to_stop_id,transfer_type,min_transfer_time\n"

    # Feed 1: stop B ~55m from S1 (should link) and stop C ~1.5km away (should not link)
    f1 = sample_cz_sk_gtfs_files()
    f1["stops.txt"] = (
        "stop_id,stop_name,stop_lat,stop_lon,location_type\n"
        "B1,Autobusová stanica,48.89490,18.04480,0\n"
        "B2,Sihoť IV,48.91000,18.06000,0\n"
    )
    f1["trips.txt"] = (
        "route_id,service_id,trip_id,trip_headsign,direction_id\n"
        "R1,SVC_WK,T2,Sihoť IV,0\n"
    )
    f1["stop_times.txt"] = (
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
        "T2,08:15:00,08:15:00,B1,1\n"
        "T2,08:25:00,08:25:00,B2,2\n"
    )
    f1["transfers.txt"] = "from_stop_id,to_stop_id,transfer_type,min_transfer_time\n"

    z0 = make_gtfs_zip(tmp_path / "f0.zip", f0)
    z1 = make_gtfs_zip(tmp_path / "f1.zip", f1)
    db_path = tmp_path / "merged.db"

    res = build_gtfs_sqlite([z0, z1], db_path, region_id="sk_test_merge", timezone="Europe/Bratislava")
    assert res.counts["transfers"] >= 2

    conn = sqlite3.connect(str(db_path))
    try:
        s1_name = conn.execute("SELECT stop_name FROM stops WHERE stop_id = 'f0_S1'").fetchone()[0]
        assert s1_name == "Trenčín, aut. st."
        t1_headsign = conn.execute("SELECT trip_headsign FROM trips WHERE trip_id = 'f0_T1'").fetchone()[0]
        assert t1_headsign == "Trenčín, žel. st."
        xfers = conn.execute(
            "SELECT from_stop_id, to_stop_id, transfer_type, min_transfer_time FROM transfers"
        ).fetchall()
        pairs = {(r[0], r[1]) for r in xfers}
        assert ("f0_S1", "f1_B1") in pairs
        assert ("f1_B1", "f0_S1") in pairs
        assert ("f0_S1", "f1_B2") not in pairs
    finally:
        conn.close()

    val = validate_database(db_path, smoke_test_stop="Trencin", reference_date=dt.date(2027, 1, 1))
    assert val.ok, val.errors
    assert val.stats["quality"]["valid_coords_pct"] == 100.0
    assert val.stats["quality"]["headsign_coverage_pct"] == 100.0


# ---------------------------------------------------------------------------
# 6. M3 Slovak MHD generated_gtfs registry, WAF headers & min_valid_coords_pct
# ---------------------------------------------------------------------------


def test_regions_json_six_slovak_mhd_generated_gtfs() -> None:
    from scripts.build_pipeline import GENERATOR_REGISTRY

    repo_root = Path(__file__).resolve().parent.parent
    cfg = json.loads((repo_root / "config" / "regions.json").read_text(encoding="utf-8"))
    by_id = {r["id"]: r for r in cfg["regions"]}

    expected = {
        "sk_trencin_tsk": ("trencin_mhd_pdf_osm", "config/trencin_mhd_osm_cache.json.gz", "mhd_trencin_gtfs.zip", None),
        "sk_nitra_nsk": ("nitra_mhd_pdf_osm", "config/nitra_mhd_osm_cache.json.gz", "mhd_nitra_gtfs.zip", 80.0),
        "sk_banska_bystrica_bbsk": (
            "banska_bystrica_mhd_pdf_osm",
            "config/banska_bystrica_mhd_osm_cache.json.gz",
            "mhd_banska_bystrica_gtfs.zip",
            65.0,
        ),
        "sk_trnava_ttsk": ("trnava_mhd_pdf_osm", "config/trnava_mhd_osm_cache.json.gz", "mhd_trnava_gtfs.zip", 75.0),
        "sk_zilina_zsk": ("martin_mhd_json_osm", "config/martin_mhd_osm_cache.json.gz", "mhd_martin_gtfs.zip", None),
        "sk_presov_psk": ("poprad_mhd_pdf_osm", "config/poprad_mhd_osm_cache.json.gz", "mhd_poprad_gtfs.zip", 60.0),
    }

    for rid, (gen_name, cache_rel, artifact, min_coords) in expected.items():
        reg = by_id[rid]
        gen_list = reg.get("generated_gtfs") or []
        assert len(gen_list) == 1, f"{rid} must declare 1 generated_gtfs entry"
        entry = gen_list[0]
        assert entry["generator"] == gen_name
        assert gen_name in GENERATOR_REGISTRY
        assert entry["osm_cache"] == cache_rel
        assert (repo_root / cache_rel).exists(), f"Missing committed OSM cache {cache_rel}"
        assert entry["artifact_filename"] == artifact
        assert reg.get("min_valid_coords_pct") == min_coords

    # Verify Martin fallback_source_path snapshot & Košice min_valid_coords_pct
    martin_gen = by_id["sk_zilina_zsk"]["generated_gtfs"][0]
    fallback_rel = martin_gen.get("fallback_source_path")
    assert fallback_rel == "config/martin_mhd_timetables.json.gz"
    fallback_path = repo_root / fallback_rel
    assert fallback_path.exists()
    with gzip.open(fallback_path, "rb") as fh:
        snap_data = json.loads(fh.read().decode("utf-8"))
    assert snap_data.get("version") and isinstance(snap_data.get("links"), dict)
    assert len(snap_data["links"]) >= 25
    assert by_id["sk_kosice_ksk"].get("min_valid_coords_pct") == 80.0


def test_pipeline_generated_gtfs_multi_pdf_registry_smart_skip_and_waf_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.build_pipeline as bp
    from scripts.mhd_gtfs_common import PDF_USER_AGENT

    cfg = {
        "schema_version": 1,
        "release_tag": "data-v1",
        "regions": [
            {
                "id": "sk_trnava_ttsk",
                "enabled": True,
                "country": "SK",
                "timezone": "Europe/Bratislava",
                "name": {"cs": "Trnava (MHD + ARRIVA)", "sk": "Trnava (MHD + ARRIVA)"},
                "bbox": {"min_lat": 47.76, "min_lon": 17.00, "max_lat": 48.85, "max_lon": 18.11},
                "generated_gtfs": [
                    {
                        "generator": "trnava_mhd_pdf_osm",
                        "source_url": "https://arriva.sk/trnava/mestska-doprava/cestovne-poriadky/",
                        "artifact_filename": "mhd_trnava_gtfs.zip",
                    }
                ],
                "gtfs_urls": ["https://example.test/arriva-trnava.zip"],
                "min_valid_coords_pct": 75.0,
                "smoke_test_stop": "sihot",
                "db_filename": "region_sk_trnava_ttsk.db.gz",
            }
        ],
    }
    cfg_path = tmp_path / "regions_gen.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    regional_zip_bytes = make_gtfs_zip(tmp_path / "reg.zip", sample_cz_sk_gtfs_files()).read_bytes()
    mhd_zip_bytes = make_gtfs_zip(tmp_path / "mhd.zip", _sample_second_feed_colliding_ids()).read_bytes()
    pdf1_bytes = b"%PDF-1.4\n%trnava-line-1\n"
    pdf2_bytes = b"%PDF-1.4\n%trnava-line-2\n"
    index_html = b'<a href="/files/207101.pdf">1</a><a href="/files/207102.pdf">2</a>'

    monkeypatch.setattr(
        bp,
        "discover_trnava_pdf_urls",
        lambda _html, base: [
            "https://arriva.sk/files/207101.pdf",
            "https://arriva.sk/files/207102.pdf",
        ],
    )

    gen_calls: list[dict[str, Any]] = []

    def fake_gen_trnava(*, output_zip_path: Path, source_paths: list[Path], source_url: str, **_kw: Any) -> dict[str, Any]:
        gen_calls.append({"source_paths": [p.name for p in source_paths], "source_url": source_url})
        assert len(source_paths) == 2
        assert all(p.exists() for p in source_paths)
        output_zip_path.write_bytes(mhd_zip_bytes)
        return {"output_zip": str(output_zip_path)}

    monkeypatch.setattr(bp, "generate_trnava_mhd_gtfs", fake_gen_trnava)

    ref_date = dt.date(2026, 6, 1)

    # --- Run 1: Initial build with WAF browser headers and single-pass PDF download ---
    recorded_gets: list[tuple[str, dict[str, str] | None]] = []

    def s1_get(url: str, **kw: Any) -> FakeResponse:
        recorded_gets.append((url, kw.get("headers")))
        if url.endswith("/"):
            return FakeResponse(body=index_html)
        if url.endswith("207101.pdf"):
            return FakeResponse(headers={"ETag": '"pdf1-v1"'}, body=pdf1_bytes)
        if url.endswith("207102.pdf"):
            return FakeResponse(headers={"ETag": '"pdf2-v1"'}, body=pdf2_bytes)
        return FakeResponse(headers={"ETag": '"reg-v1"'}, body=regional_zip_bytes)

    s1 = MagicMock(spec=requests.Session)
    s1.headers = {}
    s1.get.side_effect = s1_get

    out1 = tmp_path / "out1"
    manifest1, statuses1, code1 = run_pipeline(
        config_path=cfg_path,
        out_dir=out1,
        reference_date=ref_date,
        session=s1,
    )
    assert code1 == 0
    assert statuses1 == {"sk_trnava_ttsk": "rebuilt"}
    assert len(gen_calls) == 1
    assert gen_calls[0]["source_paths"] == ["207101.pdf", "207102.pdf"]
    assert (out1 / "mhd_trnava_gtfs.zip").exists()
    assert (out1 / "mhd_trnava_gtfs.zip").read_bytes() == mhd_zip_bytes
    assert (out1 / "region_sk_trnava_ttsk.db.gz").exists()

    # Confirm index + PDF requests carry browser WAF User-Agent and Accept, and each PDF was fetched once
    pdf_gets = [(u, h) for u, h in recorded_gets if u.endswith(".pdf")]
    assert len(pdf_gets) == 2
    for _u, hdrs in pdf_gets:
        assert hdrs is not None
        assert hdrs["User-Agent"] == PDF_USER_AGENT
        assert "application/pdf" in hdrs["Accept"]
    idx_gets = [(u, h) for u, h in recorded_gets if u.endswith("/")]
    assert len(idx_gets) == 1
    assert idx_gets[0][1]["User-Agent"] == PDF_USER_AGENT
    assert "text/html" in idx_gets[0][1]["Accept"]

    entry1 = manifest1["regions"]["sk_trnava_ttsk"]
    assert entry1["source_etag"] == '"pdf1-v1"|"pdf2-v1"|"reg-v1"'

    # --- Run 2: HEAD Smart Skip on combined multi-PDF ETags + regional ETag ---
    recorded_heads: list[tuple[str, dict[str, str] | None]] = []

    def s2_head(url: str, **kw: Any) -> FakeResponse:
        recorded_heads.append((url, kw.get("headers")))
        if url.endswith("207101.pdf"):
            return FakeResponse(headers={"ETag": '"pdf1-v1"'})
        if url.endswith("207102.pdf"):
            return FakeResponse(headers={"ETag": '"pdf2-v1"'})
        return FakeResponse(headers={"ETag": '"reg-v1"'})

    def s2_get(url: str, **kw: Any) -> FakeResponse:
        if url.endswith("/"):
            return FakeResponse(body=index_html)
        raise AssertionError(f"Unexpected GET on Smart Skip: {url}")

    s2 = MagicMock(spec=requests.Session)
    s2.headers = {}
    s2.head.side_effect = s2_head
    s2.get.side_effect = s2_get

    out2 = tmp_path / "out2"
    _, statuses2, code2 = run_pipeline(
        config_path=cfg_path,
        out_dir=out2,
        previous_manifest_path=out1 / "manifest.json",
        reference_date=ref_date,
        session=s2,
    )
    assert code2 == 0
    assert statuses2 == {"sk_trnava_ttsk": "skipped_head"}
    assert len(gen_calls) == 1
    pdf_heads = [h for u, h in recorded_heads if u.endswith(".pdf")]
    assert len(pdf_heads) == 2
    assert all(h is not None and h["User-Agent"] == PDF_USER_AGENT for h in pdf_heads)

    # --- Run 3: ETag changed on PDF 2, identical bytes -> skipped_sha256 ---
    def s3_head(url: str, **kw: Any) -> FakeResponse:
        if url.endswith("207101.pdf"):
            return FakeResponse(headers={"ETag": '"pdf1-v1"'})
        if url.endswith("207102.pdf"):
            return FakeResponse(headers={"ETag": '"pdf2-v2"'})
        return FakeResponse(headers={"ETag": '"reg-v1"'})

    def s3_get(url: str, **kw: Any) -> FakeResponse:
        if url.endswith("/"):
            return FakeResponse(body=index_html)
        if url.endswith("207101.pdf"):
            return FakeResponse(headers={"ETag": '"pdf1-v1"'}, body=pdf1_bytes)
        if url.endswith("207102.pdf"):
            return FakeResponse(headers={"ETag": '"pdf2-v2"'}, body=pdf2_bytes)
        return FakeResponse(headers={"ETag": '"reg-v1"'}, body=regional_zip_bytes)

    s3 = MagicMock(spec=requests.Session)
    s3.headers = {}
    s3.head.side_effect = s3_head
    s3.get.side_effect = s3_get

    out3 = tmp_path / "out3"
    manifest3, statuses3, code3 = run_pipeline(
        config_path=cfg_path,
        out_dir=out3,
        previous_manifest_path=out1 / "manifest.json",
        reference_date=ref_date,
        session=s3,
    )
    assert code3 == 0
    assert statuses3 == {"sk_trnava_ttsk": "skipped_sha256"}
    assert len(gen_calls) == 1
    assert manifest3["regions"]["sk_trnava_ttsk"]["source_etag"] == '"pdf1-v1"|"pdf2-v2"|"reg-v1"'


def test_validate_db_min_valid_coords_pct_thresholds(tmp_path: Path) -> None:
    files = sample_cz_sk_gtfs_files()
    # 5 stops total, 1 with out-of-bounds (0.0, 0.0) -> 80.0% valid coordinates
    files["stops.txt"] = (
        "stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station,platform_code,zone_id,wheelchair_boarding\n"
        "S_CESKA,Česká,49.19721987,16.60543219,0,P_CESKA,1,100,1\n"
        "P_CESKA,Česká,49.19722000,16.60543000,1,,,100,1\n"
        "S_HLAVNI,Hlavní nádraží,49.19055555,16.61299999,0,,2,100,1\n"
        "S_TRENCIN,Trenčín,48.89451999,18.04436111,0,,A,1,2\n"
        "S_ZERO,Nitra nula,0.0,0.0,0,,1,1,1\n"
    )
    gtfs_zip = make_gtfs_zip(tmp_path / "coords80.zip", files)

    db_default = tmp_path / "coords80_default.db"
    build_gtfs_sqlite(gtfs_zip, db_default, region_id="sk_unknown_default")
    ref_date = dt.date(2026, 6, 1)

    # Default threshold (90.0%) fails when valid_coords_pct == 80.0%
    res_def = validate_database(db_default, smoke_test_stop="ceska", reference_date=ref_date)
    assert not res_def.ok
    assert res_def.stats["quality"]["valid_coords_pct"] == 80.0
    assert res_def.stats["quality"]["min_valid_coords_pct"] == 90.0
    assert any("min required 90.0%" in e for e in res_def.errors)

    # Explicit threshold 75.0% passes with a below-90% warning
    res_pass = validate_database(
        db_default,
        smoke_test_stop="ceska",
        reference_date=ref_date,
        min_valid_coords_pct=75.0,
    )
    assert res_pass.ok, res_pass.errors
    assert res_pass.stats["quality"]["min_valid_coords_pct"] == 75.0
    assert any("below 90%" in w for w in res_pass.warnings)

    # Explicit threshold 85.0% fails because 80.0% < 85.0%
    res_fail = validate_database(
        db_default,
        smoke_test_stop="ceska",
        reference_date=ref_date,
        min_valid_coords_pct=85.0,
    )
    assert not res_fail.ok
    assert any("min required 85.0%" in e for e in res_fail.errors)

    # Region-config threshold lookup (sk_nitra_nsk -> 80.0% in config/regions.json) passes at 80.0%
    db_nitra = tmp_path / "coords80_nitra.db"
    build_gtfs_sqlite(gtfs_zip, db_nitra, region_id="sk_nitra_nsk")
    res_nitra = validate_database(db_nitra, smoke_test_stop="ceska", reference_date=ref_date)
    assert res_nitra.ok, res_nitra.errors
    assert res_nitra.stats["quality"]["min_valid_coords_pct"] == 80.0
    assert any("below 90%" in w for w in res_nitra.warnings)


def test_pipeline_single_file_fallback_snapshot_and_martin_referer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.build_pipeline as bp
    from scripts.mhd_gtfs_common import PDF_USER_AGENT

    monkeypatch.setattr(bp, "REPO_ROOT", tmp_path)
    snap_raw = json.dumps({"version": "2026-12-14 22:08:52", "links": {"1": {}}}).encode("utf-8")
    snap_gz = tmp_path / "config" / "martin_snap.json.gz"
    snap_gz.parent.mkdir(parents=True, exist_ok=True)
    snap_gz.write_bytes(gzip.compress(snap_raw))
    snap_sha = hashlib.sha256(snap_raw).hexdigest()

    cfg = {
        "schema_version": 1,
        "release_tag": "data-v1",
        "regions": [
            {
                "id": "sk_zilina_zsk",
                "enabled": True,
                "country": "SK",
                "timezone": "Europe/Bratislava",
                "name": {"cs": "Žilina + Martin", "sk": "Žilina + Martin"},
                "bbox": {"min_lat": 48.05, "min_lon": 18.40, "max_lat": 49.59, "max_lon": 20.06},
                "generated_gtfs": [
                    {
                        "generator": "martin_mhd_json_osm",
                        "source_url": "https://mhdmt.sk/uploads/timetables.json",
                        "fallback_source_path": "config/martin_snap.json.gz",
                        "artifact_filename": "mhd_martin_gtfs.zip",
                    }
                ],
                "gtfs_urls": ["https://example.test/sad-zilina.zip"],
                "smoke_test_stop": "sihot",
                "db_filename": "region_sk_zilina_zsk.db.gz",
            }
        ],
    }
    cfg_path = tmp_path / "regions_martin.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    regional_zip_bytes = make_gtfs_zip(tmp_path / "reg.zip", sample_cz_sk_gtfs_files()).read_bytes()
    regional_sha = hashlib.sha256(regional_zip_bytes).hexdigest()
    mhd_zip_bytes = make_gtfs_zip(tmp_path / "mhd.zip", _sample_second_feed_colliding_ids()).read_bytes()

    gen_calls: list[bytes] = []

    def fake_gen_martin(*, output_zip_path: Path, source_path: Path, source_url: str, **_kw: Any) -> dict[str, Any]:
        gen_calls.append(source_path.read_bytes())
        assert source_url == "https://mhdmt.sk/uploads/timetables.json"
        output_zip_path.write_bytes(mhd_zip_bytes)
        return {"output_zip": str(output_zip_path)}

    monkeypatch.setattr(bp, "generate_martin_mhd_gtfs", fake_gen_martin)

    ref_date = dt.date(2026, 6, 1)
    expected_combined_sha = bp._combine_sha256_digests([snap_sha, regional_sha])

    # Run 1: mhdmt.sk returns HTTP 403 -> falls back to gzipped snapshot with identical SHA-256
    recorded_gets: list[tuple[str, dict[str, str] | None]] = []

    def s1_get(url: str, **kw: Any) -> FakeResponse:
        recorded_gets.append((url, kw.get("headers")))
        if "mhdmt.sk" in url:
            return FakeResponse(status_code=403)
        return FakeResponse(headers={"ETag": '"zil-v1"'}, body=regional_zip_bytes)

    s1 = MagicMock(spec=requests.Session)
    s1.headers = {}
    s1.get.side_effect = s1_get

    out1 = tmp_path / "out1"
    manifest1, statuses1, code1 = run_pipeline(
        config_path=cfg_path,
        out_dir=out1,
        reference_date=ref_date,
        session=s1,
    )
    assert code1 == 0
    assert statuses1 == {"sk_zilina_zsk": "rebuilt"}
    assert len(gen_calls) == 1
    assert gen_calls[0] == snap_raw
    assert (out1 / "mhd_martin_gtfs.zip").read_bytes() == mhd_zip_bytes
    assert manifest1["regions"]["sk_zilina_zsk"]["source_sha256"] == expected_combined_sha

    mhdmt_gets = [h for u, h in recorded_gets if "mhdmt.sk" in u]
    assert len(mhdmt_gets) == 1
    assert mhdmt_gets[0] is not None
    assert mhdmt_gets[0]["Referer"] == "https://www.dpmmartin.sk/"
    assert mhdmt_gets[0]["User-Agent"] == PDF_USER_AGENT
    assert "application/json" in mhdmt_gets[0]["Accept"]

    # Run 2: HEAD 403 + GET 403 -> snapshot fallback yields identical source_sha256 -> skipped_sha256
    recorded_heads: list[tuple[str, dict[str, str] | None]] = []

    def s2_head(url: str, **kw: Any) -> FakeResponse:
        recorded_heads.append((url, kw.get("headers")))
        if "mhdmt.sk" in url:
            return FakeResponse(status_code=403)
        return FakeResponse(headers={"ETag": '"zil-v2"'})

    s2 = MagicMock(spec=requests.Session)
    s2.headers = {}
    s2.head.side_effect = s2_head
    s2.get.side_effect = s1_get

    out2 = tmp_path / "out2"
    manifest2, statuses2, code2 = run_pipeline(
        config_path=cfg_path,
        out_dir=out2,
        previous_manifest_path=out1 / "manifest.json",
        reference_date=ref_date,
        session=s2,
    )
    assert code2 == 0
    assert statuses2 == {"sk_zilina_zsk": "skipped_sha256"}
    assert len(gen_calls) == 1  # Generator NOT re-run on SHA-256 skip
    assert manifest2["regions"]["sk_zilina_zsk"]["source_sha256"] == expected_combined_sha

    mhdmt_heads = [h for u, h in recorded_heads if "mhdmt.sk" in u]
    assert len(mhdmt_heads) == 1
    assert mhdmt_heads[0] is not None
    assert mhdmt_heads[0]["Referer"] == "https://www.dpmmartin.sk/"


def test_pipeline_atomic_artifact_not_promoted_on_validation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.build_pipeline as bp

    def _write_cfg(path: Path, smoke_stop: str) -> None:
        cfg = {
            "schema_version": 1,
            "release_tag": "data-v1",
            "regions": [
                {
                    "id": "sk_nitra_nsk",
                    "enabled": True,
                    "country": "SK",
                    "timezone": "Europe/Bratislava",
                    "name": {"cs": "Nitra", "sk": "Nitra"},
                    "bbox": {"min_lat": 47.73, "min_lon": 17.57, "max_lat": 48.85, "max_lon": 19.05},
                    "generated_gtfs": [
                        {
                            "generator": "nitra_mhd_pdf_osm",
                            "pdf_url": "https://example.test/Nitra-2026.pdf",
                            "artifact_filename": "mhd_nitra_gtfs.zip",
                        }
                    ],
                    "smoke_test_stop": smoke_stop,
                    "db_filename": "region_sk_nitra_nsk.db.gz",
                }
            ],
        }
        path.write_text(json.dumps(cfg), encoding="utf-8")

    mhd_zip_bytes = make_gtfs_zip(tmp_path / "nitra.zip", sample_cz_sk_gtfs_files()).read_bytes()
    monkeypatch.setattr(
        bp,
        "generate_nitra_mhd_gtfs",
        lambda *, output_zip_path, **_kw: output_zip_path.write_bytes(mhd_zip_bytes) or {"output_zip": str(output_zip_path)},
    )

    s = MagicMock(spec=requests.Session)
    s.headers = {}
    s.get.side_effect = lambda url, **kw: FakeResponse(
        headers={"ETag": '"nr-v1"'},
        body=b"%PDF-1.4\n%nitra\n",
    )
    ref_date = dt.date(2026, 6, 1)

    # Run 1: valid build establishes previous manifest
    cfg_ok = tmp_path / "cfg_ok.json"
    _write_cfg(cfg_ok, "ceska")
    out1 = tmp_path / "out1"
    manifest1, statuses1, code1 = run_pipeline(
        config_path=cfg_ok,
        out_dir=out1,
        reference_date=ref_date,
        session=s,
    )
    assert code1 == 0
    assert statuses1 == {"sk_nitra_nsk": "rebuilt"}
    assert (out1 / "mhd_nitra_gtfs.zip").exists()
    assert (out1 / "region_sk_nitra_nsk.db.gz").exists()

    # Run 2: validate_database fails -> fallback_previous; artifact MUST NOT be promoted into out2
    cfg_bad = tmp_path / "cfg_bad.json"
    _write_cfg(cfg_bad, "nonexistent_stop_xyz")
    out2 = tmp_path / "out2"
    manifest2, statuses2, code2 = run_pipeline(
        config_path=cfg_bad,
        out_dir=out2,
        previous_manifest_path=out1 / "manifest.json",
        force_rebuild=True,
        reference_date=ref_date,
        session=s,
    )
    assert code2 == 0
    assert statuses2 == {"sk_nitra_nsk": "fallback_previous"}
    assert manifest2["regions"]["sk_nitra_nsk"] == manifest1["regions"]["sk_nitra_nsk"]
    assert not (out2 / "mhd_nitra_gtfs.zip").exists()
    assert not (out2 / "region_sk_nitra_nsk.db.gz").exists()
    assert not list(out2.glob(".*.tmp"))

    # Run 3: no previous manifest -> failed_no_previous; artifact MUST NOT be promoted into out3
    out3 = tmp_path / "out3"
    _, statuses3, code3 = run_pipeline(
        config_path=cfg_bad,
        out_dir=out3,
        reference_date=ref_date,
        session=s,
    )
    assert code3 == 1
    assert statuses3 == {"sk_nitra_nsk": "failed_no_previous"}
    assert not (out3 / "mhd_nitra_gtfs.zip").exists()
    assert not (out3 / "region_sk_nitra_nsk.db.gz").exists()
    assert not list(out3.glob(".*.tmp"))






