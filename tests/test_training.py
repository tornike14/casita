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
