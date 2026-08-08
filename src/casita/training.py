"""GPX import and the runner profile behind the training feature.

Reads a folder of GPX exports (Strava's per-activity export works as
is), computes stats from the full tracks, then stores only sanitized
data. Every point within the privacy radius of the run's start is
dropped before anything is written: a radius mask rather than a path
trim, so a loop that passes the door mid-run is caught too. Tracks are
thinned, heart rate never leaves the source folder and calendar dates
become day offsets. Stats stay exact because they are computed before
the mask.

Import is one file at a time so a heavy archive (years of activities,
multi-hour tracks) works the same as a small one. Corrupt or empty
files are skipped with a warning instead of failing the batch.
"""
from __future__ import annotations

import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from .walk import _haversine_km

PRIVACY_RADIUS_M = 250
# Stored coordinates are rounded to 5 decimals, which can move a boundary
# point about a meter. Masking slightly past the radius keeps every stored
# point at or beyond the promised distance.
MASK_SLACK_M = 5
THIN_STEP = 5
PAUSE_GAP_S = 30
ELE_SPIKE_M = 20
DATE_BASE = datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp()


def _tag(el) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _parse_time(text: str) -> float:
    return datetime.fromisoformat(text.strip().replace("Z", "+00:00")).timestamp()


def parse_gpx(path: Path) -> tuple[str | None, list[tuple]]:
    """Parse one GPX file into (name, points).

    Points are (lat, lng, ele, epoch_s) with ele and epoch_s possibly
    None. iterparse plus per-point clearing keeps memory flat on
    multi-hour tracks. Raises ValueError when no track points exist.
    """
    name = None
    in_trk = False
    points: list[tuple] = []
    for event, el in ET.iterparse(str(path), events=("start", "end")):
        tag = _tag(el)
        if event == "start":
            if tag == "trk":
                in_trk = True
            continue
        # Only the track's own name: <metadata><author><name> would leak
        # the runner's real name into the stored title.
        if tag == "name" and in_trk and name is None:
            name = (el.text or "").strip() or None
        elif tag == "trkpt":
            ele = ts = None
            for child in el:
                ctag = _tag(child)
                if ctag == "ele" and child.text:
                    ele = float(child.text)
                elif ctag == "time" and child.text:
                    ts = _parse_time(child.text)
            points.append((float(el.get("lat")), float(el.get("lon")), ele, ts))
            el.clear()
    if not points:
        raise ValueError("no track points")
    return name, points


def first_point(path: Path) -> tuple[float, float, float | None] | None:
    """Start coordinates plus the first available timestamp.

    Keeps scanning past untimed leading points so a file whose early
    trackpoints lack <time> still anchors the date shift instead of
    leaking real dates later in the track.
    """
    lat = lng = ts = None
    for _, el in ET.iterparse(str(path)):
        if _tag(el) == "trkpt":
            if lat is None:
                lat, lng = float(el.get("lat")), float(el.get("lon"))
            for child in el:
                if _tag(child) == "time" and child.text:
                    ts = _parse_time(child.text)
                    break
            if ts is not None:
                break
            el.clear()
    if lat is None:
        return None
    return lat, lng, ts


def stats(points: list[tuple]) -> dict:
    """Distance, moving time, pace and climb from the full track.

    Moving time skips gaps over PAUSE_GAP_S (standing at a light, a
    pause) and climb ignores single-step jumps over ELE_SPIKE_M (GPS
    elevation spikes).
    """
    dist_km = 0.0
    moving_s = 0.0
    climb = 0.0
    prev = points[0]
    for p in points[1:]:
        dist_km += _haversine_km(prev[0], prev[1], p[0], p[1])
        if prev[3] is not None and p[3] is not None:
            dt = p[3] - prev[3]
            if 0 < dt <= PAUSE_GAP_S:
                moving_s += dt
        if prev[2] is not None and p[2] is not None:
            de = p[2] - prev[2]
            if 0 < de < ELE_SPIKE_M:
                climb += de
        prev = p
    duration_min = moving_s / 60
    pace = duration_min / dist_km if dist_km > 0.5 and duration_min > 0 else None
    return {
        "distance_km": round(dist_km, 2),
        "duration_min": round(duration_min, 1),
        "pace_min_per_km": round(pace, 2) if pace else None,
        "climb_m": round(climb),
    }


