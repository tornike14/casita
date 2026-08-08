import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from casita import storage, training
from casita.walk import _haversine_km

HOME = (40.7493, -74.1522)


def _circle_point(center, bearing_deg, meters):
    lat = center[0] + meters * math.cos(math.radians(bearing_deg)) / 111_320
    lng = center[1] + meters * math.sin(math.radians(bearing_deg)) / (
        111_320 * math.cos(math.radians(center[0]))
    )
    return lat, lng


def _write_gpx(path, points, name="test run", metadata=""):
    hr = (
        '<extensions><gpxtpx:TrackPointExtension>'
        "<gpxtpx:hr>140</gpxtpx:hr>"
        "</gpxtpx:TrackPointExtension></extensions>"
    )
    body = "".join(
        f'<trkpt lat="{lat:.7f}" lon="{lng:.7f}">'
        f"<ele>{ele:.1f}</ele>{f'<time>{ts}</time>' if ts else ''}{hr}</trkpt>"
        for lat, lng, ele, ts in points
    )
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx creator="StravaGPX" version="1.1" '
        'xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
        f"{metadata}"
        f"<trk><name>{name}</name><type>running</type><trkseg>{body}</trkseg></trk></gpx>"
    )


def _out_and_back(start_iso="2026-06-01T08:00:00Z", leg_m=800, step_m=20, ele=10.0):
    """Straight out east and back, one point per step, 6 s per step."""
    t0 = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    points = []
    offsets = list(range(0, leg_m + 1, step_m))
    offsets += list(range(leg_m - step_m, -1, -step_m))
    for i, meters in enumerate(offsets):
        lat, lng = _circle_point(HOME, 90, meters)
        ts = (t0 + timedelta(seconds=6 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        points.append((lat, lng, ele, ts))
    return points


def test_parse_gpx_reads_name_points_and_times(tmp_path):
    f = tmp_path / "run.gpx"
    _write_gpx(f, _out_and_back())
    name, points = training.parse_gpx(f)
    assert name == "test run"
    assert len(points) == 81
    lat, lng, ele, ts = points[0]
    assert (round(lat, 4), round(lng, 4)) == (40.7493, -74.1522)
    assert ele == 10.0
    assert ts is not None


def test_mask_home_drops_midrun_reentry(tmp_path):
    points = []
    t0 = datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)
    # Out past the radius, dip back inside it mid-run, out again, home.
    path_m = [0, 100, 400, 800, 150, 700, 400, 100, 0]
    for i, meters in enumerate(path_m):
        lat, lng = _circle_point(HOME, 90, meters)
        points.append((lat, lng, 10.0, (t0 + timedelta(minutes=i)).timestamp()))
    kept = training.mask_home(points, 250)
    kept_m = [round(_haversine_km(HOME[0], HOME[1], p[0], p[1]) * 1000) for p in kept]
    assert all(m >= 250 for m in kept_m)
    assert len(kept) == 4


def test_mask_covers_every_start_in_the_batch(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write_gpx(src / "home.gpx", _out_and_back())
    # Second run starts 600 m north of home and runs south straight
    # through the home point. Its own start mask cannot cover home.
    t0 = datetime(2026, 6, 3, 8, 0, tzinfo=timezone.utc)
    field = _circle_point(HOME, 0, 600)
    passing = []
    for i, meters in enumerate(range(0, 1201, 20)):
        lat, lng = _circle_point(field, 180, meters)
        ts = (t0 + timedelta(seconds=6 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        passing.append((lat, lng, 10.0, ts))
    _write_gpx(src / "field.gpx", passing)

    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        training.import_folder(src, conn, tmp_path / "runs")
    _, kept = training.parse_gpx(tmp_path / "runs" / "field.gpx")
    for lat, lng, _, _ in kept:
        assert _haversine_km(HOME[0], HOME[1], lat, lng) * 1000 >= 250
        assert _haversine_km(field[0], field[1], lat, lng) * 1000 >= 250


def test_stats_identical_with_and_without_mask(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write_gpx(src / "a.gpx", _out_and_back())

    rows = {}
    for label, radius in (("masked", 250), ("unmasked", 0)):
        monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / f"{label}.sqlite"))
        with storage.connect() as conn:
            training.import_folder(src, conn, tmp_path / f"runs-{label}", privacy_radius=radius)
            rows[label] = conn.execute(
                "SELECT distance_km, duration_min, pace_min_per_km, climb_m "
                "FROM training_runs"
            ).fetchall()
    assert [tuple(r) for r in rows["masked"]] == [tuple(r) for r in rows["unmasked"]]


def test_sanitized_copy_is_masked_thinned_and_date_shifted(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write_gpx(src / "a.gpx", _out_and_back())
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    runs_dir = tmp_path / "runs"
    with storage.connect() as conn:
        training.import_folder(src, conn, runs_dir)
    out = (runs_dir / "a.gpx").read_text()
    assert "hr" not in out
    assert "2026" not in out
    assert "2000-01-01" in out
    _, kept = training.parse_gpx(runs_dir / "a.gpx")
    for lat, lng, _, _ in kept:
        assert _haversine_km(HOME[0], HOME[1], lat, lng) * 1000 >= 250
    assert len(kept) <= 81 // training.THIN_STEP + 1


def test_import_skips_corrupt_file_and_continues(tmp_path, monkeypatch, capsys):
    src = tmp_path / "src"
    src.mkdir()
    _write_gpx(src / "good.gpx", _out_and_back())
    (src / "broken.gpx").write_text("<?xml version='1.0'?><gpx><trk><trkseg>")
    (src / "empty.gpx").write_text(
        '<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1">'
        "<trk><trkseg></trkseg></trk></gpx>"
    )
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        profile = training.import_folder(src, conn, tmp_path / "runs")
        count = conn.execute("SELECT COUNT(*) FROM training_runs").fetchone()[0]
    assert count == 1
    assert profile["skipped"] == 2
    assert "skipping" in capsys.readouterr().out


def test_import_ultra_outlier_keeps_profile_sane(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    for i in range(3):
        _write_gpx(src / f"road{i}.gpx", _out_and_back(f"2026-06-0{i + 1}T08:00:00Z"))
    # A 64 km mountain day: 4000 points, 8 m elevation gain per step.
    t0 = datetime(2026, 6, 10, 6, 0, tzinfo=timezone.utc)
    ultra = []
    for i in range(4000):
        lat, lng = _circle_point(HOME, 45, i * 16)
        ts = (t0 + timedelta(seconds=8 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ultra.append((lat, lng, 10.0 + (i % 3), ts))
    _write_gpx(src / "ultra.gpx", ultra)

    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        profile = training.import_folder(src, conn, tmp_path / "runs")
    assert profile["runs_count"] == 4
    assert profile["max_km"] > 60
    assert profile["typical_km"] < 3
    assert 0 < profile["steady_pace"] < 15


def test_parse_gpx_ignores_author_name_in_metadata(tmp_path):
    f = tmp_path / "run.gpx"
    meta = "<metadata><author><name>Jane Q Runner</name></author></metadata>"
    _write_gpx(f, _out_and_back(), name="Morning Run", metadata=meta)
    name, _ = training.parse_gpx(f)
    assert name == "Morning Run"


def test_import_survives_bad_time_and_missing_coords(tmp_path, monkeypatch, capsys):
    src = tmp_path / "src"
    src.mkdir()
    _write_gpx(src / "good.gpx", _out_and_back())
    bad_time = (
        '<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        '<trkpt lat="40.75" lon="-74.15"><time>not-a-time</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    (src / "bad_time.gpx").write_text(bad_time)
    no_coords = (
        '<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        "<trkpt><ele>5.0</ele></trkpt>"
        "</trkseg></trk></gpx>"
    )
    (src / "no_coords.gpx").write_text(no_coords)
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        profile = training.import_folder(src, conn, tmp_path / "runs")
    assert profile["runs_count"] == 1
    assert profile["skipped"] == 2


def test_untimed_leading_points_never_leak_real_dates(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    points = _out_and_back()
    # First points untimed, real timestamps only appear mid-track.
    points = [(lat, lng, ele, None) for lat, lng, ele, _ in points[:10]] + points[10:]
    _write_gpx(src / "a.gpx", points)
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        training.import_folder(src, conn, tmp_path / "runs")
    out = (tmp_path / "runs" / "a.gpx").read_text()
    assert "2026" not in out
    assert "2000-01-01" in out


def test_reimport_removes_stale_sanitized_files(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write_gpx(src / "keep.gpx", _out_and_back())
    _write_gpx(src / "gone.gpx", _out_and_back("2026-06-02T08:00:00Z"))
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    runs_dir = tmp_path / "runs"
    with storage.connect() as conn:
        training.import_folder(src, conn, runs_dir)
        (src / "gone.gpx").unlink()
        training.import_folder(src, conn, runs_dir)
    assert sorted(p.name for p in runs_dir.glob("*.gpx")) == ["keep.gpx"]


def test_colliding_filenames_get_unique_sanitized_names(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write_gpx(src / "morning run.gpx", _out_and_back())
    _write_gpx(src / "morning-run.gpx", _out_and_back("2026-06-02T08:00:00Z"))
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        training.import_folder(src, conn, tmp_path / "runs")
        files = [r[0] for r in conn.execute("SELECT file FROM training_runs")]
    assert sorted(files) == ["morning-run-2.gpx", "morning-run.gpx"]
    assert sorted(p.name for p in (tmp_path / "runs").glob("*.gpx")) == sorted(files)


def test_privacy_radius_zero_disables_the_mask(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write_gpx(src / "a.gpx", _out_and_back())
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        training.import_folder(src, conn, tmp_path / "runs", privacy_radius=0)
    _, kept = training.parse_gpx(tmp_path / "runs" / "a.gpx")
    assert len(kept) == math.ceil(81 / training.THIN_STEP)
    assert _haversine_km(HOME[0], HOME[1], kept[0][0], kept[0][1]) < 0.01


PROFILE = {
    "steady_pace": 6.17, "easy_pace": 6.3, "typical_km": 5.3, "max_km": 10.6,
    "weekly_km": 14.4, "climb_per_km": 14.4, "avg_climb_m": 76, "runs_count": 15,
}
TERRAIN_FLAT = {
    "grade_class": "flat", "grade_pct": 0.8, "park_name": "Argonne Playground",
    "park_lat": 37.7776, "park_lng": -122.4791, "park_walk_min": 8,
    "profile_json": '[[0, 5.0], [400, 6.0], [800, 6.5]]',
}
GYMS = [{"name": "Sunset Gym", "walk_min": 9, "lat": 37.76, "lng": -122.49, "kind": "gym"}]
SF = (37.776, -122.49)
DISTANCES = [5.0, 5.2, 5.3, 5.5, 7.5, 10.6]


def _run(week, key):
    return next(r for r in week["runs"] if r["key"] == key)


def test_week_for_is_deterministic_and_reads_right():
    args = (PROFILE, TERRAIN_FLAT, GYMS, SF[0], SF[1], False, DISTANCES)
    week = training.week_for(*args)
    assert week == training.week_for(*args)
    assert "essentially flat" in week["intro"]
    assert "Argonne Playground" in week["intro"]
    assert week["intro_places"] == ["Argonne Playground"]
    gym = _run(week, "gym")
    assert gym["label"] == "gym"
    assert gym["text"] == "9 min walk."
    assert gym["place"] == {"name": "Sunset Gym", "query": "Sunset Gym, San Francisco, CA"}
    assert gym["loop"] is False
    assert gym["stops"] == [(GYMS[0]["lat"], GYMS[0]["lng"])]
    easy = _run(week, "easy")
    assert easy["text"].startswith("One mile out and back toward Argonne Playground")
    assert "easy pace" in easy["text"]
    assert easy["stops"] == [(TERRAIN_FLAT["park_lat"], TERRAIN_FLAT["park_lng"])]
    standard = _run(week, "standard")
    assert "About 5.3 km" in standard["text"]
    assert "Matches 4 of your last 6 runs." in standard["text"]
    assert len(standard["stops"]) == 1
    long = _run(week, "long")
    assert "out and back" in long["text"]
    assert long["mode"] == "walking"
    assert long["places"][0] in long["text"]
    assert len(long["stops"]) >= 1


def test_easy_day_counts_the_return_climb_on_a_downhill_start():
    # Door above a waterfront park: all downhill out means the same
    # meters climbed coming back.
    terrain = dict(TERRAIN_FLAT, grade_class="steep", grade_pct=18.0,
                   profile_json='[[0, 33.0], [80, 20.0], [160, 7.0]]')
    week = training.week_for(PROFILE, terrain, [], SF[0], SF[1], False, DISTANCES)
    assert "About 25 m of climb." in _run(week, "easy")["text"]


def test_week_for_marin_listing_uses_drive_phrasing():
    week = training.week_for(PROFILE, None, [], 37.906, -122.545, True, DISTANCES)
    long = _run(week, "long")
    assert long["text"].startswith("Drive to ")
    assert "11 km" in long["text"]
    assert long["mode"] == "driving"
    assert len(long["stops"]) == 1


def test_week_for_without_profile_returns_none():
    assert training.week_for({}, TERRAIN_FLAT, GYMS, SF[0], SF[1], False, []) is None


def test_week_for_no_gym_no_park_still_composes():
    terrain = dict(TERRAIN_FLAT, park_name=None, park_lat=None, park_lng=None,
                   profile_json=None)
    week = training.week_for(PROFILE, terrain, [], SF[0], SF[1], False, DISTANCES)
    assert [r["key"] for r in week["runs"]] == ["easy", "standard", "long"]
    assert "out and back from the door" in _run(week, "easy")["text"]


def test_gyms_near_prefers_real_gym_over_closer_studio(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        conn.executemany(
            "INSERT INTO training_gyms (osm_id, name, lat, lng, kind) VALUES (?, ?, ?, ?, ?)",
            [
                ("node/1", "Purusha YogaStudio", 37.7702, -122.4402, "studio"),
                ("node/2", "Sunset Fitness", 37.7740, -122.4440, "gym"),
            ],
        )
        from casita.terrain import gyms_near

        near = gyms_near(conn, 37.7700, -122.4400)
        assert near[0]["name"] == "Sunset Fitness"
        assert near[0]["walk_min"] > near[1]["walk_min"]


def test_gym_row_labels_a_studio_honestly():
    studio = [{"name": "Purusha YogaStudio", "walk_min": 9,
               "lat": 37.76, "lng": -122.49, "kind": "studio"}]
    week = training.week_for(PROFILE, TERRAIN_FLAT, studio, SF[0], SF[1], False, DISTANCES)
    gym = _run(week, "gym")
    assert gym["label"] == "studio"
    assert gym["place"]["name"] == "Purusha YogaStudio"


def test_long_run_prices_itself_in_croissants():
    # North Mill Valley door: Dipsea is the matching trailhead and
    # Madrona bakery sits 160 m from it.
    marin = training.week_for(PROFILE, None, [], 37.94, -122.548, True, DISTANCES)
    text = _run(marin, "long")["text"]
    assert "practically at the trailhead" in text
    assert "worth roughly two croissants" in text


def test_outro_flat_listing_for_a_climbing_runner():
    week = training.week_for(PROFILE, TERRAIN_FLAT, GYMS, SF[0], SF[1], False, DISTANCES)
    assert week["outro"] == (
        "Flatter than what you are used to. Your pace will look suspicious here."
    )


def test_outro_steep_listing_compares_first_kilometer():
    terrain = dict(TERRAIN_FLAT, grade_class="steep", grade_pct=15.0,
                   profile_json='[[0, 5.0], [250, 45.0], [500, 85.0], [800, 110.0]]')
    week = training.week_for(PROFILE, terrain, GYMS, SF[0], SF[1], False, DISTANCES)
    assert week["outro"] == (
        "Your runs so far climb about 75 m on average. "
        "The easy loop here does that before the first kilometer."
    )


def test_outro_silent_when_terrain_is_unremarkable():
    terrain = dict(TERRAIN_FLAT, grade_class="rolling", grade_pct=3.5)
    week = training.week_for(PROFILE, terrain, GYMS, SF[0], SF[1], False, DISTANCES)
    assert week["outro"] == ""


def test_training_cmd_defaults_to_the_demo_fixture(monkeypatch):
    from click.testing import CliRunner

    import casita

    monkeypatch.delenv("CASITA_DB_PATH", raising=False)
    result = CliRunner().invoke(casita.cli, ["training"])
    assert result.exit_code == 0
    assert "steady_pace" in result.output


def test_route_url_loops_home_or_ends_at_the_last_stop():
    from casita.listing_page import _route_url

    walk = _route_url((37.77, -122.49), [(37.78, -122.48), (37.783, -122.459)],
                      "walking", loop=True)
    assert "origin=37.77000,-122.49000" in walk
    assert "destination=37.77000,-122.49000" in walk
    assert "waypoints=37.78000,-122.48000%7C37.78300,-122.45900" in walk
    assert "travelmode=walking" in walk

    drive = _route_url((37.906, -122.545), [(37.905, -122.548)], "driving", loop=False)
    assert "destination=37.90500,-122.54800" in drive
    assert "waypoints" not in drive
    assert "travelmode=driving" in drive

    gym = _route_url((37.77, -122.49), [(37.775, -122.485)], "walking", loop=False)
    assert "destination=37.77500,-122.48500" in gym
    assert "waypoints" not in gym
    assert "travelmode=walking" in gym


def test_mark_places_bolds_names_after_escaping():
    from casita.listing_page import _mark_places

    marked = _mark_places("Ends near Lover's Lane.", ["Lover's Lane"])
    assert marked.count('<span class="place">') == 1
    assert "Lover" in marked
    assert "<script" not in _mark_places("<script>bad</script>", [])


def test_build_profile_pace_bands_from_known_runs():
    runs = [
        {"pace_min_per_km": p, "distance_km": d, "climb_m": 10, "day_offset": o}
        for p, d, o in [(5.0, 5.0, 0), (5.5, 6.0, 2), (6.0, 5.5, 4), (6.5, 10.0, 6)]
    ]
    profile = training.build_profile(runs)
    assert profile["steady_pace"] == 5.75
    assert profile["easy_pace"] == 6.25
    assert profile["typical_km"] == 5.8
    assert profile["max_km"] == 10.0
    assert profile["runs_count"] == 4
    assert profile["weekly_km"] == 26.5
