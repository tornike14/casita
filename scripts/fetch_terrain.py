"""One-time terrain fetch for the training feature.

Pulls parks, nature reserves and gyms from OpenStreetMap (Overpass API)
and elevation samples from Open-Meteo, then writes listing_terrain and
training_gyms rows into the target DB. Results are committed with the
fixture so the demo never needs network or keys.

Run: uv run python scripts/fetch_terrain.py --db fixtures/demo.sqlite

Both APIs are keyless. The whole fetch is a handful of requests: one
Overpass query per area box (SF, Marin) and batched elevation lookups of
100 points each. Raw responses are cached under ~/.casita/terrain_cache
so re-runs never refetch.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from casita import storage, terrain  # noqa: E402
from casita.walk import _haversine_km, walk_minutes  # noqa: E402
from validate_public import PRIVATE_PATTERNS  # noqa: E402


def is_private(name: str) -> bool:
    # OSM names go into the committed fixture, so anything the public
    # validator would flag (streets near the chosen home, etc.) is skipped.
    return any(p.search(name) for p in PRIVATE_PATTERNS.values())

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
USER_AGENT = "casita-terrain-fetch/0.1 (github.com/tornike14/casita)"

BOX_MARGIN_DEG = 0.02
RING_RADIUS_M = 200
RING_POINTS = 8
PROFILE_SAMPLES = 12
PROFILE_MAX_M = 2000
PARK_PREFILTER_KM = 3.0

MARIN_LAT = 37.84  # same split walk.is_marin uses


def overpass_query(bbox: tuple[float, float, float, float]) -> str:
    b = ",".join(f"{v:.4f}" for v in bbox)
    return f"""[out:json][timeout:120];
