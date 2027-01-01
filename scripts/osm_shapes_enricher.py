#!/usr/bin/env python3
"""Automatic OpenStreetMap transit route relation `shapes` enricher.

Queries Overpass API (with fallback mirrors, polite User-Agent, timeout, and
retry/backoff) for `type=route` transit relations inside a region's bounding
box, stitches ordered member `way` geometries into smooth continuous polylines
(handling reversed adjacent ways by endpoint proximity and splitting broken
multi-branch discontinuities), matches distinct GTFS trip stop-sequence
patterns by `(ref, compatible route_type)` with monotonic forward progression
and terminal trimming, and populates SQLite `shapes` + `trips.shape_id`.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import logging
import math
import sqlite3
import statistics
import time
from collections.abc import Sequence
from typing import Any

import requests

DEFAULT_OVERPASS_URLS: tuple[str, ...] = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)

OVERPASS_USER_AGENT = (
    "SpojkaTransitDataPipeline/0.4 "
    "(+https://github.com/SomPanSveta/transit-data-pipeline; osm-shapes-enricher)"
)

DEFAULT_OVERPASS_TIMEOUT_SEC = 45.0
EARTH_RADIUS_M = 6_371_000.0
METERS_PER_DEG_LAT = EARTH_RADIUS_M * math.pi / 180.0  # ~111,194.93 m

# Stitching & matching thresholds (meters)
JUNCTION_DEDUP_TOLERANCE_M = 1.5
HEAL_SPLIT_WAY_TOLERANCE_M = 50.0
MAX_CONTINUOUS_WAY_GAP_M = 600.0

MAX_MEDIAN_STOP_DIST_M = 180.0
MAX_ENDPOINT_STOP_DIST_M = 300.0
MAX_P80_STOP_DIST_M = 300.0
BACKWARD_JITTER_TOLERANCE_M = 50.0
MAX_SINGLE_BACKWARD_STEP_M = 250.0
MIN_FORWARD_STEP_RATIO = 0.85

SQLITE_IN_CHUNK_SIZE = 500
SHAPE_INSERT_BATCH_SIZE = 20_000

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class OsmRelationCandidate:
    relation_id: str
    refs: tuple[str, ...]
    osm_mode: str
    coords: tuple[tuple[float, float], ...]
    is_reversed_ptv1: bool = False


@dataclasses.dataclass
class GtfsTripPattern:
    route_id: str
    route_short_name: str
    norm_ref: str
    route_type: int
    direction_id: int
    stop_ids: tuple[str, ...]
    stop_coords: list[tuple[float, float]]
    trip_ids: list[str]


@dataclasses.dataclass(frozen=True)
class PatternMatchResult:
    relation_id: str
    score: float
    median_dist_m: float
    mean_dist_m: float
    first_stop_dist_m: float
    last_stop_dist_m: float
    trimmed_coords: tuple[tuple[float, float], ...]


@dataclasses.dataclass(frozen=True)
class EnrichmentSummary:
    relations_fetched: int
    candidate_polylines: int
    patterns_total: int
    patterns_matched: int
    routes_matched: int
    trips_matched: int
    shapes_inserted: int
    shape_points_inserted: int


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Fast local planar / spherical distance in meters between two (lat, lon) points."""
    lat1, lon1 = a
    lat2, lon2 = b
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    cos_lat = math.cos(math.radians((lat1 + lat2) * 0.5))
    return EARTH_RADIUS_M * math.hypot(dlat, dlon * cos_lat)


def normalize_route_ref(raw: str | None) -> str:
    """Normalize a GTFS route_short_name or single OSM ref token (e.g. ' r 9 ' -> 'R9')."""
    if not raw:
        return ""
    return "".join(raw.strip().upper().split())


def extract_osm_refs(raw_ref: str | None) -> tuple[str, ...]:
    """Extract one or more normalized route short names from an OSM `ref` tag."""
    if not raw_ref:
        return ()
    seen: list[str] = []
    for token in raw_ref.replace(",", ";").split(";"):
        norm = normalize_route_ref(token)
        if norm and norm not in seen:
            seen.append(norm)
    return tuple(seen)


def is_compatible_route_type(osm_mode: str, gtfs_route_type: int) -> bool:
    """Check whether an OSM `route` tag matches a standard or extended GTFS `route_type`."""
    mode = osm_mode.strip().lower()
    if mode in ("tram", "light_rail"):
        return gtfs_route_type == 0 or (900 <= gtfs_route_type <= 906)
    if mode == "train":
        return gtfs_route_type == 2 or (100 <= gtfs_route_type <= 117)
    if mode == "trolleybus":
        # KORDIS JMK uses extended GTFS 800 for trolleybuses; other feeds use 11 or 3
        return gtfs_route_type in (11, 800, 3) or (700 <= gtfs_route_type <= 716)
    if mode == "bus":
        return gtfs_route_type == 3 or (700 <= gtfs_route_type <= 716)
    return False


def build_overpass_query(bbox: dict[str, float], timeout_sec: float = DEFAULT_OVERPASS_TIMEOUT_SEC) -> str:
    """Build Overpass QL query for transit route relations inside `bbox`."""
    min_lat = float(bbox["min_lat"])
    min_lon = float(bbox["min_lon"])
    max_lat = float(bbox["max_lat"])
    max_lon = float(bbox["max_lon"])
    if min_lat >= max_lat or min_lon >= max_lon:
        raise ValueError(f"Invalid region bbox: {bbox!r}")
    timeout_int = max(5, int(round(timeout_sec)))
    return (
        f"[out:json][timeout:{timeout_int}];"
        f'relation["type"="route"]["route"~"^(tram|trolleybus|bus|train|light_rail)$"]'
        f"({min_lat},{min_lon},{max_lat},{max_lon});"
        f"out geom;"
    )


