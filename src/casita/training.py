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

from .terrain import profile_points
from .walk import BAKERIES, BEACHES, TRAILS, _haversine_km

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
    if runs:
        profile["avg_climb_m"] = round(total_climb / len(runs))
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


def load_run_distances(conn: sqlite3.Connection) -> list[float]:
    return [
        row[0] for row in conn.execute(
            "SELECT distance_km FROM training_runs ORDER BY day_offset, file"
        )
    ]


# ---------- the training week composer ----------
#
# Deterministic prose from profile + terrain + the repo's own anchors.
# No LLM anywhere in this path: every number is either measured from the
# runner's GPX or derived from fetched terrain, and every sentence that
# quotes one hedges with "about" because the DEM is 90 m resolution.

MILE_KM = 1.609
GRID = 1.3
BAKERY_FINISH_MAX_M = 1200
# Running burns roughly 60 kcal per km and a butter croissant is about
# 300, so one croissant per five kilometers. Rough on purpose.
KM_PER_CROISSANT = 5

_NUMBER_WORDS = ["zero", "one", "two", "three", "four", "five", "six",
                 "seven", "eight", "nine", "ten", "eleven", "twelve"]

_GRADE_LINE = {
    "flat": "The blocks around this door are essentially flat.",
    "rolling": "This block sits on a gentle grade, about {pct}%.",
    "hilly": "This block sits on a hill, about {pct}% grade.",
    "steep": "The streets here are steep, about {pct}% grade.",
}

_LONG_CLIMB = {
    "flat": "Flat nearly the whole way out.",
    "rolling": "Gently rolling on the way out.",
    "hilly": "Expect some climbing from the door.",
    "steep": "It climbs hard leaving the door.",
}


def _fmt_minutes(minutes: float) -> int:
    return round(minutes) if minutes < 15 else round(minutes / 5) * 5


def _strip_climb(terrain: sqlite3.Row, out_leg_m: float) -> float | None:
    """Out-and-back climb over the first out_leg_m of the profile strip.

    Every descent on the way out is a climb on the way back, so the
    total is ups plus downs of the single leg, not double the ups. A
    door above a waterfront park climbs on the return even though the
    run out is all downhill.
    """
    pts = profile_points(terrain)
    if len(pts) < 2:
        return None
    climb = 0.0
    prev = pts[0]
    for d, e in pts[1:]:
        if d > out_leg_m:
            break
        climb += abs(e - prev[1])
        prev = (d, e)
    return climb


def _toward(lat: float, lng: float, to_lat: float, to_lng: float,
            meters: float) -> tuple[float, float]:
    """Point meters along the line from (lat, lng) toward the target."""
    total = _haversine_km(lat, lng, to_lat, to_lng) * 1000
    if total == 0:
        return lat, lng
    f = meters / total
    return lat + (to_lat - lat) * f, lng + (to_lng - lng) * f


def week_for(profile: dict, terrain: sqlite3.Row | None, gyms: list[dict],
             lat: float, lng: float, marin: bool,
             run_distances: list[float]) -> dict | None:
    """Compose the three-run week for one address, or None when there is
    not enough data to say anything honest.

    Each run carries the place names it mentions and the route stops
    behind it, so the renderer can highlight the names and link a
    directions route without re-deriving anything.
    """
    if not profile or not profile.get("steady_pace") or not profile.get("typical_km"):
        return None

    park = terrain["park_name"] if terrain and terrain["park_name"] else None
    park_pt = (terrain["park_lat"], terrain["park_lng"]) if park else None

    intro = []
    intro_places = []
    if terrain:
        intro.append(_GRADE_LINE[terrain["grade_class"]].format(
            pct=round(terrain["grade_pct"])))
        if park:
            intro.append(f"{park} is about a {terrain['park_walk_min']} minute walk.")
            intro_places.append(park)

    easy_min = _fmt_minutes(MILE_KM * profile.get("easy_pace", profile["steady_pace"]))
    where = f"toward {park}" if park else "from the door"
    easy_text = f"One mile out and back {where}, about {easy_min} minutes at your easy pace."
    climb = _strip_climb(terrain, MILE_KM * 1000 / 2) if terrain else None
    if climb is not None:
        easy_text += (
            " Essentially no climb." if climb < 10
            else f" About {round(climb / 5) * 5} m of climb."
        )
    easy = {
        "key": "easy", "label": "easy day", "text": easy_text,
        "places": [park] if park else [],
        "stops": [park_pt] if park_pt else [_toward(lat, lng, lat + 0.01, lng, MILE_KM * 500)],
        "mode": "walking", "loop": True,
    }

    typical = profile["typical_km"]
    steady_min = _fmt_minutes(typical * profile["steady_pace"])
    standard_text = f"About {typical:g} km at your steady pace, roughly {steady_min} minutes."
    matches = sum(1 for d in run_distances if abs(d - typical) <= 0.15 * typical)
    if matches >= 3:
        standard_text += f" Matches {matches} of your last {len(run_distances)} runs."
    # Turnaround at half the distance, headed toward the park when there
    # is one: a real out-and-back rather than an abstract number.
    head_to = park_pt or (lat + 0.01, lng)
    turnaround = _toward(lat, lng, head_to[0], head_to[1], typical * 1000 / 2 / GRID)
    standard = {
        "key": "standard", "label": "standard", "text": standard_text,
        "places": [], "stops": [turnaround], "mode": "walking", "loop": True,
    }

    long = _compose_long(profile, terrain, lat, lng, marin)

    rows = [easy, standard, long]
    if gyms:
        g = gyms[0]
        region = "Marin County, CA" if marin else "San Francisco, CA"
        rows.append({
            "key": "gym",
            "label": "studio" if g.get("kind") == "studio" else "gym",
            "text": f"{g['walk_min']} min walk.",
            # The name renders as a maps place link so reviews and hours
            # are one click away; coordinates alone reverse-geocode to a
            # bare street address.
            "place": {"name": g["name"], "query": f"{g['name']}, {region}"},
            "places": [],
            "stops": [(g["lat"], g["lng"])],
            "mode": "walking",
            "loop": False,
        })

    return {"intro": " ".join(intro), "intro_places": intro_places,
            "runs": rows,
            "outro": _compose_outro(profile, terrain)}


