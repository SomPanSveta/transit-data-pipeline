#!/usr/bin/env python3
"""Deterministic JSON + OpenStreetMap -> GTFS generator for MHD Martin / Vrútky.

Parses the official DPMM timetable feed `https://mhdmt.sk/uploads/timetables.json`
(embedded by `https://www.dpmmartin.sk/timetables-by-step`), resolves all 98 stop
coordinates and route shapes from OpenStreetMap via Overpass API, evaluates exact
2026/2027 service calendars using official `minedu.sk` Žilinský kraj school
holidays + Slovak public holidays + DPMM date marks, and emits a deterministic
GTFS ZIP package verifiable with MobilityData `gtfs-validator`.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import logging
import re
import statistics
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mhd_gtfs_common import (
    AGENCY_LANG,
    AGENCY_TIMEZONE,
    DEFAULT_OVERPASS_URLS,
    FEED_LANG,
    ParsedStopTime,
    ParsedTrip,
    ResolvedStop,
    _read_osm_cache,
    _write_osm_cache,
    browser_headers,
    build_calendar_rows_from_service_dates,
    derive_slovak_public_holidays,
    format_gtfs_time,
    get_minedu_school_holidays_2026_2027,
    haversine_m,
    normalize_stop_name,
    parse_slovak_date_list,
    route_visual_style,
    run_gtfs_validator,
    write_gtfs_zip,
)
from mhd_gtfs_common import (
    build_osm_shapes_for_trips as _common_build_osm_shapes_for_trips,
)
from mhd_gtfs_common import fetch_osm_bundle as _common_fetch_osm_bundle
from mhd_gtfs_common import resolve_stops_from_osm as _common_resolve_stops_from_osm

DEFAULT_SOURCE_URL = "https://mhdmt.sk/uploads/timetables.json"
DEFAULT_OSM_CACHE_PATH = SCRIPT_DIR.parent / "config" / "martin_mhd_osm_cache.json.gz"

# Tight bounding box covering Martin, Vrútky, Bystrička, Turčianske Kľačany, and Lipovec.
MARTIN_MHD_BBOX: dict[str, float] = {
    "min_lat": 49.020,
    "min_lon": 18.860,
    "max_lat": 49.140,
    "max_lon": 18.970,
}

VALID_FROM = dt.date(2026, 12, 13)
VALID_TO = dt.date(2027, 12, 11)

AGENCY_ID = "DPMM"
AGENCY_NAME = "MHD Martin / Vrútky (Dopravný podnik mesta Martin, s. r. o.)"
AGENCY_URL = "https://www.dpmmartin.sk"
AGENCY_PHONE = "+421 945 505 060"

FEED_PUBLISHER_NAME = "Spojka Transit Data Pipeline (DPMM JSON + OpenStreetMap)"
FEED_PUBLISHER_URL = "https://www.dpmmartin.sk/timetables-by-step/"
FEED_CONTACT_URL = "https://www.dpmmartin.sk/kontakt/"

# Calendar marks in `timetables.json` that restrict operating dates.
CALENDAR_MARK_CODES: frozenset[str] = frozenset({"20", "22", "25", "27", "44"})

DEFAULT_CALENDAR_MARK_DEFS: dict[str, str] = {
    "20": "nepremáva 24.12.2026",
    "22": "nepremáva 31.12.2026",
    "25": "nepremáva 24.12.2026, 31.12.2026",
    "27": (
        "nepremáva od 24.12.2026 do 26.12.2026, 1.1.2027, 6.1.2027, 26.3.2027, "
        "29.3.2027, 1.5.2027, 8.5.2027, 5.7.2027, 29.8.2027, 15.9.2027, 1.11.2027"
    ),
    "44": "premáva iba 24.12. a 31.12.",
}

# Verified OSM naming aliases where DPMM timetable stop names differ from OSM tags.
OSM_STOP_ALIASES: dict[str, str] = {
    "ambra pietra": "a pietra",
    "bystricka breziny": "__feature_pod_brezinou__",
    "cervenej armady i": "c armady i",
    "cervenej armady ii": "c armady ii",
    "kolonia hviezda i": "kol hviezda i",
    "kolonia hviezda ii": "kol hviezda ii",
    "kolonia hviezda konecna": "kol hviezda konecna",
    "kosuty campo di martin": "campo di martin",
    "mladeze": "strane mladeze",
    "ms bagarova": "podhaj ms bagarova",
    "oc tulip": "tulip",
    "oc turiec": "__feature_oc_turiec__",
    "sever obchodny dom": "sever obch dom",
    "turcianske klacany": "turc klacany",
    "vrutky evanjelicky kostol": "vrutky ev kostol",
    "vrutky karvasa a blahovca i": "vrutky ul karvasa a blahovca i",
    "vrutky karvasa a blahovca ii": "vrutky ul karvasa a blahovca ii",
    "vrutky m r stefanika": "vrutky ul m r stefanika",
    "vrutky razcestie karvasa a blahovca": "vrutky razc karvasa a blahovca",
    "vrutky sladkovicova": "vrutky ul sladkovicova",
    "vrutky sv cyrila a metoda i": "vrutky ul sv cyrila a metoda i",
    "vrutky sv cyrila a metoda ii": "vrutky ul sv cyrila a metoda ii",
    "zs alexandra dubceka": "zs a dubceka",
    "zs antona bernolaka": "zs tomasikova",
    "zs priehradna": "priekopa zs priehradna",
}

MARTIN_EXTRA_FEATURE_KEYS: dict[str, str] = {
    "OC Turiec": "__feature_oc_turiec__",
    "Pod Brezinou": "__feature_pod_brezinou__",
}

logger = logging.getLogger(__name__)


def download_source_json(
    source_url: str,
    dest_path: Path,
    timeout: int = 45,
) -> Path:
    """Download official DPMM `timetables.json` with browser headers."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    headers = browser_headers("application/json,*/*")
    with requests.get(source_url, headers=headers, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        with dest_path.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=128 * 1024):
                if chunk:
                    fh.write(chunk)
    return dest_path


def fetch_osm_bundle(
    bbox: dict[str, float] = MARTIN_MHD_BBOX,
    *,
    extra_feature_names: Sequence[str] = ("OC Turiec", "Pod Brezinou"),
    route_modes: Sequence[str] = ("bus",),
    overpass_urls: Sequence[str] = DEFAULT_OVERPASS_URLS,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """Fetch stops, auxiliary named features, bus route relations, and streets from Overpass."""
    return _common_fetch_osm_bundle(
        bbox,
        extra_feature_names=extra_feature_names,
        route_modes=route_modes,
        overpass_urls=overpass_urls,
        timeout_sec=timeout_sec,
    )


def _nearest_highway_point(
    lat: float,
    lon: float,
    osm_payload: dict[str, Any],
) -> tuple[float, float] | None:
    """Project `(lat, lon)` onto the nearest non-private OSM highway segment in `osm_payload`."""
    import math

    cos_lat = math.cos(math.radians(lat))
    m_per_lat = 111_194.93
    m_per_lon = m_per_lat * cos_lat
    best_dist = float("inf")
    best_pt: tuple[float, float] | None = None

    for el in osm_payload.get("elements", []):
        if el.get("type") != "way":
            continue
        tags = el.get("tags") or {}
        hw = str(tags.get("highway") or "").strip().lower()
        if not hw or tags.get("public_transport") == "platform":
            continue
        if tags.get("access") in ("private", "no") and tags.get("bus") not in ("yes", "designated"):
            continue
        geom = el.get("geometry")
        if not isinstance(geom, list) or len(geom) < 2:
            continue
        for i in range(len(geom) - 1):
            u_lat, u_lon = float(geom[i]["lat"]), float(geom[i]["lon"])
            v_lat, v_lon = float(geom[i + 1]["lat"]), float(geom[i + 1]["lon"])
            dx = (v_lon - u_lon) * m_per_lon
            dy = (v_lat - u_lat) * m_per_lat
            px = (lon - u_lon) * m_per_lon
            py = (lat - u_lat) * m_per_lat
            lsq = dx * dx + dy * dy
            t = 0.0 if lsq <= 1e-9 else max(0.0, min(1.0, (px * dx + py * dy) / lsq))
            perp = math.hypot(px - t * dx, py - t * dy)
            if perp < best_dist:
                best_dist = perp
                best_pt = (
                    round(u_lat + t * (v_lat - u_lat), 6),
                    round(u_lon + t * (v_lon - u_lon), 6),
                )

    return best_pt


def resolve_stops_from_osm(
    stop_names: Sequence[str],
    osm_payload: dict[str, Any],
    *,
    stop_id_prefix: str = "mt_",
    city_prefixes: Sequence[str] = ("martin", "vrutky"),
    stop_aliases: dict[str, str] | None = None,
    extra_feature_keys: dict[str, str] | None = None,
) -> dict[str, ResolvedStop]:
    """Deterministically resolve every Martin/Vrútky stop name to OSM coordinates."""
    aliases = OSM_STOP_ALIASES if stop_aliases is None else stop_aliases
    feat_keys = MARTIN_EXTRA_FEATURE_KEYS if extra_feature_keys is None else extra_feature_keys
    resolved = _common_resolve_stops_from_osm(
        stop_names,
        osm_payload,
        stop_id_prefix=stop_id_prefix,
        city_prefixes=city_prefixes,
        stop_aliases=aliases,
        extra_feature_keys=feat_keys,
    )
    # Snap auxiliary non-bus-stop feature centroids/localities (e.g. `Pod Brezinou`)
    # onto the adjacent public highway road so road routing & shape matching remain exact.
    feature_values = set(feat_keys.values())
    for sname, st in list(resolved.items()):
        if aliases.get(normalize_stop_name(sname)) in feature_values:
            snapped = _nearest_highway_point(st.stop_lat, st.stop_lon, osm_payload)
            if snapped is not None:
                resolved[sname] = ResolvedStop(
                    stop_id=st.stop_id,
                    stop_name=st.stop_name,
                    stop_lat=snapped[0],
                    stop_lon=snapped[1],
                    wheelchair_boarding=st.wheelchair_boarding,
                )
    return resolved


def build_osm_shapes_for_trips(
    trips: Sequence[ParsedTrip],
    stops_by_name: dict[str, ResolvedStop],
    osm_payload: dict[str, Any],
    max_validator_stop_dist_m: float = 98.0,
    *,
    shape_prefix: str = "shp_mt_",
    route_types: dict[str, int] | None = None,
) -> tuple[dict[int, str], list[dict[str, Any]]]:
    """Build street-accurate `shapes.txt` from OSM route relations + OSM highway router."""
    return _common_build_osm_shapes_for_trips(
        trips,
        stops_by_name,
        osm_payload,
        shape_prefix=shape_prefix,
        route_types=route_types,
        max_validator_stop_dist_m=max_validator_stop_dist_m,
    )


def _resolve_day_type_map(dir_obj: dict[str, Any]) -> dict[str, str]:
    """Resolve `dayTypeRef` transitively (`d -> c -> b -> a`) with cycle guard, skipping `dayTypeEmpty`."""
    empty = set(dir_obj.get("dayTypeEmpty") or ())
    refs = dir_obj.get("dayTypeRef") or {}
    resolved: dict[str, str] = {}
    for dt_code in ("a", "b", "c", "d"):
        if dt_code in empty:
            continue
        cur = dt_code
        seen: set[str] = set()
        while cur in refs:
            if cur in seen:
                raise ValueError(f"Cycle detected in dayTypeRef: {refs!r}")
            seen.add(cur)
            cur = str(refs[cur])
        if cur in empty:
            continue
        resolved[dt_code] = cur
    return resolved


def _parse_minute_and_marks(
    raw_val: int | str,
    known_marks: set[str],
) -> tuple[int, tuple[str, ...], tuple[str, ...]]:
    """Parse JSON departure entry (e.g. `43`, `'45Z'`, `'25 44 T'`) into `(minute, cal_marks, trip_marks)`."""
    if isinstance(raw_val, int):
        return raw_val, (), ()
    text = str(raw_val).strip()
    m = re.match(r"^(\d+)(.*)$", text)
    if not m:
        raise ValueError(f"Unexpected departure minute format: {raw_val!r}")
    minute = int(m.group(1))
    rest = m.group(2).strip()
    tokens: list[str] = []
    for part in rest.split():
        if part in known_marks or part in CALENDAR_MARK_CODES:
            tokens.append(part)
        else:
            tokens.extend(list(part))
    cal_marks = tuple(sorted(t for t in tokens if t in CALENDAR_MARK_CODES))
    trip_marks = tuple(sorted(t for t in tokens if t not in CALENDAR_MARK_CODES))
    return minute, cal_marks, trip_marks


def _natural_line_sort_key(line_id: str) -> tuple[int, str]:
    m = re.match(r"^(\d+)(.*)$", line_id.strip())
    if m:
        return (int(m.group(1)), m.group(2))
    return (9999, line_id)


def _compute_day_type_base_dates(
    valid_from: dt.date = VALID_FROM,
    valid_to: dt.date = VALID_TO,
) -> dict[str, set[dt.date]]:
    """Compute exact 2026/2027 date sets for DPMM day types `a, b, c, d`."""
    public_holidays = derive_slovak_public_holidays(valid_from, valid_to)
    school_holidays = get_minedu_school_holidays_2026_2027(
        "ZA", valid_from=valid_from, valid_to=valid_to
    )
    dates_by_dt: dict[str, set[dt.date]] = {"a": set(), "b": set(), "c": set(), "d": set()}
    cur = valid_from
    while cur <= valid_to:
        iso = cur.isoweekday()
        is_pub = cur in public_holidays
        if is_pub or iso == 7:
            dates_by_dt["d"].add(cur)
        elif iso == 6:
            dates_by_dt["c"].add(cur)
        elif cur in school_holidays:
            dates_by_dt["b"].add(cur)
        else:
            dates_by_dt["a"].add(cur)
        cur += dt.timedelta(days=1)
    return dates_by_dt


def _evaluate_martin_trip_dates(
    day_types: Sequence[str],
    cal_marks: tuple[str, ...],
    day_type_dates: dict[str, set[dt.date]],
    mark_defs: dict[str, str],
    valid_from: dt.date = VALID_FROM,
    valid_to: dt.date = VALID_TO,
) -> set[dt.date]:
    """Evaluate exact active dates for a `(day_types, cal_marks)` combination."""
    active: set[dt.date] = set()
    for dt_code in day_types:
        active |= day_type_dates[dt_code]

    for mk in cal_marks:
        desc = mark_defs.get(mk) or DEFAULT_CALENDAR_MARK_DEFS.get(mk)
        if not desc:
            raise ValueError(f"Missing calendar definition for Martin mark {mk!r}")
        normalized = " ".join(desc.split())
        low = normalized.lower()
        dates = parse_slovak_date_list(normalized, valid_from, valid_to)
        if low.startswith("premáva iba ") or low.startswith("premáva len "):
            active &= dates
        elif low.startswith("nepremáva "):
            active -= dates
        elif low.startswith("premáva "):
            active &= dates
        else:
            raise ValueError(f"Unrecognized Martin calendar mark text {desc!r} for {mk!r}")

    return active


def _reconstruct_direction_chains(
    dir_obj: dict[str, Any],
    canon_dt: str,
) -> list[dict[str, Any]]:
    """Reconstruct ordered trip stop-time chains for one `(direction, canonical dayType)`."""
    known_marks = set((dir_obj.get("marks") or {}).keys())
    st_keys = sorted(dir_obj["stations"].keys(), key=int)

    station_deps: list[list[tuple[int, tuple[str, ...], tuple[str, ...], int, str]]] = []
    for s_idx, sk in enumerate(st_keys):
        st = dir_obj["stations"][sk]
        hours = (st.get("times") or {}).get(canon_dt) or {}
        deps: list[tuple[int, tuple[str, ...], tuple[str, ...], int, str]] = []
        for h_str, mlist in hours.items():
            h = int(h_str)
            for mv in mlist:
                minute, cal_marks, trip_marks = _parse_minute_and_marks(mv, known_marks)
                t_min = h * 60 + minute
                deps.append((t_min, cal_marks, trip_marks, s_idx, st["name"]))
        deps.sort(key=lambda x: (x[0], x[1], x[2]))
        station_deps.append(deps)

    active_chains: list[dict[str, Any]] = []
    for s_idx, deps in enumerate(station_deps):
        for t_min, cal_marks, trip_marks, _, sname in deps:
            best_chain: dict[str, Any] | None = None
            best_score: tuple[int, int] | None = None
            for chain in active_chains:
                if chain["last_idx"] >= s_idx:
                    continue
                if chain["cal"] != cal_marks or chain["non_cal"] != trip_marks:
                    continue
                dt_diff = t_min - chain["last_t"]
                if dt_diff < 0 and chain["last_t"] >= 22 * 60 and t_min < 4 * 60:
                    dt_diff += 1440
                if dt_diff < 0 or dt_diff > 25:
                    continue
                score = (s_idx - chain["last_idx"], dt_diff)
                if best_score is None or score < best_score:
                    best_score = score
                    best_chain = chain

            if best_chain is not None:
                actual_t = t_min
                if actual_t < best_chain["last_t"] and best_chain["last_t"] >= 22 * 60 and actual_t < 4 * 60:
                    actual_t += 1440
                best_chain["last_t"] = actual_t
                best_chain["last_idx"] = s_idx
                best_chain["stops"].append((s_idx, sname, actual_t))
            else:
                active_chains.append(
                    {
                        "last_t": t_min,
                        "last_idx": s_idx,
                        "cal": cal_marks,
                        "non_cal": trip_marks,
                        "stops": [(s_idx, sname, t_min)],
                    }
                )

    return active_chains


def _infer_terminal_target(
    chain: dict[str, Any],
    st_keys: Sequence[str],
    stations: dict[str, Any],
    marks_desc: dict[str, str],
    known_stop_names: set[str],
) -> str | None:
    """Determine the missing final arrival stop name (`st[-1]` or short-turn target) if needed."""
    last_idx = int(chain["stops"][-1][0])
    last_name = str(chain["stops"][-1][1])
    non_cal = chain["non_cal"]

    for mk in non_cal:
        desc = marks_desc.get(mk, "")
        # `nepremáva cez zastávku Priekopa, Nová Neografia` -> ends at preceding stop
        if desc.lower().startswith("nepremáva cez zastávku "):
            excluded = desc[len("nepremáva cez zastávku "):].strip()
            if last_idx + 1 < len(st_keys):
                nxt_name = stations[st_keys[last_idx + 1]]["name"]
                if normalize_stop_name(nxt_name) == normalize_stop_name(excluded):
                    return None

        # `premáva iba po zastávku <STOP>[ a ďalej ...]`
        m_iba = re.search(
            r"premáva iba po zastávku\s+(.+?)(?:\s+a\s+ďalej\b|$)",
            desc,
            flags=re.IGNORECASE,
        )
        if m_iba:
            target_raw = m_iba.group(1).strip().rstrip(".")
            if normalize_stop_name(target_raw) == normalize_stop_name(last_name):
                return None
            if last_idx + 1 < len(st_keys):
                nxt_name = stations[st_keys[last_idx + 1]]["name"]
                if normalize_stop_name(nxt_name) == normalize_stop_name(target_raw):
                    return nxt_name
            for cand in sorted(known_stop_names):
                if normalize_stop_name(cand) == normalize_stop_name(target_raw):
                    return cand

        # `od zastávky <STOP> pokračuje ako linka ...`
        m_od = re.search(
            r"od zastávky\s+(.+?)\s+pokračuje\b",
            desc,
            flags=re.IGNORECASE,
        )
        if m_od:
            target_raw = m_od.group(1).strip().rstrip(".")
            if normalize_stop_name(target_raw) == normalize_stop_name(last_name):
                return None
            if last_idx + 1 < len(st_keys):
                nxt_name = stations[st_keys[last_idx + 1]]["name"]
                if normalize_stop_name(nxt_name) == normalize_stop_name(target_raw):
                    return nxt_name
            for cand in sorted(known_stop_names):
                if normalize_stop_name(cand) == normalize_stop_name(target_raw):
                    return cand

    # Normal trip ending at `st[-1]` when `st[-1]` has no departure times
    if last_idx == len(st_keys) - 2:
        return str(stations[st_keys[-1]]["name"])

    return None


def _build_route_long_name(line_obj: dict[str, Any]) -> str:
    """Build a clean, unambiguous `route_long_name` for a Martin/Vrútky line."""
    dirs = line_obj["directions"]
    dir0 = dirs[0]
    st_keys0 = sorted(dir0["stations"].keys(), key=int)
    s0 = dir0["stations"][st_keys0[0]]["name"]
    s1 = dir0["stations"][st_keys0[-1]]["name"]
    if len(dirs) == 1 and s0 == s1 and len(st_keys0) >= 6:
        mid1 = dir0["stations"][st_keys0[len(st_keys0) // 3]]["name"]
        mid2 = dir0["stations"][st_keys0[(2 * len(st_keys0)) // 3]]["name"]
        return f"{s0} – {mid1} – {mid2} – {s1}"
    return f"{s0} – {s1}"


def generate_martin_mhd_gtfs(
    output_zip_path: Path,
    *,
    source_path: Path | None = None,
    source_url: str = DEFAULT_SOURCE_URL,
    osm_cache_path: Path | None = DEFAULT_OSM_CACHE_PATH,
    refresh_osm_cache: bool = False,
) -> dict[str, Any]:
    """End-to-end deterministic build of `mhd_martin_gtfs.zip`."""
    with tempfile.TemporaryDirectory(prefix="martin_mhd_json_") as tmp_str:
        if source_path is None:
            local_json = Path(tmp_str) / "timetables.json"
            logger.info("Downloading official DPMM timetables.json from %s", source_url)
            download_source_json(source_url, local_json)
        else:
            local_json = Path(source_path)

        raw_bytes = local_json.read_bytes()
        source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        feed_data = json.loads(raw_bytes.decode("utf-8"))

    links: dict[str, Any] = feed_data.get("links") or {}
    if not links:
        raise ValueError("Invalid DPMM timetables.json: missing 'links'")

    all_stop_names = sorted(
        {
            str(st["name"])
            for line_obj in links.values()
            for dir_obj in line_obj.get("directions", [])
            for st in (dir_obj.get("stations") or {}).values()
        }
    )
    known_stop_name_set = set(all_stop_names)

    if osm_cache_path is not None and osm_cache_path.exists() and not refresh_osm_cache:
        logger.info("Loading cached OSM Overpass snapshot from %s", osm_cache_path)
        osm_payload = _read_osm_cache(osm_cache_path)
    else:
        try:
            osm_payload = fetch_osm_bundle(MARTIN_MHD_BBOX)
            if osm_cache_path is not None:
                _write_osm_cache(osm_cache_path, osm_payload)
        except Exception as exc:
            if osm_cache_path is not None and osm_cache_path.exists():
                logger.warning(
                    "Live Overpass query failed (%s); falling back to cached snapshot %s",
                    exc,
                    osm_cache_path,
                )
                osm_payload = _read_osm_cache(osm_cache_path)
            else:
                raise

    stops_by_name = resolve_stops_from_osm(all_stop_names, osm_payload)

    # First pass: reconstruct all raw chains across all 29 lines and 47 directions,
    # and gather observed consecutive inter-stop travel times per line/direction and globally.
    raw_dir_chains: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    dir_pair_deltas: dict[tuple[str, int, str, str], list[int]] = collections.defaultdict(list)
    global_pair_deltas: dict[tuple[str, str], list[int]] = collections.defaultdict(list)
    dir_dt_maps: dict[tuple[str, int], dict[str, str]] = {}

    for line_id, line_obj in links.items():
        for dir_idx, dir_obj in enumerate(line_obj.get("directions") or []):
            dt_map = _resolve_day_type_map(dir_obj)
            dir_dt_maps[(line_id, dir_idx)] = dt_map
            for canon_dt in sorted(set(dt_map.values())):
                chains = _reconstruct_direction_chains(dir_obj, canon_dt)
                raw_dir_chains[(line_id, dir_idx, canon_dt)] = chains
                for chain in chains:
                    stops = chain["stops"]
                    for i in range(len(stops) - 1):
                        _, s_a, t_a = stops[i]
                        _, s_b, t_b = stops[i + 1]
                        delta = t_b - t_a
                        if delta >= 0:
                            dir_pair_deltas[(line_id, dir_idx, s_a, s_b)].append(delta)
                            global_pair_deltas[(s_a, s_b)].append(delta)

    def _estimate_terminal_delta(line_id: str, dir_idx: int, num_dirs: int, prev_stop: str, end_stop: str) -> int:
        if num_dirs == 2:
            rev_deltas = dir_pair_deltas.get((line_id, 1 - dir_idx, end_stop, prev_stop))
            if rev_deltas:
                return max(1, round(statistics.median(rev_deltas)))
        fwd_same = dir_pair_deltas.get((line_id, dir_idx, prev_stop, end_stop))
        if fwd_same:
            return max(1, round(statistics.median(fwd_same)))
        glob_rev = global_pair_deltas.get((end_stop, prev_stop))
        if glob_rev:
            return max(1, round(statistics.median(glob_rev)))
        glob_fwd = global_pair_deltas.get((prev_stop, end_stop))
        if glob_fwd:
            return max(1, round(statistics.median(glob_fwd)))
        st_a = stops_by_name[prev_stop]
        st_b = stops_by_name[end_stop]
        osm_dist_m = haversine_m((st_a.stop_lat, st_a.stop_lon), (st_b.stop_lat, st_b.stop_lon))
        return max(1, round(osm_dist_m / 450.0))

    day_type_dates = _compute_day_type_base_dates(VALID_FROM, VALID_TO)

    # Second pass: finalize stop_times (including terminal arrival) and merge identical trips
    # across day types by unioning their exact evaluated active date sets.
    merged_trips: dict[tuple[Any, ...], dict[str, Any]] = {}
    sorted_lines = sorted(links.keys(), key=_natural_line_sort_key)

    for line_id in sorted_lines:
        line_obj = links[line_id]
        dirs = line_obj.get("directions") or []
        num_dirs = len(dirs)
        for dir_idx, dir_obj in enumerate(dirs):
            dt_map = dir_dt_maps[(line_id, dir_idx)]
            st_keys = sorted(dir_obj["stations"].keys(), key=int)
            stations = dir_obj["stations"]
            marks_desc = dir_obj.get("marks") or {}

            by_canon: dict[str, list[str]] = collections.defaultdict(list)
            for dt_code, canon_dt in dt_map.items():
                by_canon[canon_dt].append(dt_code)

            for canon_dt, dt_codes in sorted(by_canon.items()):
                chains = raw_dir_chains[(line_id, dir_idx, canon_dt)]
                for chain in chains:
                    active_dates = _evaluate_martin_trip_dates(
                        dt_codes,
                        chain["cal"],
                        day_type_dates,
                        marks_desc,
                        VALID_FROM,
                        VALID_TO,
                    )
                    if not active_dates:
                        continue

                    stop_seq: list[tuple[str, int]] = [
                        (sname, t_min) for _, sname, t_min in chain["stops"]
                    ]
                    terminal_stop = _infer_terminal_target(
                        chain, st_keys, stations, marks_desc, known_stop_name_set
                    )
                    if terminal_stop is not None:
                        prev_name, prev_t = stop_seq[-1]
                        delta_min = _estimate_terminal_delta(
                            line_id, dir_idx, num_dirs, prev_name, terminal_stop
                        )
                        stop_seq.append((terminal_stop, prev_t + delta_min))

                    if len(stop_seq) < 2:
                        continue

                    stop_seq_tuple = tuple(stop_seq)
                    merge_key = (line_id, dir_idx, stop_seq_tuple)
                    entry = merged_trips.get(merge_key)
                    if entry is None:
                        merged_trips[merge_key] = {
                            "line_id": line_id,
                            "dir_idx": dir_idx,
                            "stop_seq": stop_seq_tuple,
                            "active_dates": set(active_dates),
                            "tags": set(dt_codes),
                        }
                    else:
                        entry["active_dates"] |= active_dates
                        entry["tags"].update(dt_codes)

    # Deduplicate distinct service date sets into deterministic service_ids.
    unique_date_sets: dict[frozenset[dt.date], tuple[str, set[str]]] = {}
    sorted_merged = sorted(
        merged_trips.values(),
        key=lambda e: (
            _natural_line_sort_key(e["line_id"]),
            e["dir_idx"],
            e["stop_seq"][0][1],
            e["stop_seq"][-1][1],
            e["stop_seq"],
        ),
    )

    for entry in sorted_merged:
        f_dates = frozenset(entry["active_dates"])
        if f_dates not in unique_date_sets:
            unique_date_sets[f_dates] = ("", set(entry["tags"]))
        else:
            unique_date_sets[f_dates][1].update(entry["tags"])

    ordered_date_sets = sorted(
        unique_date_sets.keys(),
        key=lambda fs: (min(fs), max(fs), -len(fs), tuple(sorted(fs))),
    )
    date_set_to_service_id: dict[frozenset[dt.date], str] = {}
    service_dates_by_id: dict[str, set[dt.date]] = {}

    for idx, f_dates in enumerate(ordered_date_sets, 1):
        tag_str = "".join(sorted(unique_date_sets[f_dates][1]))
        service_id = f"SVC_MT_{idx:02d}_{tag_str}"
        date_set_to_service_id[f_dates] = service_id
        service_dates_by_id[service_id] = set(f_dates)

    calendar_rows, calendar_date_rows = build_calendar_rows_from_service_dates(
        service_dates_by_id, VALID_FROM, VALID_TO
    )

    parsed_trips: list[ParsedTrip] = []
    trip_service_ids: list[str] = []
    trip_counters: dict[tuple[str, int], int] = collections.Counter()

    for entry in sorted_merged:
        line_id = entry["line_id"]
        dir_idx = entry["dir_idx"]
        stop_seq = entry["stop_seq"]
        service_id = date_set_to_service_id[frozenset(entry["active_dates"])]
        trip_counters[(line_id, dir_idx)] += 1
        seq_no = trip_counters[(line_id, dir_idx)]

        stop_times = tuple(
            ParsedStopTime(
                stop_name=sname,
                arrival_min=t_min,
                departure_min=t_min,
                is_request_stop=False,
            )
            for sname, t_min in stop_seq
        )
        parsed_trips.append(
            ParsedTrip(
                route_short_name=line_id,
                trip_number=f"{dir_idx}_{seq_no:03d}",
                direction_id=dir_idx,
                calendar_symbols=(),
                wheelchair_accessible=0,
                stop_times=stop_times,
                headsign=stop_seq[-1][0],
                route_type=3,
                agency_id=AGENCY_ID,
            )
        )
        trip_service_ids.append(service_id)

    trip_shapes, shape_rows = build_osm_shapes_for_trips(
        parsed_trips,
        stops_by_name,
        osm_payload,
        shape_prefix="shp_mt_",
    )

    agency_rows = [
        {
            "agency_id": AGENCY_ID,
            "agency_name": AGENCY_NAME,
            "agency_url": AGENCY_URL,
            "agency_timezone": AGENCY_TIMEZONE,
            "agency_lang": AGENCY_LANG,
            "agency_phone": AGENCY_PHONE,
        }
    ]

    feed_version = f"{VALID_FROM.strftime('%Y%m%d')}-{source_sha256[:8]}"
    feed_info_rows = [
        {
            "feed_publisher_name": FEED_PUBLISHER_NAME,
            "feed_publisher_url": FEED_PUBLISHER_URL,
            "feed_lang": FEED_LANG,
            "default_lang": FEED_LANG,
            "feed_start_date": VALID_FROM.strftime("%Y%m%d"),
            "feed_end_date": VALID_TO.strftime("%Y%m%d"),
            "feed_version": feed_version,
            "feed_contact_url": FEED_CONTACT_URL,
        }
    ]

    route_rows: list[dict[str, Any]] = []
    for sort_idx, line_id in enumerate(sorted_lines, 1):
        line_obj = links[line_id]
        is_school = str(line_obj.get("group") or "").lower() == "school"
        r_color, r_text_color = route_visual_style("S" if is_school else line_id)
        route_rows.append(
            {
                "route_id": f"MHD_MT_{line_id}",
                "agency_id": AGENCY_ID,
                "route_short_name": line_id,
                "route_long_name": _build_route_long_name(line_obj),
                "route_type": 3,
                "route_color": r_color,
                "route_text_color": r_text_color,
                "route_sort_order": sort_idx,
            }
        )

    trip_rows: list[dict[str, Any]] = []
    stop_time_rows: list[dict[str, Any]] = []
    referenced_stop_ids: set[str] = set()

    for t_idx, trip in enumerate(parsed_trips):
        trip_id = f"MHD_MT_{trip.route_short_name}_{trip.trip_number}"
        service_id = trip_service_ids[t_idx]
        shape_id = trip_shapes.get(t_idx, "")

        trip_rows.append(
            {
                "route_id": f"MHD_MT_{trip.route_short_name}",
                "service_id": service_id,
                "trip_id": trip_id,
                "trip_headsign": trip.headsign,
                "direction_id": trip.direction_id,
                "shape_id": shape_id,
            }
        )

        last_seq = len(trip.stop_times)
        for seq, pst in enumerate(trip.stop_times, 1):
            st_obj = stops_by_name[pst.stop_name]
            referenced_stop_ids.add(st_obj.stop_id)
            pickup = 1 if seq == last_seq else 0
            dropoff = 1 if seq == 1 else 0
            stop_time_rows.append(
                {
                    "trip_id": trip_id,
                    "arrival_time": format_gtfs_time(pst.arrival_min),
                    "departure_time": format_gtfs_time(pst.departure_min),
                    "stop_id": st_obj.stop_id,
                    "stop_sequence": seq,
                    "pickup_type": pickup,
                    "drop_off_type": dropoff,
                }
            )

    stop_rows: list[dict[str, Any]] = []
    for sname in sorted(stops_by_name, key=lambda n: stops_by_name[n].stop_id):
        st = stops_by_name[sname]
        if st.stop_id not in referenced_stop_ids:
            continue
        stop_rows.append(
            {
                "stop_id": st.stop_id,
                "stop_name": st.stop_name,
                "stop_lat": f"{st.stop_lat:.6f}",
                "stop_lon": f"{st.stop_lon:.6f}",
                "location_type": 0,
                "wheelchair_boarding": st.wheelchair_boarding,
            }
        )

    tables: list[tuple[str, Sequence[str], Sequence[dict[str, Any]]]] = [
        (
            "agency.txt",
            ["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang", "agency_phone"],
            agency_rows,
        ),
        (
            "feed_info.txt",
            [
                "feed_publisher_name",
                "feed_publisher_url",
                "feed_lang",
                "default_lang",
                "feed_start_date",
                "feed_end_date",
                "feed_version",
                "feed_contact_url",
            ],
            feed_info_rows,
        ),
        (
            "stops.txt",
            ["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "wheelchair_boarding"],
            stop_rows,
        ),
        (
            "routes.txt",
            [
                "route_id",
                "agency_id",
                "route_short_name",
                "route_long_name",
                "route_type",
                "route_color",
                "route_text_color",
                "route_sort_order",
            ],
            route_rows,
        ),
    ]
    if calendar_rows:
        tables.append(
            (
                "calendar.txt",
                [
                    "service_id",
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                    "start_date",
                    "end_date",
                ],
                calendar_rows,
            )
        )
    if calendar_date_rows:
        tables.append(
            (
                "calendar_dates.txt",
                ["service_id", "date", "exception_type"],
                calendar_date_rows,
            )
        )
    tables.extend(
        [
            (
                "trips.txt",
                [
                    "route_id",
                    "service_id",
                    "trip_id",
                    "trip_headsign",
                    "direction_id",
                    "shape_id",
                ],
                trip_rows,
            ),
            (
                "stop_times.txt",
                [
                    "trip_id",
                    "arrival_time",
                    "departure_time",
                    "stop_id",
                    "stop_sequence",
                    "pickup_type",
                    "drop_off_type",
                ],
                stop_time_rows,
            ),
        ]
    )
    if shape_rows:
        tables.append(
            (
                "shapes.txt",
                ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
                shape_rows,
            )
        )

    output_zip_path = Path(output_zip_path)
    zip_sha256 = write_gtfs_zip(output_zip_path, tables)

    distinct_shapes = {r["shape_id"] for r in shape_rows}
    summary = {
        "output_zip": str(output_zip_path),
        "zip_size_bytes": output_zip_path.stat().st_size,
        "zip_sha256": zip_sha256,
        "feed_version": feed_version,
        "source_version": feed_data.get("version"),
        "valid_from": VALID_FROM.isoformat(),
        "valid_to": VALID_TO.isoformat(),
        "routes": len(route_rows),
        "stops": len(stop_rows),
        "services": len(service_dates_by_id),
        "calendar_rows": len(calendar_rows),
        "calendar_exceptions": len(calendar_date_rows),
        "trips": len(trip_rows),
        "stop_times": len(stop_time_rows),
        "trips_with_osm_shapes": len(trip_shapes),
        "shapes": len(distinct_shapes),
        "shape_points": len(shape_rows),
    }
    logger.info("Generated MHD Martin/Vrútky GTFS: %s", json.dumps(summary))
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate deterministic GTFS ZIP for MHD Martin / Vrútky from official JSON + OSM."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("out/mhd_martin_gtfs.zip"),
        help="Destination GTFS ZIP path",
    )
    parser.add_argument(
        "--json-path",
        type=Path,
        default=None,
        help="Optional local timetables.json path (downloads from official URL if omitted)",
    )
    parser.add_argument(
        "--source-url",
        default=DEFAULT_SOURCE_URL,
        help="Official DPMM timetables.json URL",
    )
    parser.add_argument(
        "--osm-cache",
        type=Path,
        default=DEFAULT_OSM_CACHE_PATH,
        help="Optional JSON/JSON.GZ cache path for Overpass API payload",
    )
    parser.add_argument(
        "--refresh-osm-cache",
        action="store_true",
        help="Force fresh Overpass API fetch even when --osm-cache exists",
    )
    parser.add_argument(
        "--validator-jar",
        type=Path,
        default=None,
        help="Optional path to official MobilityData gtfs-validator-cli.jar",
    )
    parser.add_argument(
        "--validator-output",
        type=Path,
        default=None,
        help="Directory for gtfs-validator report.json / report.html",
    )
    parser.add_argument(
        "--java-bin",
        default="java",
        help="Java binary path for running gtfs-validator",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    summary = generate_martin_mhd_gtfs(
        output_zip_path=args.output,
        source_path=args.json_path,
        source_url=args.source_url,
        osm_cache_path=args.osm_cache,
        refresh_osm_cache=args.refresh_osm_cache,
    )

    if args.validator_jar is not None:
        rep_dir = args.validator_output or (args.output.parent / "validator_report")
        val_summary = run_gtfs_validator(
            gtfs_zip_path=args.output,
            validator_jar_path=args.validator_jar,
            report_dir=rep_dir,
            java_bin=args.java_bin,
        )
        summary["validation"] = val_summary
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        if val_summary["errors"]:
            logger.error("gtfs-validator reported ERRORS: %s", val_summary["errors"])
            return 1
    else:
        print(json.dumps(summary, indent=2, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    sys.exit(main())
