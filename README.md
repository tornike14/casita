# Casita

[![Documentation](https://img.shields.io/badge/docs-casita-0b6e4f?style=for-the-badge)](https://matin.github.io/casita/)

Casita is a personal rental-search tool published as a public repo.

It started as a small script for a time-boxed San Francisco rental search with
two large dogs: scrape Zillow, Craigslist, Zumper, and Redfin; enrich the
listings; rank them; and render a static page that was easier to review than
four open browser tabs.

This is not a product or service. It is published as-is, under MIT, as a
personal-use codebase for an interview loop. The interesting part is what a
candidate chooses to improve.

## This fork: training from this door

Casita answers where two large dogs can live. This fork adds the household's
next question: what does my training life look like from this front door.

When I hunted my own rental in New Jersey I checked parks and gyms before I
checked the kitchen, because if running doesn't survive a move, neither do I.
Rental sites never answer that question. The brief said have fun, so I built
the feature I kept wishing they had. There's a selfish motive too: if this
goes well I'm this tool's next real user, searching these exact listings. I
built the part I'd need the week I land.

Every listing with coordinates gets a terrain read, plus the nearest gym
with a walk time and a three-run week. The plans come from my real running history:
Strava GPX exports parsed into pace bands, typical distances and climb
tolerance. Composition is deterministic Python over the fixture. No LLM
writes the plans.

One listing's section, verbatim from the demo:

<img width="1796" height="806" alt="image" src="https://github.com/user-attachments/assets/c7f54a88-5c91-4394-b73f-749eca855456" />


Each run links a Google Maps walking route from the door through its stops
and back. Marin listings get drive-to-trailhead phrasing instead. The demo
below renders all of it; click into any listing.

The easy day is one mile out and back everywhere. Smallest run that still
counts.

### Point it at your own running life

Export your activities from Strava (the per-activity GPX export works as is),
drop them in a folder and run:

```bash
uv run casita training --import path/to/gpx
uv run casita demo
```

The import writes the same fixture the demo renders, so those two commands
are the whole flow. Stats are computed from your full tracks first. What gets stored is
sanitized: every point within the privacy radius of any run start in the
batch is dropped (default 250 m, `--privacy-radius` to change it). Heart
rate is stripped and dates become day offsets. The database never contains
anyone's doorstep.

### What I didn't build, on purpose

Ranking is untouched; a test proves ordering is identical with the training
tables populated and emptied. No runnability score, no preferences layer, no
Strava OAuth, no gym prices. The demo stays keyless.

### Reading the rest of it

I kept reading after shipping, mostly the ranking and scraping paths.

rank.py scores laundry and parking by matching exact strings, but those
fields are free text. The parking check looks for the phrase "no parking",
so a listing that says "no on-site parking" misses the exclusion and picks
up the bonus anyway. A listing that writes "w/d in unit" instead of
"in-unit" gets no laundry credit at all. Both go away if the fields are
normalized at extraction time.

zillow.py guards against records without a zpid, but the line above the
guard falls back to Zillow's map id, which for building pages is a
coordinate string. Buildings come through as listings with no price and no
beds. The demo has 27 of them and six sit in the ranker's top 20. Dropping
the fallback keeps them out.

When a listing has no coordinates, dedup.py falls back to comparing
addresses. Zillow's "(undisclosed Address)" placeholder gets compared like
a real address, so unrelated listings can look like the same property. Two
in the fixture are only kept apart by the price check. The placeholder
should be treated as a missing address.

None of this got touched, on purpose. Four hours buys one finished thing or
three half ones. A training week that works end to end says more about how
I'd work than three careful patches would. This is where I'd start on day
one.

### Three things that went wrong first

The privacy mask had a hole. Each file masked around its own start, but one
run starts at a football field and finishes past my front door, so the
pass-by survived. A verifier that checks sanitized output against every raw
start caught a point 3 m from a doorstep. The mask covers the union of all
starts in the batch. That near-miss is a test now.

The first version of the grade formula called most of SF steep, including
the Sunset, which is famously flat. Taking the steepest compass direction
always finds a hill in this city. A plane fit through all nine elevation
samples gave believable numbers: Richmond avenues about 1%, Sausalito bluffs
20% and up.

The repo's own leak validator rejected my terrain data once: a park name
from OSM contained a street it protects. The fetch script now runs every OSM
name through the validator's patterns before anything enters the fixture.
Upstream's guardrails held against data they never knew about.

### What I'd do next

An eval harness for the composer: render the section for every fixture
listing, screenshot-diff it and assert each number in the prose against the
database it came from. Then a per-room view of the 2bd+ listings: if this
move happens I'll be splitting rent. Casita should know that about me the
way it knows my long-run distance.

## Demo

The demo is credentials-free and uses a sanitized SQLite fixture with cached
route times and precomputed LLM enrichment.

```bash
uv sync
uv run playwright install chromium
uv run casita demo
```

Then open <http://127.0.0.1:8765/>.

The demo does not scrape, call Vertex, deploy to Firebase, read GCS, or call the
Google Maps Routes API. It does use Playwright's local Chromium browser to
render Open Graph preview images from listing photos and facts. Live `search` /
`enrich` / `publish` paths still exist for private use and are controlled by
environment variables; see `.env.example`.

## What It Does

- Scrapes active rental listings from Zillow, Craigslist, Zumper, and Redfin.
- Normalizes listing facts into SQLite.
- Classifies dog policy and enriches details from listing pages.
- Uses Gemini for fact extraction, photo review, share blurbs, and ranking.
- Computes walking and driving times to curated SF / Marin anchors.
- Renders a static, mobile-friendly site with index and detail pages.
- Records votes and passes so future ranking can learn from reviewer feedback.

The domain assumptions are intentionally personal: large dogs, San Francisco
walkability, Marin driving context, trails, beaches, and good bakeries nearby.
That is the point of a personal tool.

## Docs

The [documentation site](https://matin.github.io/casita/) explains the systems
without turning them into assigned tasks. To run it locally instead:

```bash
uv run zensical serve
```

Start at `docs/index.md`, or run `uv run zensical build` to generate the site.

## Checks

```bash
make check
```

This compiles the Python modules, runs the pytest suite, runs the public leak
validator, builds the docs, builds the Python package artifacts, and checks
that the CLI imports.

## Contributing

Read `CONTRIBUTING.md`. The short version: fork the repo, pick something you
think makes Casita better, and explain why you chose it.