(
  node["leisure"="fitness_centre"]({b});
  way["leisure"="fitness_centre"]({b});
);
out center;
(
  way["leisure"="park"]({b});
  relation["leisure"="park"]({b});
  way["leisure"="nature_reserve"]({b});
);
out geom;
"""


def fetch_overpass(query: str, cache_dir: Path) -> dict:
    key = hashlib.sha256(query.encode()).hexdigest()[:16]
    cache_file = cache_dir / f"overpass_{key}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text())
    last_error: Exception | None = None
    for attempt in range(4):
        url = OVERPASS_URLS[min(attempt, 1)]
        try:
            r = httpx.post(
                url,
                data={"data": query},
                headers={"User-Agent": USER_AGENT},
                timeout=180,
            )
            r.raise_for_status()
            data = r.json()
            cache_file.write_text(json.dumps(data))
            return data
        except Exception as e:
            last_error = e
            wait = 2 ** (attempt + 1)
            print(f"  overpass attempt {attempt + 1} failed ({e}), retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"overpass fetch failed: {last_error}")


STUDIO_WORDS = ("yoga", "pilates", "barre", "dance", "wellness", "studio",
                "stretch", "core40", "orangetheory", "orange theory")
MARTIAL_WORDS = ("jiu-jitsu", "jiu jitsu", "jujitsu", "karate", "judo",
                 "taekwondo", "wushu", "kung fu", "krav maga", "aikido",
                 "muay thai", "martial arts")


def is_martial_arts(name: str, tags: dict) -> bool:
    """Martial arts academies are tagged fitness_centre too, but they
    are not where a runner goes for a strength day. Boxing gyms stay:
    bags, conditioning and weights."""
    haystack = (tags.get("sport", "") + " " + name).lower()
    return any(w in haystack for w in MARTIAL_WORDS)


def gym_kind(name: str, tags: dict) -> str:
    """OSM tags yoga studios and boutique training spaces as
    fitness_centre too. The sport tag or the name tells them apart from
    real gyms; wellness or studio in a name means class-based boutique,
    not racks and machines. A name that says gym outranks the studio
    words (LiveFitGym Wellness Club is a gym)."""
    if "gym" in name.lower():
        return "gym"
    haystack = (tags.get("sport", "") + " " + name).lower()
    return "studio" if any(w in haystack for w in STUDIO_WORDS) else "gym"


def parse_overpass(data: dict) -> tuple[list[dict], list[dict]]:
    """Returns (gyms, parks). Unnamed elements are skipped: a gym or park
    with no name is useless in prose."""
    gyms = []
    parks = []
    for el in data.get("elements", []):
        tags = el.get("tags", {})
        name = tags.get("name")
        if not name or is_private(name):
            continue
        osm_id = f"{el['type']}/{el['id']}"
        if tags.get("leisure") == "fitness_centre":
            if is_martial_arts(name, tags):
                continue
            if el["type"] == "node":
                lat, lng = el.get("lat"), el.get("lon")
            else:
                center = el.get("center", {})
                lat, lng = center.get("lat"), center.get("lon")
            if lat is not None:
                gyms.append({
                    "osm_id": osm_id, "name": name, "lat": lat, "lng": lng,
                    "kind": gym_kind(name, tags),
                })
        elif tags.get("leisure") in ("park", "nature_reserve"):
            vertices = []
            if el["type"] == "way":
                vertices = [(g["lat"], g["lon"]) for g in el.get("geometry") or []]
            elif el["type"] == "relation":
                for member in el.get("members", []):
                    if member.get("role") in ("outer", ""):
                        vertices.extend(
                            (g["lat"], g["lon"]) for g in member.get("geometry") or []
                        )
            if vertices:
                lats = [v[0] for v in vertices]
                lngs = [v[1] for v in vertices]
                parks.append({
                    "name": name,
                    "vertices": vertices,
                    "bbox": (min(lats), min(lngs), max(lats), max(lngs)),
                })
    return gyms, parks


def nearest_park_point(lat: float, lng: float, parks: list[dict]) -> tuple[str, float, float] | None:
    # Rough degree margin for the prefilter; 1 deg lat is ~111 km.
    margin = PARK_PREFILTER_KM / 111.0
    best = None
    best_km = None
    for park in parks:
        south, west, north, east = park["bbox"]
        if not (south - margin <= lat <= north + margin and west - margin <= lng <= east + margin):
            continue
        for v_lat, v_lng in park["vertices"]:
            km = _haversine_km(lat, lng, v_lat, v_lng)
            if best_km is None or km < best_km:
                best_km = km
                best = (park["name"], v_lat, v_lng)
    return best


def offset_point(lat: float, lng: float, bearing_deg: float, meters: float) -> tuple[float, float]:
    d_lat = meters * math.cos(math.radians(bearing_deg)) / 111_320
    d_lng = meters * math.sin(math.radians(bearing_deg)) / (111_320 * math.cos(math.radians(lat)))
    return lat + d_lat, lng + d_lng


def bearing_to(lat: float, lng: float, to_lat: float, to_lng: float) -> float:
    return math.degrees(math.atan2((to_lng - lng) * math.cos(math.radians(lat)), to_lat - lat))


def point_key(lat: float, lng: float) -> str:
    return f"{lat:.5f},{lng:.5f}"


def fetch_elevations(points: list[tuple[float, float]], cache_dir: Path) -> dict[str, float]:
    cache_file = cache_dir / "elevations.json"
    known: dict[str, float] = json.loads(cache_file.read_text()) if cache_file.exists() else {}
    missing = [p for p in points if point_key(*p) not in known]
    for start in range(0, len(missing), 100):
        batch = missing[start:start + 100]
        lats = ",".join(f"{p[0]:.5f}" for p in batch)
        lngs = ",".join(f"{p[1]:.5f}" for p in batch)
        for attempt in range(5):
            try:
                r = httpx.get(
                    ELEVATION_URL,
                    params={"latitude": lats, "longitude": lngs},
                    headers={"User-Agent": USER_AGENT},
                    timeout=60,
                )
                r.raise_for_status()
                elevations = r.json()["elevation"]
                break
            except Exception as e:
                if attempt == 4:
                    raise
                # 429s here are minute-window quotas, so short exponential
                # waits never recover. Sit out a full minute instead.
                wait = 60 if "429" in str(e) else 2 ** (attempt + 1)
                print(f"  elevation batch failed ({e.__class__.__name__}), retrying in {wait}s")
                time.sleep(wait)
        time.sleep(2)
        for point, elev in zip(batch, elevations):
            known[point_key(*point)] = elev
        cache_file.write_text(json.dumps(known))
        print(f"  elevation: {min(start + 100, len(missing))}/{len(missing)} new points")
    return known


def listing_boxes(listings: list[sqlite3.Row]) -> list[tuple[float, float, float, float]]:
    boxes = []
    for area_rows in (
        [r for r in listings if r["lat"] <= MARIN_LAT],
        [r for r in listings if r["lat"] > MARIN_LAT],
    ):
        if not area_rows:
            continue
        lats = [r["lat"] for r in area_rows]
        lngs = [r["lng"] for r in area_rows]
        boxes.append((
            min(lats) - BOX_MARGIN_DEG, min(lngs) - BOX_MARGIN_DEG,
            max(lats) + BOX_MARGIN_DEG, max(lngs) + BOX_MARGIN_DEG,
        ))
    return boxes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="fixtures/demo.sqlite")
    parser.add_argument("--cache-dir", default=str(Path.home() / ".casita" / "terrain_cache"))
    args = parser.parse_args()

    cache_dir = Path(args.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    conn.executescript(storage.SCHEMA)
    storage._migrate(conn)
    listings = conn.execute(
        "SELECT key, lat, lng FROM listings WHERE active = 1 "
        "AND lat IS NOT NULL AND lng IS NOT NULL"
    ).fetchall()
    print(f"{len(listings)} listings with coordinates")

    gyms: list[dict] = []
    parks: list[dict] = []
    for box in listing_boxes(listings):
        data = fetch_overpass(overpass_query(box), cache_dir)
        box_gyms, box_parks = parse_overpass(data)
        gyms.extend(box_gyms)
        parks.extend(box_parks)
    print(f"osm: {len(gyms)} gyms, {len(parks)} named parks")

    park_access = {}
    for L in listings:
        found = nearest_park_point(L["lat"], L["lng"], parks)
        if found:
            park_access[L["key"]] = found

    points: list[tuple[float, float]] = []
    for L in listings:
        points.append((L["lat"], L["lng"]))
        for i in range(RING_POINTS):
            points.append(offset_point(L["lat"], L["lng"], i * 360 / RING_POINTS, RING_RADIUS_M))
        access = park_access.get(L["key"])
        if access:
            _, p_lat, p_lng = access
            length = min(_haversine_km(L["lat"], L["lng"], p_lat, p_lng) * 1000, PROFILE_MAX_M)
            heading = bearing_to(L["lat"], L["lng"], p_lat, p_lng)
            for step in range(1, PROFILE_SAMPLES):
                points.append(offset_point(L["lat"], L["lng"], heading, length * step / (PROFILE_SAMPLES - 1)))
    elevations = fetch_elevations(points, cache_dir)

    conn.execute("DELETE FROM listing_terrain")
    conn.execute("DELETE FROM training_gyms")
    for g in gyms:
        conn.execute(
            "INSERT OR REPLACE INTO training_gyms (osm_id, name, lat, lng, kind) "
            "VALUES (?, ?, ?, ?, ?)",
            (g["osm_id"], g["name"], g["lat"], g["lng"], g["kind"]),
        )

    class_counts: dict[str, int] = {}
    for L in listings:
        center = elevations[point_key(L["lat"], L["lng"])]
        samples = []
        for i in range(RING_POINTS):
            bearing = i * 360 / RING_POINTS
            elev = elevations[point_key(*offset_point(L["lat"], L["lng"], bearing, RING_RADIUS_M))]
            samples.append((bearing, elev - center))
        grade_pct = terrain.plane_grade(samples, RING_RADIUS_M)
        klass = terrain.grade_class(grade_pct)
        class_counts[klass] = class_counts.get(klass, 0) + 1

        park_name = park_lat = park_lng = park_walk = profile_json = None
        access = park_access.get(L["key"])
        if access:
            park_name, park_lat, park_lng = access
            park_walk = walk_minutes(L["lat"], L["lng"], park_lat, park_lng)
            length = min(_haversine_km(L["lat"], L["lng"], park_lat, park_lng) * 1000, PROFILE_MAX_M)
            heading = bearing_to(L["lat"], L["lng"], park_lat, park_lng)
            profile = [[0, round(center, 1)]]
            for step in range(1, PROFILE_SAMPLES):
                d = length * step / (PROFILE_SAMPLES - 1)
                elev = elevations[point_key(*offset_point(L["lat"], L["lng"], heading, d))]
                profile.append([round(d), round(elev, 1)])
            profile_json = json.dumps(profile)

        conn.execute(
            "INSERT INTO listing_terrain (listing_key, elevation_m, grade_pct, grade_class, "
            "park_name, park_lat, park_lng, park_walk_min, profile_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (L["key"], round(center, 1), round(grade_pct, 2), klass,
             park_name, park_lat, park_lng, park_walk, profile_json),
        )
    conn.commit()

    print(f"grade classes: {class_counts}")
    steep = conn.execute(
        "SELECT l.neighborhood, t.grade_pct FROM listing_terrain t "
        "JOIN listings l ON l.key = t.listing_key ORDER BY t.grade_pct DESC LIMIT 5"
    ).fetchall()
    flat = conn.execute(
        "SELECT l.neighborhood, t.grade_pct FROM listing_terrain t "
        "JOIN listings l ON l.key = t.listing_key ORDER BY t.grade_pct ASC LIMIT 5"
    ).fetchall()
    print("steepest:", [(r[0], r[1]) for r in steep])
    print("flattest:", [(r[0], r[1]) for r in flat])
    conn.close()


if __name__ == "__main__":
    main()