def mask_home(points: list[tuple], radius_m: float,
              homes: list[tuple[float, float]] | None = None) -> list[tuple]:
    """Drop every point within radius_m of any home coordinate.

    homes defaults to this run's start. An import batch passes every
    run's start instead: each one is a doorstep (yours, a friend's),
    and a run that started at the park can still trot past your own
    front door mid-route.
    """
    if radius_m <= 0:
        return list(points)
    if homes is None:
        homes = [(points[0][0], points[0][1])]
    return [
        p for p in points
        if all(_haversine_km(h[0], h[1], p[0], p[1]) * 1000 >= radius_m for h in homes)
    ]


def write_sanitized(path: Path, name: str | None, points: list[tuple],
                    shift_s: float | None) -> None:
    """Write a minimal GPX: masked, thinned points, shifted times, no
    heart rate or other extensions. Without a known shift, times are
    dropped entirely rather than written unshifted."""
    gpx = ET.Element("gpx", version="1.1", creator="casita training import",
                     xmlns="http://www.topografix.com/GPX/1/1")
    trk = ET.SubElement(gpx, "trk")
    if name:
        ET.SubElement(trk, "name").text = name
    seg = ET.SubElement(trk, "trkseg")
    for lat, lng, ele, ts in points:
        pt = ET.SubElement(seg, "trkpt", lat=f"{lat:.5f}", lon=f"{lng:.5f}")
        if ele is not None:
            ET.SubElement(pt, "ele").text = f"{ele:.1f}"
        if ts is not None and shift_s is not None:
            shifted = datetime.fromtimestamp(ts - shift_s, tz=timezone.utc)
            ET.SubElement(pt, "time").text = shifted.strftime("%Y-%m-%dT%H:%M:%SZ")
    ET.ElementTree(gpx).write(path, encoding="UTF-8", xml_declaration=True)


