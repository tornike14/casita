"""Terrain context for the training feature: block grade, nearest park
access and gyms around each listing.

Rows are precomputed by scripts/fetch_terrain.py from OpenStreetMap and
Open-Meteo elevation data, then committed with the fixture, so the demo
stays offline and credentials-free. The DEM behind the grades is
Copernicus GLO-90 at 90 m resolution: good enough to tell a hill from a
flat, too coarse for street-level precision. Prose built on these
numbers should say "about".
"""
import json
import math
import sqlite3

from .walk import walk_minutes

GYM_MAX_WALK_MIN = 30


def plane_grade(samples: list[tuple[float, float]], radius_m: float) -> float:
    """Grade percent from a least-squares plane fit through ring samples.

    samples are (bearing_deg, elevation_delta_m) pairs taken at radius_m
    from the listing, bearings evenly spread. The fitted gradient is the
    block's overall slope; taking the steepest single direction instead
    would call most of SF steep.
    """
    n = len(samples)
    gx = sum(d * math.cos(math.radians(b)) for b, d in samples) / (n / 2 * radius_m)
    gy = sum(d * math.sin(math.radians(b)) for b, d in samples) / (n / 2 * radius_m)
    return math.hypot(gx, gy) * 100


def grade_class(grade_pct: float) -> str:
    if grade_pct < 2:
        return "flat"
    if grade_pct < 5:
        return "rolling"
    if grade_pct < 9:
        return "hilly"
    return "steep"


def door_badge(t_row: sqlite3.Row | None) -> str | None:
    """Index-card label for the door: trail beats grade when a park is
    practically outside."""
    if t_row is None:
        return None
    walk = t_row["park_walk_min"]
    if walk is not None and walk <= 4:
        return "trail door"
    return "flat door" if t_row["grade_class"] in ("flat", "rolling") else "hill door"


def terrain_for(conn: sqlite3.Connection, listing_key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM listing_terrain WHERE listing_key = ?", (listing_key,)
    ).fetchone()


def profile_points(terrain: sqlite3.Row) -> list[tuple[float, float]]:
    """Parse profile_json into (meters_from_door, elevation_m) pairs."""
    if not terrain["profile_json"]:
        return []
    return [(d, e) for d, e in json.loads(terrain["profile_json"])]


def gyms_near(
    conn: sqlite3.Connection,
    lat: float,
    lng: float,
    limit: int = 2,
    max_walk_min: int = GYM_MAX_WALK_MIN,
) -> list[dict]:
    """Nearest gyms by offline walk time, deduped by name. Real gyms
    rank ahead of yoga and pilates studios even when a studio is
    closer; a studio only leads when it is all the area has.

    Empty list when the area has none within max_walk_min, which the
    renderer treats as "skip the gym line".
    """
    rows = conn.execute("SELECT name, lat, lng, kind FROM training_gyms").fetchall()
    scored = []
    for r in rows:
        minutes = walk_minutes(lat, lng, r["lat"], r["lng"])
        if minutes <= max_walk_min:
            scored.append({
                "name": r["name"], "walk_min": minutes,
                "lat": r["lat"], "lng": r["lng"], "kind": r["kind"],
            })
    scored.sort(key=lambda g: (g["kind"] != "gym", g["walk_min"]))
    out = []
    seen_names = set()
    for g in scored:
        if g["name"] in seen_names:
            continue
        seen_names.add(g["name"])
        out.append(g)
        if len(out) == limit:
            break
    return out