def _compose_outro(profile: dict, terrain: sqlite3.Row | None) -> str:
    """One compared-to-what-you-are-used-to line, only where the data
    earns it. Silence beats a forced observation."""
    if not terrain:
        return ""
    avg_climb = profile.get("avg_climb_m")
    climb_per_km = profile.get("climb_per_km", 0)
    if terrain["grade_class"] == "flat" and climb_per_km >= 10:
        return "Flatter than what you are used to. Your pace will look suspicious here."
    if terrain["grade_class"] in ("hilly", "steep") and avg_climb:
        first_km = _strip_climb(terrain, 500)
        if first_km is not None and first_km >= avg_climb:
            return (
                f"Your runs so far climb about {round(avg_climb / 5) * 5} m "
                "on average. The easy loop here does that before the first kilometer."
            )
    return ""


def _compose_long(profile: dict, terrain: sqlite3.Row | None,
                  lat: float, lng: float, marin: bool) -> dict:
    max_km = profile.get("max_km") or profile["typical_km"]
    candidates = [a for a in TRAILS + BEACHES if (a.lat > 37.84) == marin]
    dest = min(
        candidates,
        key=lambda a: abs(2 * _haversine_km(lat, lng, a.lat, a.lng) * GRID - max_km),
    )
    round_trip = 2 * _haversine_km(lat, lng, dest.lat, dest.lng) * GRID

    if marin:
        sentence = (
            f"Drive to {dest.short} and run from there: about {round(max_km):g} km "
            f"on the trails matches your longest."
        )
    elif round_trip > max_km * 1.7:
        # Every anchor is far from this door; an honest suggestion is
        # distance-first rather than destination-first.
        sentence = (
            f"About {round(max_km):g} km out and back at easy effort, "
            f"or stretch it to {dest.short}, about {round(round_trip):g} km round trip."
        )
    else:
        sentence = f"About {round(round_trip):g} km out and back to {dest.short}."
        stretch = round_trip - max_km
        if stretch > 1:
            sentence += f" That is about {round(stretch):g} km past your longest, so ease into it."
    if terrain:
        sentence += " " + _LONG_CLIMB[terrain["grade_class"]]

    places = [dest.short]
    stops = [(dest.lat, dest.lng)]
    bakery = min(BAKERIES, key=lambda b: _haversine_km(dest.lat, dest.lng, b.lat, b.lng))
    bakery_m = _haversine_km(dest.lat, dest.lng, bakery.lat, bakery.lng) * 1000
    if bakery_m <= BAKERY_FINISH_MAX_M:
        end = "trailhead" if marin else "turnaround"
        if bakery_m <= 400:
            dist = f"practically at the {end}"
        elif bakery_m < 950:
            dist = f"about {round(bakery_m / 100) * 100:g} m from the {end}"
        else:
            dist = f"about {round(bakery_m / 100) / 10:g} km from the {end}"
        run_km = max_km if marin else round_trip
        n = max(1, round(run_km / KM_PER_CROISSANT))
        count = _NUMBER_WORDS[n] if n < len(_NUMBER_WORDS) else str(n)
        sentence += (
            f" {bakery.short} is {dist}. The run is worth roughly "
            f"{count} croissant{'s' if n != 1 else ''}."
        )
        places.append(bakery.short)
        if not marin:
            # The walking route loops door, anchor, bakery, door. The
            # Marin route is just the drive to the trailhead.
            stops.append((bakery.lat, bakery.lng))

    return {"key": "long", "label": "long run", "text": sentence,
            "places": places, "stops": stops,
            "mode": "driving" if marin else "walking", "loop": not marin}