def build_profile(runs: list[dict]) -> dict:
    """Aggregate imported runs into the numbers the composer needs.

    Easy pace is the median of the slower half of runs, steady the
    median of all, so the bands come from what the runner actually does
    rather than a formula. Degrades gracefully: one run makes both
    bands equal.
    """
    paced = sorted(r["pace_min_per_km"] for r in runs if r["pace_min_per_km"])
    dists = sorted(r["distance_km"] for r in runs)
    profile = {
        "runs_count": len(runs),
        "typical_km": round(median(dists), 1) if dists else 0,
        "max_km": round(max(dists), 1) if dists else 0,
    }
    if paced:
        profile["steady_pace"] = round(median(paced), 2)
        profile["easy_pace"] = round(median(paced[len(paced) // 2:]), 2)
    total_km = sum(r["distance_km"] for r in runs)
    total_climb = sum(r["climb_m"] or 0 for r in runs)
    if total_km:
        profile["climb_per_km"] = round(total_climb / total_km, 1)
    offsets = [r["day_offset"] for r in runs]
    weeks = max(1.0, (max(offsets) - min(offsets) + 1) / 7) if offsets else 1.0
    profile["weekly_km"] = round(total_km / weeks, 1)
    return profile


def _near_homes(points: list[tuple], homes: list[tuple[float, float]],
                radius_m: float) -> list[tuple[float, float]]:
    """Homes within reach of this track's bounding box. Keeps the mask
    linear when a multi-year archive brings hundreds of start points."""
    margin = radius_m / 111_320 * 2  # degrees; generous enough for longitude
    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    lo_lat, hi_lat = min(lats) - margin, max(lats) + margin
    lo_lng, hi_lng = min(lngs) - margin, max(lngs) + margin
    return [h for h in homes if lo_lat <= h[0] <= hi_lat and lo_lng <= h[1] <= hi_lng]


def import_folder(
    folder: Path,
    conn: sqlite3.Connection,
    runs_dir: Path,
    privacy_radius: float = PRIVACY_RADIUS_M,
) -> dict:
    """Import every .gpx in folder, write sanitized copies to runs_dir
    and rebuild training_runs plus training_profile. Returns the profile."""
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() == ".gpx")
    if not files:
        raise ValueError(f"no .gpx files in {folder}")

    starts: dict[Path, tuple | None] = {}
    for f in files:
        try:
            starts[f] = first_point(f)
        except (ET.ParseError, ValueError, TypeError, OSError):
            starts[f] = None
    homes = [(s[0], s[1]) for s in starts.values() if s]
    timed = [s[2] for s in starts.values() if s and s[2] is not None]
    # One shared shift keeps spacing between runs while dropping the
    # calendar: the earliest run lands on 2000-01-01. None means no file
    # carries timestamps, and write_sanitized then omits times.
    shift_s = min(timed) - DATE_BASE if timed else None
    earliest = min(timed) if timed else None
    mask_radius = privacy_radius + MASK_SLACK_M if privacy_radius > 0 else 0

    runs_dir.mkdir(parents=True, exist_ok=True)
    # A re-import must not leave sanitized files from an earlier batch
    # behind: they were masked under that batch's starts and radius.
    for old in runs_dir.glob("*.gpx"):
        old.unlink()
    imported: list[dict] = []
    used_names: set[str] = set()
    skipped = 0
    for f in files:
        try:
            name, points = parse_gpx(f)
        except (ET.ParseError, ValueError, TypeError, OSError) as e:
            print(f"  skipping {f.name}: {e}")
            skipped += 1
            continue
        run = stats(points)
        kept = mask_home(points, mask_radius, _near_homes(points, homes, mask_radius))
        kept = kept[::THIN_STEP]
        out_name = _unique_name(_safe_name(f.stem), used_names)
        write_sanitized(runs_dir / out_name, name, kept, shift_s)
        start = starts.get(f)
        start_ts = start[2] if start else None
        day_offset = int((start_ts - earliest) // 86400) if start_ts and earliest else 0
        imported.append({
            "file": out_name,
            "name": name,
            "day_offset": day_offset,
            **run,
        })

    if not imported:
        raise ValueError("no importable runs")
    imported.sort(key=lambda r: (r["day_offset"], r["file"]))

    conn.execute("DELETE FROM training_runs")
    conn.execute("DELETE FROM training_profile")
    for r in imported:
        conn.execute(
            "INSERT INTO training_runs (file, name, distance_km, duration_min, "
            "pace_min_per_km, climb_m, day_offset) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (r["file"], r["name"], r["distance_km"], r["duration_min"],
             r["pace_min_per_km"], r["climb_m"], r["day_offset"]),
        )
    profile = build_profile(imported)
    for key, value in profile.items():
        conn.execute(
            "INSERT INTO training_profile (key, value) VALUES (?, ?)", (key, value)
        )
    conn.commit()
    profile["skipped"] = skipped
    return profile


def _safe_name(stem: str) -> str:
    cleaned = "".join(c if c.isalnum() else "-" for c in stem.lower())
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    return cleaned.strip("-") or "run"


def _unique_name(base: str, used: set[str]) -> str:
    name = base + ".gpx"
    counter = 2
    while name in used:
        name = f"{base}-{counter}.gpx"
        counter += 1
    used.add(name)
    return name


def load_profile(conn: sqlite3.Connection) -> dict:
    return {
        row["key"]: row["value"]
        for row in conn.execute("SELECT key, value FROM training_profile")
    }
