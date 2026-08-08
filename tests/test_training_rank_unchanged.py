"""The training feature reads listings and never writes back: ranking
with the training tables populated must equal ranking with them empty."""
import shutil
import sqlite3

import casita
from casita import storage
from casita.rank import rank

TRAINING_TABLES = ("listing_terrain", "training_gyms", "training_runs", "training_profile")


def _rank_order(db_path, monkeypatch) -> list[str]:
    monkeypatch.setenv("CASITA_DB_PATH", str(db_path))
    with storage.connect() as conn:
        status_map = {
            r[0]: r[1]
            for r in conn.execute("SELECT listing_key, status FROM listing_status")
        }
        listings = rank(
            storage.active_listings(conn),
            status_map=status_map,
            vote_scores=casita._vote_scores(conn),
        )
    return [L.key for L in listings]


def test_rank_order_identical_with_and_without_training_data(tmp_path, monkeypatch):
    with_training = tmp_path / "with.sqlite"
    without_training = tmp_path / "without.sqlite"
    shutil.copy2(casita.DEMO_FIXTURE, with_training)
    shutil.copy2(casita.DEMO_FIXTURE, without_training)

    conn = sqlite3.connect(without_training)
    for table in TRAINING_TABLES:
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    conn.close()

    populated = _rank_order(with_training, monkeypatch)
    emptied = _rank_order(without_training, monkeypatch)
    assert len(populated) > 100
    assert populated == emptied
