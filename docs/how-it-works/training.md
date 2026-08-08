---
icon: lucide/footprints
---

# Training

Training lives in `src/casita/training.py` and `src/casita/terrain.py`.

Each listing page gets a "Training from this door" section: the block's
grade, the nearest park with an elevation strip of the walk to it, the
nearest gym or studio and a three-run week built from imported GPX. The
plans are deterministic Python over the fixture data. No LLM writes them,
so the same fixture always renders the same words.

The core pieces are:

- `import_folder` for GPX import, the privacy mask and the runner profile
- `week_for` for the easy day, standard run and long run
- `terrain_for` / `gyms_near` for the per-listing terrain and gym lookups
- `scripts/fetch_terrain.py` for the one-time terrain fetch

Terrain comes from two keyless APIs, fetched once per area box and committed
with the fixture: parks and gyms from OpenStreetMap, elevation samples from
Open-Meteo. Grades are a least-squares plane fit through nine samples around
each listing, because taking the steepest single direction calls most of SF
steep. The DEM behind the samples is 90 m resolution, so the prose hedges
with "about" and leans on the grade class rather than the decimal.

!!! warning "Privacy mask"

    `casita training --import` computes stats from the full tracks, then
    stores only sanitized copies: every point within the privacy radius of
    any run start in the batch is dropped (default 250 m), heart rate is
    stripped and dates become day offsets. Never commit raw GPX.

Ranking never reads the training tables. A test renders the ordering with
the tables populated and emptied, then asserts it is identical.

## Ways This Could Go Further

An eval harness could render the section for every fixture listing and
assert each number in the prose against the database it came from. A Strava
API import behind environment variables would follow the same live-path
convention the scrapers use. Neither touches how the runner profile is
built.
