import json

from casita import storage, terrain


def test_plane_grade_recovers_synthetic_slope():
    import math

    radius = 200
    slope = 0.10
    slope_bearing = 30
    samples = [
        (b, radius * slope * math.cos(math.radians(b - slope_bearing)))
        for b in range(0, 360, 45)
    ]
    assert abs(terrain.plane_grade(samples, radius) - 10.0) < 0.01


def test_plane_grade_flat_ground_reads_zero():
    samples = [(b, 0.0) for b in range(0, 360, 45)]
    assert terrain.plane_grade(samples, 200) == 0.0


def test_grade_class_maps_percent_to_expected_bands():
    assert terrain.grade_class(0.0) == "flat"
    assert terrain.grade_class(1.9) == "flat"
    assert terrain.grade_class(2.0) == "rolling"
    assert terrain.grade_class(4.9) == "rolling"
    assert terrain.grade_class(5.0) == "hilly"
    assert terrain.grade_class(8.9) == "hilly"
    assert terrain.grade_class(9.0) == "steep"
    assert terrain.grade_class(15.0) == "steep"


def test_terrain_roundtrip_returns_stored_row(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    profile = [[0, 12.0], [100, 15.5], [200, 18.0]]
    with storage.connect() as conn:
        conn.execute(
            "INSERT INTO listing_terrain (listing_key, elevation_m, grade_pct, grade_class, "
            "park_name, park_lat, park_lng, park_walk_min, profile_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("zillow:1", 12.0, 5.4, "hilly", "Duboce Park", 37.7695, -122.4338, 9,
             json.dumps(profile)),
        )
        row = terrain.terrain_for(conn, "zillow:1")
        assert row["grade_class"] == "hilly"
        assert row["park_name"] == "Duboce Park"
        assert terrain.profile_points(row) == [(0, 12.0), (100, 15.5), (200, 18.0)]


def test_terrain_for_unknown_listing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        assert terrain.terrain_for(conn, "zillow:nope") is None


def test_gyms_near_empty_area_returns_empty_list(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        assert terrain.gyms_near(conn, 37.77, -122.44) == []


def test_gyms_near_orders_by_walk_time_and_skips_far_gyms(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        gyms = [
            ("node/1", "Close Gym", 37.7710, -122.4410),
            ("node/2", "Closer Gym", 37.7702, -122.4402),
            ("node/3", "Far Gym", 37.9000, -122.6000),
        ]
        conn.executemany(
            "INSERT INTO training_gyms (osm_id, name, lat, lng) VALUES (?, ?, ?, ?)", gyms
        )
        near = terrain.gyms_near(conn, 37.7700, -122.4400)
        assert [g["name"] for g in near] == ["Closer Gym", "Close Gym"]
        assert near[0]["walk_min"] <= near[1]["walk_min"]


def test_gyms_near_dedupes_same_name_keeping_nearest(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "t.sqlite"))
    with storage.connect() as conn:
        conn.executemany(
            "INSERT INTO training_gyms (osm_id, name, lat, lng) VALUES (?, ?, ?, ?)",
            [
                ("node/1", "Twin Gym", 37.7702, -122.4402),
                ("way/2", "Twin Gym", 37.7750, -122.4450),
                ("node/3", "Other Gym", 37.7760, -122.4460),
            ],
        )
        near = terrain.gyms_near(conn, 37.7700, -122.4400)
        assert [g["name"] for g in near] == ["Twin Gym", "Other Gym"]