def fetch_overpass_relations(
    bbox: dict[str, float],
    *,
    overpass_urls: Sequence[str] | None = None,
    session: requests.Session | None = None,
    timeout_sec: float = DEFAULT_OVERPASS_TIMEOUT_SEC,
    max_rounds: int = 2,
    backoff_sec: float = 1.5,
) -> list[dict[str, Any]]:
    """Query Overpass API with fallback mirrors, polite User-Agent, and retry/backoff."""
    mirrors = tuple(overpass_urls) if overpass_urls else DEFAULT_OVERPASS_URLS
    if not mirrors:
        raise ValueError("At least one Overpass API URL must be configured")

    query = build_overpass_query(bbox, timeout_sec=timeout_sec)
    own_session = session is None
    http = session or requests.Session()
    headers = {
        "User-Agent": OVERPASS_USER_AGENT,
        "Accept": "application/json",
    }

    errors: list[str] = []
    attempts = 0
    try:
        for round_idx in range(max(1, max_rounds)):
            for mirror_idx, url in enumerate(mirrors):
                if attempts > 0 and backoff_sec > 0:
                    delay = backoff_sec * (1.5 ** round_idx)
                    time.sleep(delay)
                attempts += 1
                try:
                    resp = http.post(
                        url,
                        data={"data": query},
                        headers=headers,
                        timeout=timeout_sec,
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
                        raise ValueError("Overpass response missing 'elements' list")
                    elements: list[dict[str, Any]] = payload["elements"]
                    remark = str(payload.get("remark") or "").strip()
                    if not elements and remark and ("error" in remark.lower() or "timed out" in remark.lower()):
                        raise RuntimeError(f"Overpass runtime error remark: {remark}")
                    logger.info(
                        "Fetched %d OSM route relations from %s (attempt %d)",
                        len(elements),
                        url,
                        attempts,
                    )
                    return elements
                except Exception as exc:
                    msg = f"{url} (round {round_idx + 1}, mirror {mirror_idx + 1}): {exc}"
                    logger.warning("Overpass request failed on %s", msg)
                    errors.append(msg)
    finally:
        if own_session:
            http.close()

    raise RuntimeError(f"All Overpass API mirrors failed ({len(errors)} attempts): {'; '.join(errors)}")


def _extract_member_ways(
    members: Sequence[dict[str, Any]],
    *,
    exclude_role: str | None = None,
) -> list[list[tuple[float, float]]]:
    """Extract ordered non-platform/non-stop way coordinate lists from relation members."""
    ways: list[list[tuple[float, float]]] = []
    for member in members:
        if member.get("type") != "way":
            continue
        role = str(member.get("role") or "").strip().lower()
        if role.startswith("platform") or role.startswith("stop"):
            continue
        if exclude_role and role == exclude_role:
            continue
        raw_geom = member.get("geometry")
        if not isinstance(raw_geom, list) or len(raw_geom) < 2:
            continue
        coords: list[tuple[float, float]] = []
        prev_lat = 999.0
        prev_lon = 999.0
        for pt in raw_geom:
            if not isinstance(pt, dict) or "lat" not in pt or "lon" not in pt:
                continue
            lat = float(pt["lat"])
            lon = float(pt["lon"])
            if abs(lat - prev_lat) > 5e-7 or abs(lon - prev_lon) > 5e-7:
                coords.append((lat, lon))
                prev_lat = lat
                prev_lon = lon
        if len(coords) >= 2:
            ways.append(coords)
    return ways


def _append_segment_to_chain(
    chain: list[tuple[float, float]],
    segment: Sequence[tuple[float, float]],
) -> None:
    if not chain:
        chain.extend(segment)
        return
    if haversine_m(chain[-1], segment[0]) <= JUNCTION_DEDUP_TOLERANCE_M:
        chain.extend(segment[1:])
    else:
        chain.extend(segment)


def _stitch_ways_into_chains(
    ways: Sequence[list[tuple[float, float]]],
    max_gap_m: float = MAX_CONTINUOUS_WAY_GAP_M,
) -> list[list[tuple[float, float]]]:
    """Stitch ordered member ways into 1+ smooth continuous polylines.

    Handles reversed adjacent ways by endpoint proximity (including flipping the
    first way in a chain when its start node connects to the second way) and
    splits across discontinuities larger than `max_gap_m` so broken or branched
    OSM relations never emit multi-kilometer straight jump lines. Also heals
    out-of-order split ways whose endpoints touch within 50 m.
    """
    if not ways:
        return []
    if len(ways) == 1:
        return [list(ways[0])]

    raw_chains: list[tuple[list[tuple[float, float]], int]] = []  # (coords, way_count)
    idx = 0
    n_ways = len(ways)

    while idx < n_ways:
        if idx + 1 < n_ways:
            w0 = ways[idx]
            w1 = ways[idx + 1]
            combos = [
                (haversine_m(w0[-1], w1[0]), False, False),
                (haversine_m(w0[-1], w1[-1]), False, True),
                (haversine_m(w0[0], w1[0]), True, False),
                (haversine_m(w0[0], w1[-1]), True, True),
            ]
            # Round to centimeter precision for deterministic tie-breaking on closed 2-way loops
            combos.sort(key=lambda item: (round(item[0], 2), item[1], item[2]))
            best_gap, flip0, flip1 = combos[0]
            if best_gap <= max_gap_m:
                chain = list(reversed(w0)) if flip0 else list(w0)
                seg1 = list(reversed(w1)) if flip1 else w1
                _append_segment_to_chain(chain, seg1)
                way_count = 2
                idx += 2
            else:
                chain = list(w0)
                way_count = 1
                idx += 1
        else:
            chain = list(ways[idx])
            way_count = 1
            idx += 1

        while idx < n_ways:
            w = ways[idx]
            d_fwd = haversine_m(chain[-1], w[0])
            d_rev = haversine_m(chain[-1], w[-1])
            if d_rev < d_fwd:
                seg: Sequence[tuple[float, float]] = list(reversed(w))
                gap = d_rev
            else:
                seg = w
                gap = d_fwd

            if gap <= max_gap_m:
                _append_segment_to_chain(chain, seg)
                way_count += 1
                idx += 1
            else:
                break

        raw_chains.append((chain, way_count))

    if len(raw_chains) <= 1:
        return [c for c, _ in raw_chains]

    # Heal out-of-order split ways when chain endpoints touch within 50 m
    healed: list[tuple[list[tuple[float, float]], int]] = []
    used = [False] * len(raw_chains)
    for start_i in range(len(raw_chains)):
        if used[start_i]:
            continue
        used[start_i] = True
        cur_pts, cur_cnt = list(raw_chains[start_i][0]), raw_chains[start_i][1]

        progressed = True
        while progressed:
            progressed = False
            best_j = -1
            best_dist = HEAL_SPLIT_WAY_TOLERANCE_M + 1.0
            best_flip = False
            for j in range(len(raw_chains)):
                if used[j]:
                    continue
                cand_pts, cand_cnt = raw_chains[j]
                d_fwd = haversine_m(cur_pts[-1], cand_pts[0])
                if d_fwd <= HEAL_SPLIT_WAY_TOLERANCE_M and d_fwd < best_dist:
                    best_dist = d_fwd
                    best_j = j
                    best_flip = False
                d_rev = haversine_m(cur_pts[-1], cand_pts[-1])
                if d_rev <= HEAL_SPLIT_WAY_TOLERANCE_M and d_rev < best_dist:
                    best_dist = d_rev
                    best_j = j
                    best_flip = True
            if best_j >= 0:
                used[best_j] = True
                cand_pts, cand_cnt = raw_chains[best_j]
                seg = list(reversed(cand_pts)) if best_flip else cand_pts
                _append_segment_to_chain(cur_pts, seg)
                cur_cnt += cand_cnt
                progressed = True

        healed.append((cur_pts, cur_cnt))

    return [pts for pts, _ in healed if len(pts) >= 2]


def _polyline_length_m(coords: Sequence[tuple[float, float]]) -> float:
    return sum(haversine_m(coords[i - 1], coords[i]) for i in range(1, len(coords)))


def stitch_relation_ways(
    members: Sequence[dict[str, Any]],
    max_gap_m: float = MAX_CONTINUOUS_WAY_GAP_M,
) -> list[tuple[float, float]]:
    """Stitch an OSM relation's member ways into its primary continuous (lat, lon) polyline."""
    ways = _extract_member_ways(members)
    chains = _stitch_ways_into_chains(ways, max_gap_m=max_gap_m)
    if not chains:
        return []
    return max(chains, key=_polyline_length_m)


def extract_candidates_from_elements(
    elements: Sequence[dict[str, Any]],
    max_gap_m: float = MAX_CONTINUOUS_WAY_GAP_M,
) -> list[OsmRelationCandidate]:
    """Convert raw Overpass relation elements into stitched candidate polylines."""
    candidates: list[OsmRelationCandidate] = []
    for elem in elements:
        if elem.get("type") != "relation":
            continue
        tags = elem.get("tags") or {}
        if not isinstance(tags, dict):
            continue
        osm_mode = str(tags.get("route") or "").strip().lower()
        if osm_mode not in ("tram", "light_rail", "trolleybus", "bus", "train"):
            continue
        refs = extract_osm_refs(tags.get("ref"))
        if not refs:
            continue
        members = elem.get("members") or []
        if not isinstance(members, list) or not members:
            continue

        rel_id = str(elem.get("id", ""))
        pt_version = str(tags.get("public_transport:version") or "").strip()
        oneway_tag = str(tags.get("oneway") or "").strip().lower()
        way_roles = {
            str(m.get("role") or "").strip().lower()
            for m in members
            if m.get("type") == "way"
        }
        is_ptv1_bidirectional = (
            pt_version == "1"
            or oneway_tag == "no"
            or ("forward" in way_roles and "backward" in way_roles)
        )

        if is_ptv1_bidirectional:
            fwd_ways = _extract_member_ways(members, exclude_role="backward")
            for chain in _stitch_ways_into_chains(fwd_ways, max_gap_m=max_gap_m):
                if len(chain) >= 2 and _polyline_length_m(chain) >= 20.0:
                    candidates.append(
                        OsmRelationCandidate(
                            relation_id=rel_id,
                            refs=refs,
                            osm_mode=osm_mode,
                            coords=tuple(chain),
                            is_reversed_ptv1=False,
                        )
                    )
            rev_ways = [
                list(reversed(w))
                for w in reversed(_extract_member_ways(members, exclude_role="forward"))
            ]
            for chain in _stitch_ways_into_chains(rev_ways, max_gap_m=max_gap_m):
                if len(chain) >= 2 and _polyline_length_m(chain) >= 20.0:
                    candidates.append(
                        OsmRelationCandidate(
                            relation_id=rel_id,
                            refs=refs,
                            osm_mode=osm_mode,
                            coords=tuple(chain),
                            is_reversed_ptv1=True,
                        )
                    )
        else:
            ways = _extract_member_ways(members)
            for chain in _stitch_ways_into_chains(ways, max_gap_m=max_gap_m):
                if len(chain) >= 2 and _polyline_length_m(chain) >= 20.0:
                    candidates.append(
                        OsmRelationCandidate(
                            relation_id=rel_id,
                            refs=refs,
                            osm_mode=osm_mode,
                            coords=tuple(chain),
                            is_reversed_ptv1=False,
                        )
                    )

    return candidates


class _PreparedPolyline:
    """Precomputed local-meter geometry and bbox for fast stop projection & slicing."""

    __slots__ = (
        "candidate",
        "coords",
        "lat0",
        "lon0",
        "m_per_deg_lon",
        "xs",
        "ys",
        "seg_dx",
        "seg_dy",
        "seg_len_sq",
        "seg_len",
        "cum_dist",
        "total_length_m",
        "min_lat",
        "max_lat",
        "min_lon",
        "max_lon",
    )

    def __init__(self, candidate: OsmRelationCandidate) -> None:
        self.candidate = candidate
        coords = candidate.coords
        self.coords = coords

        lats = [p[0] for p in coords]
        lons = [p[1] for p in coords]
        self.min_lat = min(lats)
        self.max_lat = max(lats)
        self.min_lon = min(lons)
        self.max_lon = max(lons)

        self.lat0 = (self.min_lat + self.max_lat) * 0.5
        self.lon0 = (self.min_lon + self.max_lon) * 0.5
        self.m_per_deg_lon = METERS_PER_DEG_LAT * math.cos(math.radians(self.lat0))

        xs = [(lon - self.lon0) * self.m_per_deg_lon for lon in lons]
        ys = [(lat - self.lat0) * METERS_PER_DEG_LAT for lat in lats]
        self.xs = xs
        self.ys = ys

        n_seg = len(coords) - 1
        seg_dx: list[float] = [0.0] * n_seg
        seg_dy: list[float] = [0.0] * n_seg
        seg_len_sq: list[float] = [0.0] * n_seg
        seg_len: list[float] = [0.0] * n_seg
        cum_dist: list[float] = [0.0] * len(coords)

        acc = 0.0
        for i in range(n_seg):
            dx = xs[i + 1] - xs[i]
            dy = ys[i + 1] - ys[i]
            lsq = dx * dx + dy * dy
            slen = math.sqrt(lsq)
            seg_dx[i] = dx
            seg_dy[i] = dy
            seg_len_sq[i] = lsq
            seg_len[i] = slen
            acc += slen
            cum_dist[i + 1] = acc

        self.seg_dx = seg_dx
        self.seg_dy = seg_dy
        self.seg_len_sq = seg_len_sq
        self.seg_len = seg_len
        self.cum_dist = cum_dist
        self.total_length_m = acc

    def project_stop_candidates(
        self, lat: float, lon: float
    ) -> list[tuple[float, float, int, float, tuple[float, float]]]:
        """Return local-minimum projections (dist_m, s_along_m, seg_idx, t, (plat, plon)).

        Returning distinct local-minimum windows along the polyline allows loop,
        lollipop, and circular routes (where start and end stops share a terminal)
        to align monotonically from start -> end without snapping the final stop
        back to `s = 0`.
        """
        px = (lon - self.lon0) * self.m_per_deg_lon
        py = (lat - self.lat0) * METERS_PER_DEG_LAT

        xs = self.xs
        ys = self.ys
        seg_dx = self.seg_dx
        seg_dy = self.seg_dy
        seg_len_sq = self.seg_len_sq
        seg_len = self.seg_len
        cum_dist = self.cum_dist
        n_seg = len(seg_dx)

        best_global_d2 = float("inf")
        best_global_idx = 0
        best_global_t = 0.0

        # Track per-segment squared distances to extract local minima within close corridors
        d2_arr: list[float] = [0.0] * n_seg
        t_arr: list[float] = [0.0] * n_seg

        for i in range(n_seg):
            vx = px - xs[i]
            vy = py - ys[i]
            lsq = seg_len_sq[i]
            if lsq > 1e-9:
                t = (vx * seg_dx[i] + vy * seg_dy[i]) / lsq
                if t < 0.0:
                    t = 0.0
                elif t > 1.0:
                    t = 1.0
            else:
                t = 0.0
            dx = vx - t * seg_dx[i]
            dy = vy - t * seg_dy[i]
            d2 = dx * dx + dy * dy
            d2_arr[i] = d2
            t_arr[i] = t
            if d2 < best_global_d2:
                best_global_d2 = d2
                best_global_idx = i
                best_global_t = t

        best_dist = math.sqrt(best_global_d2)
        window_thresh_m = min(320.0, best_dist + 90.0)
        window_thresh_d2 = window_thresh_m * window_thresh_m

        def _make_hit(idx: int, t_val: float, d2_val: float) -> tuple[float, float, int, float, tuple[float, float]]:
            c0 = self.coords[idx]
            c1 = self.coords[idx + 1]
            plat = c0[0] + t_val * (c1[0] - c0[0])
            plon = c0[1] + t_val * (c1[1] - c0[1])
            s_val = cum_dist[idx] + t_val * seg_len[idx]
            return (math.sqrt(d2_val), s_val, idx, t_val, (plat, plon))

        hits: list[tuple[float, float, int, float, tuple[float, float]]] = []
        in_window = False
        win_best_idx = 0
        win_best_d2 = float("inf")
        last_added_s = -1e9

        for i in range(n_seg):
            d2 = d2_arr[i]
            if d2 <= window_thresh_d2:
                s_cur = cum_dist[i] + t_arr[i] * seg_len[i]
                if not in_window:
                    in_window = True
                    win_best_idx = i
                    win_best_d2 = d2
                elif s_cur - (cum_dist[win_best_idx] + t_arr[win_best_idx] * seg_len[win_best_idx]) > 400.0:
                    # Flush previous corridor minimum if window spans a very long continuous stretch
                    hit = _make_hit(win_best_idx, t_arr[win_best_idx], win_best_d2)
                    if hit[1] - last_added_s > 250.0:
                        hits.append(hit)
                        last_added_s = hit[1]
                    win_best_idx = i
                    win_best_d2 = d2
                elif d2 < win_best_d2:
                    win_best_idx = i
                    win_best_d2 = d2
            elif in_window:
                hit = _make_hit(win_best_idx, t_arr[win_best_idx], win_best_d2)
                if hit[1] - last_added_s > 250.0:
                    hits.append(hit)
                    last_added_s = hit[1]
                in_window = False

        if in_window:
            hit = _make_hit(win_best_idx, t_arr[win_best_idx], win_best_d2)
            if hit[1] - last_added_s > 250.0:
                hits.append(hit)

        if not hits:
            hits.append(_make_hit(best_global_idx, best_global_t, best_global_d2))
        elif len(hits) > 6:
            # Keep earliest, latest, and closest projections to bound DP to O(N)
            by_dist = sorted(hits, key=lambda h: h[0])[:4]
            chosen = {h[2]: h for h in (hits[0], hits[-1], *by_dist)}
            hits = sorted(chosen.values(), key=lambda h: h[1])

        return hits


def trim_polyline_between_projections(
    coords: Sequence[tuple[float, float]],
    start_seg_idx: int,
    start_proj: tuple[float, float],
    end_seg_idx: int,
    end_proj: tuple[float, float],
) -> tuple[tuple[float, float], ...]:
    """Slice `coords` from `start_proj` on `start_seg_idx` to `end_proj` on `end_seg_idx`."""
    raw_slice: list[tuple[float, float]] = [start_proj]
    if start_seg_idx < end_seg_idx:
        raw_slice.extend(coords[start_seg_idx + 1 : end_seg_idx + 1])
    raw_slice.append(end_proj)

    rounded: list[tuple[float, float]] = []
    for lat, lon in raw_slice:
        pt = (round(lat, 5), round(lon, 5))
        if not rounded or rounded[-1] != pt:
            rounded.append(pt)

    if len(rounded) == 1:
        # Ensure valid >=2 point polyline even for ultra-short micro-segments
        end_pt = (round(end_proj[0], 5), round(end_proj[1], 5))
        rounded.append(end_pt)
    return tuple(rounded)


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _evaluate_pattern_against_polyline(
    stop_coords: Sequence[tuple[float, float]],
    stop_step_dists: Sequence[float],
    total_stop_chain_m: float,
    poly: _PreparedPolyline,
    max_median_dist_m: float = MAX_MEDIAN_STOP_DIST_M,
) -> PatternMatchResult | None:
    """Evaluate alignment of ordered GTFS stops against a prepared OSM polyline."""
    if len(stop_coords) < 2 or total_stop_chain_m < 20.0:
        return None

    # Fast bbox pre-filter around first and last stops (~400 m margin)
    lat_margin = (MAX_ENDPOINT_STOP_DIST_M + 100.0) / METERS_PER_DEG_LAT
    lon_margin = (MAX_ENDPOINT_STOP_DIST_M + 100.0) / max(20_000.0, poly.m_per_deg_lon)
    for ep_lat, ep_lon in (stop_coords[0], stop_coords[-1]):
        if (
            ep_lat < poly.min_lat - lat_margin
            or ep_lat > poly.max_lat + lat_margin
            or ep_lon < poly.min_lon - lon_margin
            or ep_lon > poly.max_lon + lon_margin
        ):
            return None

    n_stops = len(stop_coords)
    per_stop_hits = [poly.project_stop_candidates(lat, lon) for lat, lon in stop_coords]

    # Quick endpoint distance gate
    if min(h[0] for h in per_stop_hits[0]) > MAX_ENDPOINT_STOP_DIST_M:
        return None
    if min(h[0] for h in per_stop_hits[-1]) > MAX_ENDPOINT_STOP_DIST_M:
        return None

    # Dynamic programming across stop projection candidates to pick monotonic forward path
    dp_costs: list[list[float]] = []
    dp_prev: list[list[int]] = []

    first_hits = per_stop_hits[0]
    # Slight preference (+0.001 * s) for starting earlier along circular/loop routes
    dp_costs.append([h[0] + 0.0005 * h[1] for h in first_hits])
    dp_prev.append([-1] * len(first_hits))

    for i in range(1, n_stops):
        cur_hits = per_stop_hits[i]
        prev_hits = per_stop_hits[i - 1]
        prev_costs = dp_costs[i - 1]
        expected_step = stop_step_dists[i - 1]

        cur_costs: list[float] = []
        cur_back: list[int] = []
        for c_hit in cur_hits:
            best_c = float("inf")
            best_p = 0
            for p_idx, p_hit in enumerate(prev_hits):
                ds = c_hit[1] - p_hit[1]
                back_pen = 0.0
                if ds < -BACKWARD_JITTER_TOLERANCE_M:
                    back_pen = abs(ds) * 6.0 + 400.0
                elif ds < 0.0:
                    back_pen = abs(ds) * 0.5
                # Mild penalty when arc-length jump wildly exceeds stop-to-stop distance (prevents skipping whole loop)
                detour_pen = 0.0
                if ds > max(1500.0, expected_step * 4.0):
                    detour_pen = (ds - max(1500.0, expected_step * 4.0)) * 0.08
                cost = prev_costs[p_idx] + c_hit[0] + back_pen + detour_pen
                if cost < best_c:
                    best_c = cost
                    best_p = p_idx
            cur_costs.append(best_c)
            cur_back.append(best_p)
        dp_costs.append(cur_costs)
        dp_prev.append(cur_back)

    # Backtrack optimal projection sequence
    last_idx = min(range(len(dp_costs[-1])), key=lambda k: dp_costs[-1][k])
    chosen_hits: list[tuple[float, float, int, float, tuple[float, float]]] = [
        (0.0, 0.0, 0, 0.0, (0.0, 0.0))
    ] * n_stops
    cur_k = last_idx
    for i in range(n_stops - 1, -1, -1):
        chosen_hits[i] = per_stop_hits[i][cur_k]
        cur_k = dp_prev[i][cur_k]

    dists = [h[0] for h in chosen_hits]
    s_vals = [h[1] for h in chosen_hits]

    first_dist = dists[0]
    last_dist = dists[-1]
    if first_dist > MAX_ENDPOINT_STOP_DIST_M or last_dist > MAX_ENDPOINT_STOP_DIST_M:
        return None

    sorted_dists = sorted(dists)
    median_dist = statistics.median(sorted_dists)
    if median_dist > max_median_dist_m:
        return None

    p80_dist = _percentile(sorted_dists, 0.80)
    if p80_dist > MAX_P80_STOP_DIST_M:
        return None

    # Monotonic forward progression checks
    net_progression_m = s_vals[-1] - s_vals[0]
    if net_progression_m < max(60.0, 0.40 * total_stop_chain_m):
        return None

    # Prevent oversized wrap-around detours (e.g. matching 30 km around a loop for a 2 km trip)
    if net_progression_m > max(2500.0, 3.2 * total_stop_chain_m):
        return None

    significant_steps = 0
    forward_steps = 0
    backward_penalty = 0.0
    for i in range(1, n_stops):
        ds = s_vals[i] - s_vals[i - 1]
        if ds < -MAX_SINGLE_BACKWARD_STEP_M:
            return None
        if ds < -BACKWARD_JITTER_TOLERANCE_M:
            backward_penalty += abs(ds)
        if stop_step_dists[i - 1] >= 60.0:
            significant_steps += 1
            if ds >= -BACKWARD_JITTER_TOLERANCE_M:
                forward_steps += 1

    if significant_steps > 0 and (forward_steps / significant_steps) < MIN_FORWARD_STEP_RATIO:
        return None

    start_hit = chosen_hits[0]
    end_hit = chosen_hits[-1]
    if end_hit[2] < start_hit[2] or (end_hit[2] == start_hit[2] and end_hit[3] <= start_hit[3]):
        return None

    trimmed = trim_polyline_between_projections(
        poly.coords,
        start_seg_idx=start_hit[2],
        start_proj=start_hit[4],
        end_seg_idx=end_hit[2],
        end_proj=end_hit[4],
    )
    if len(trimmed) < 2:
        return None

    mean_dist = sum(dists) / len(dists)
    ptv1_bias = 5.0 if poly.candidate.is_reversed_ptv1 else 0.0
    score = (
        median_dist
        + 0.5 * mean_dist
        + 0.25 * (first_dist + last_dist)
        + 0.5 * backward_penalty
        + ptv1_bias
    )
    return PatternMatchResult(
        relation_id=poly.candidate.relation_id,
        score=score,
        median_dist_m=median_dist,
        mean_dist_m=mean_dist,
        first_stop_dist_m=first_dist,
        last_stop_dist_m=last_dist,
        trimmed_coords=trimmed,
    )


def match_pattern_to_candidates(
    stop_coords: Sequence[tuple[float, float]],
    gtfs_route_type: int,
    candidates: Sequence[OsmRelationCandidate],
    *,
    max_median_dist_m: float = MAX_MEDIAN_STOP_DIST_M,
) -> PatternMatchResult | None:
    """Match an ordered GTFS stop sequence against candidate OSM polylines."""
    if len(stop_coords) < 2 or not candidates:
        return None
    compatible = [
        _PreparedPolyline(c)
        for c in candidates
        if is_compatible_route_type(c.osm_mode, gtfs_route_type)
    ]
    if not compatible:
        return None

    step_dists = [haversine_m(stop_coords[i - 1], stop_coords[i]) for i in range(1, len(stop_coords))]
    total_chain = sum(step_dists)

    best: PatternMatchResult | None = None
    for poly in compatible:
        res = _evaluate_pattern_against_polyline(
            stop_coords=stop_coords,
            stop_step_dists=step_dists,
            total_stop_chain_m=total_chain,
            poly=poly,
            max_median_dist_m=max_median_dist_m,
        )
        if res is not None and (best is None or res.score < best.score):
            best = res
    return best


def _extract_gtfs_trip_patterns(conn: sqlite3.Connection) -> list[GtfsTripPattern]:
    """Group distinct GTFS stop-sequence patterns per (route_id, route_short_name, route_type, direction_id)."""
    cur = conn.cursor()
    stops_by_id: dict[str, tuple[float, float]] = {
        str(stop_id): (float(lat), float(lon))
        for stop_id, lat, lon in cur.execute("SELECT stop_id, stop_lat, stop_lon FROM stops;")
    }

    trips_meta: dict[str, tuple[str, str, int, int]] = {}
    for trip_id, route_id, short_name, route_type, direction_id in cur.execute(
        """
        SELECT t.trip_id, t.route_id, r.route_short_name, r.route_type, t.direction_id
        FROM trips t
        JOIN routes r ON r.route_id = t.route_id
        WHERE t.shape_id IS NULL OR t.shape_id = '';
        """
    ):
        trips_meta[str(trip_id)] = (
            str(route_id),
            str(short_name or ""),
            int(route_type),
            int(direction_id or 0),
        )

    if not trips_meta:
        return []

    grouped_trips: dict[tuple[str, str, int, int, tuple[str, ...]], list[str]] = {}
    # Stream stop_times in primary-key order (trip_id, stop_sequence)
    st_cursor = cur.execute(
        "SELECT trip_id, stop_id FROM stop_times ORDER BY trip_id, stop_sequence;"
    )
    for trip_id_raw, group_iter in itertools.groupby(st_cursor, key=lambda row: row[0]):
        trip_id = str(trip_id_raw)
        meta = trips_meta.get(trip_id)
        if meta is None:
            continue
        stop_ids = tuple(str(row[1]) for row in group_iter if row[1] in stops_by_id)
        if len(stop_ids) < 2:
            continue
        route_id, short_name, route_type, direction_id = meta
        key = (route_id, short_name, route_type, direction_id, stop_ids)
        grouped_trips.setdefault(key, []).append(trip_id)

    patterns: list[GtfsTripPattern] = []
    for (route_id, short_name, route_type, direction_id, stop_ids), trip_ids in grouped_trips.items():
        norm_ref = normalize_route_ref(short_name)
        if not norm_ref:
            continue
        stop_coords = [stops_by_id[sid] for sid in stop_ids]
        patterns.append(
            GtfsTripPattern(
                route_id=route_id,
                route_short_name=short_name,
                norm_ref=norm_ref,
                route_type=route_type,
                direction_id=direction_id,
                stop_ids=stop_ids,
                stop_coords=stop_coords,
                trip_ids=trip_ids,
            )
        )
    return patterns


def _make_shape_id(relation_id: str, coords: tuple[tuple[float, float], ...]) -> str:
    hasher = hashlib.sha1()
    for lat, lon in coords:
        hasher.update(f"{lat:.5f},{lon:.5f};".encode("ascii"))
    return f"osm_{relation_id}_{hasher.hexdigest()[:10]}"


def enrich_sqlite_with_osm_elements(
    conn: sqlite3.Connection,
    elements: Sequence[dict[str, Any]],
) -> EnrichmentSummary:
    """Populate `shapes` and `trips.shape_id` in `conn` from Overpass `elements`."""
    candidates = extract_candidates_from_elements(elements)
    if not candidates:
        return EnrichmentSummary(
            relations_fetched=len(elements),
            candidate_polylines=0,
            patterns_total=0,
            patterns_matched=0,
            routes_matched=0,
            trips_matched=0,
            shapes_inserted=0,
            shape_points_inserted=0,
        )

    prepared_by_ref: dict[str, list[_PreparedPolyline]] = {}
    for cand in candidates:
        prep = _PreparedPolyline(cand)
        for ref in cand.refs:
            prepared_by_ref.setdefault(ref, []).append(prep)

    patterns = _extract_gtfs_trip_patterns(conn)
    if not patterns:
        return EnrichmentSummary(
            relations_fetched=len(elements),
            candidate_polylines=len(candidates),
            patterns_total=0,
            patterns_matched=0,
            routes_matched=0,
            trips_matched=0,
            shapes_inserted=0,
            shape_points_inserted=0,
        )

    # Deduplicate alignment evaluation when multiple routes/directions share identical (norm_ref, route_type, stop_coords)
    eval_cache: dict[tuple[str, int, tuple[tuple[float, float], ...]], PatternMatchResult | None] = {}

    shapes_to_insert: dict[str, tuple[tuple[float, float], ...]] = {}
    trips_by_shape_id: dict[str, list[str]] = {}
    matched_routes: set[str] = set()
    patterns_matched = 0
    trips_matched = 0

    for pat in patterns:
        ref_polylines = prepared_by_ref.get(pat.norm_ref)
        if not ref_polylines:
            continue

        coords_key = tuple(pat.stop_coords)
        cache_key = (pat.norm_ref, pat.route_type, coords_key)
        if cache_key in eval_cache:
            match = eval_cache[cache_key]
        else:
            compatible_polys = [
                p
                for p in ref_polylines
                if is_compatible_route_type(p.candidate.osm_mode, pat.route_type)
            ]
            if not compatible_polys:
                match = None
            else:
                step_dists = [
                    haversine_m(pat.stop_coords[i - 1], pat.stop_coords[i])
                    for i in range(1, len(pat.stop_coords))
                ]
                total_chain = sum(step_dists)
                best: PatternMatchResult | None = None
                for poly in compatible_polys:
                    res = _evaluate_pattern_against_polyline(
                        stop_coords=pat.stop_coords,
                        stop_step_dists=step_dists,
                        total_stop_chain_m=total_chain,
                        poly=poly,
                    )
                    if res is not None and (best is None or res.score < best.score):
                        best = res
                match = best
            eval_cache[cache_key] = match

        if match is None:
            continue

        patterns_matched += 1
        matched_routes.add(pat.route_id)
        trips_matched += len(pat.trip_ids)

        shape_id = _make_shape_id(match.relation_id, match.trimmed_coords)
        if shape_id not in shapes_to_insert:
            shapes_to_insert[shape_id] = match.trimmed_coords
        trips_by_shape_id.setdefault(shape_id, []).extend(pat.trip_ids)

    if not shapes_to_insert:
        return EnrichmentSummary(
            relations_fetched=len(elements),
            candidate_polylines=len(candidates),
            patterns_total=len(patterns),
            patterns_matched=0,
            routes_matched=0,
            trips_matched=0,
            shapes_inserted=0,
            shape_points_inserted=0,
        )

    cur = conn.cursor()
    insert_sql = """
        INSERT OR REPLACE INTO shapes (
            shape_id, shape_pt_sequence, shape_pt_lat, shape_pt_lon, shape_dist_traveled
        ) VALUES (?, ?, ?, ?, ?)
    """
    batch: list[tuple[str, int, float, float, float]] = []
    total_shape_pts = 0

    for shape_id, coords in shapes_to_insert.items():
        cum_m = 0.0
        for seq_idx, (lat, lon) in enumerate(coords, start=1):
            if seq_idx > 1:
                cum_m += haversine_m(coords[seq_idx - 2], (lat, lon))
            batch.append((shape_id, seq_idx, round(lat, 5), round(lon, 5), round(cum_m, 1)))
            if len(batch) >= SHAPE_INSERT_BATCH_SIZE:
                cur.executemany(insert_sql, batch)
                total_shape_pts += len(batch)
                batch.clear()

    if batch:
        cur.executemany(insert_sql, batch)
        total_shape_pts += len(batch)
        batch.clear()

    for shape_id, trip_ids in trips_by_shape_id.items():
        for offset in range(0, len(trip_ids), SQLITE_IN_CHUNK_SIZE):
            chunk = trip_ids[offset : offset + SQLITE_IN_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            cur.execute(
                f"UPDATE trips SET shape_id = ? WHERE trip_id IN ({placeholders});",
                (shape_id, *chunk),
            )

    return EnrichmentSummary(
        relations_fetched=len(elements),
        candidate_polylines=len(candidates),
        patterns_total=len(patterns),
        patterns_matched=patterns_matched,
        routes_matched=len(matched_routes),
        trips_matched=trips_matched,
        shapes_inserted=len(shapes_to_insert),
        shape_points_inserted=total_shape_pts,
    )


def enrich_sqlite_shapes_from_osm(
    conn: sqlite3.Connection,
    bbox: dict[str, float],
    *,
    region_id: str = "",
    overpass_urls: Sequence[str] | None = None,
    session: requests.Session | None = None,
    timeout_sec: float = DEFAULT_OVERPASS_TIMEOUT_SEC,
    max_rounds: int = 2,
    backoff_sec: float = 1.5,
) -> EnrichmentSummary:
    """Fetch OSM transit relations via Overpass and enrich a GTFS SQLite DB if `shapes` is empty.

    Non-fatal resilience: if all Overpass mirrors fail or any unexpected error
    occurs, rolls back any partial shape writes, logs a clear warning, and
    returns an empty `EnrichmentSummary` so the GTFS build succeeds with 0 shapes.
    """
    existing_shapes = int(conn.execute("SELECT COUNT(*) FROM shapes;").fetchone()[0])
    if existing_shapes > 0:
        logger.info(
            "[%s] Skipping OSM shapes enrichment because feed already provides %d shape points.",
            region_id or "gtfs",
            existing_shapes,
        )
        return EnrichmentSummary(0, 0, 0, 0, 0, 0, 0, 0)

    t0 = time.monotonic()
    try:
        elements = fetch_overpass_relations(
            bbox=bbox,
            overpass_urls=overpass_urls,
            session=session,
            timeout_sec=timeout_sec,
            max_rounds=max_rounds,
            backoff_sec=backoff_sec,
        )
    except Exception as exc:
        logger.warning(
            "[%s] Overpass OSM shapes fetch failed (continuing cleanly with 0 shapes): %s",
            region_id or "gtfs",
            exc,
        )
        return EnrichmentSummary(0, 0, 0, 0, 0, 0, 0, 0)

    conn.execute("SAVEPOINT osm_shapes_enrich;")
    try:
        summary = enrich_sqlite_with_osm_elements(conn, elements)
        conn.execute("RELEASE SAVEPOINT osm_shapes_enrich;")
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT osm_shapes_enrich;")
        conn.execute("RELEASE SAVEPOINT osm_shapes_enrich;")
        logger.warning(
            "[%s] OSM shapes SQLite enrichment failed (rolled back cleanly to 0 shapes): %s",
            region_id or "gtfs",
            exc,
        )
        return EnrichmentSummary(0, 0, 0, 0, 0, 0, 0, 0)

    elapsed = time.monotonic() - t0
    logger.info(
        "[%s] OSM shapes enriched in %.2fs: relations=%d candidates=%d patterns=%d/%d "
        "routes=%d trips=%d shapes=%d points=%d",
        region_id or "gtfs",
        elapsed,
        summary.relations_fetched,
        summary.candidate_polylines,
        summary.patterns_matched,
        summary.patterns_total,
        summary.routes_matched,
        summary.trips_matched,
        summary.shapes_inserted,
        summary.shape_points_inserted,
    )
    return summary
