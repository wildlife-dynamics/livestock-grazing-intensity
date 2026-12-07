"""Build the synthetic mock-IO fixtures for the test cases that run with `mock_io: true`.

    pixi run --manifest-path ecoscope-workflows-livestock-grazing-intensity-workflow/pixi.toml -e default \
        python dev/fixtures/build_mock_fixtures.py

Writes, into dev/mock-io/, what the two EarthRanger tasks would load:

- get-features-by-type.example-return.parquet: the grazing blocks and zones (get_features_by_type),
  built with that task's own row builder, so the columns are the real ones.
- get-events.example-return.parquet: livestock block movement reports (get_events), with the columns
  get_events returns for the workflow's event_columns.

The workflow loads events twice, once for block movements and once for cattle counts, and a mock run
gives both the same file. So every report here is a movement that also carries the herd's head count
(`count`): the movement steps read `communityzone` and the from/to blocks, the cattle count steps read
`communityzone` and `count`. A report with no blocks in it would end the herd's stay (that is what a
real movement to no block means), so there are no count-only reports.

Parquet hands lists inside a struct back as numpy arrays, which the movement steps don't read, so each
from/to field holds one block name, as a string. A move into two blocks at once puts the second one in
`to_block` (and a move out of two in `from`), fields real reports also use.

Three made-up zones in a made-up area (each a 3 x 2 grid of blocks of about 130 to 250 ha), one herd
per zone, from mid-February to late June 2026:

- North Zone (N1-N6): about 180 head, stays of 6-16 days, so most blocks rest close to the 60-day
  target. One move is reported twice on the same day.
- River Zone (R1-R6): about 260 head, stays of 4-9 days, so blocks come back into use too soon.
  One move goes to R9, a block with no feature.
- South Zone (S1-S6): about 120 head, cut to about 90 at the start of May. One move reports a FROM
  block that isn't where the herd was.

About one move in eight takes two neighbouring blocks at once. The last move in each zone is still
open at the end. Everything is generated (seeded, so a re-run writes the same files): no EarthRanger
data. dev/pytest-cli.sh points both tasks at these files for every mock_io case. Re-run this script
rather than editing the files.
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import geopandas as gpd
from ecoscope_workflows_ext_distance_sample_counts.tasks.io._features import _features_to_gdf
from shapely.geometry import Point, box, mapping

OUT = Path(__file__).resolve().parent.parent / "mock-io"
SEED = 20261207
EAT = timezone(timedelta(hours=3))
START = datetime(2026, 2, 15, 8, 0, tzinfo=EAT)
END = datetime(2026, 6, 25, tzinfo=EAT)
# A made-up area in the Kenyan Rift highlands: a place only, no data from there.
ORIGIN = (35.60, -1.42)  # longitude, latitude of the south-west corner
COLUMN_WIDTHS = [0.010, 0.013, 0.016]  # degrees; blocks get bigger from west to east
ROW_HEIGHT = 0.014
ZONE_GAP = 0.004

ZONES = [
    # name, field key, block prefix, head count, (shortest, longest) stay in days
    ("North Zone", "north", "N", 180, (6, 16)),
    ("River Zone", "river", "R", 260, (4, 9)),
    ("South Zone", "south", "S", 120, (6, 14)),
]
FEATURE_TYPES = {
    "t-zone": ({"id": "t-zone", "name": "Grazing Zone"}, {"id": "set-b", "name": "Boundaries"}),
    "t-block": ({"id": "t-block", "name": "Grazing blocks"}, {"id": "set-b", "name": "Boundaries"}),
}


def _zone_blocks(zone_index: int, prefix: str) -> tuple[dict, dict[str, box]]:
    """The zone's outline and its six blocks (a 3 x 2 grid), side by side from west to east."""
    x0 = ORIGIN[0] + zone_index * (sum(COLUMN_WIDTHS) + ZONE_GAP)
    y0 = ORIGIN[1]
    blocks = {}
    n = 1
    for row in range(2):
        x = x0
        for width in COLUMN_WIDTHS:
            blocks[f"{prefix}{n}"] = box(x, y0 + row * ROW_HEIGHT, x + width, y0 + (row + 1) * ROW_HEIGHT)
            x += width
            n += 1
    outline = box(x0, y0, x0 + sum(COLUMN_WIDTHS), y0 + 2 * ROW_HEIGHT)
    return outline, blocks


def _neighbour(name: str, blocks: dict) -> str:
    """A block sharing an edge with `name`."""
    touching = [b for b in blocks if b != name and blocks[b].touches(blocks[name])]
    return sorted(touching)[0]


def build_features() -> tuple[gpd.GeoDataFrame, dict[str, dict]]:
    features, all_blocks = [], {}
    for zi, (zone, _, prefix, _, _) in enumerate(ZONES):
        outline, blocks = _zone_blocks(zi, prefix)
        all_blocks[zone] = blocks
        features.append(
            {
                "type": "Feature",
                "id": f"zone-{zi}",
                "geometry": mapping(outline),
                "properties": {"feature_type": "t-zone", "title": zone, "attributes": {"source": "synthetic"}},
            }
        )
        for name, geom in blocks.items():
            features.append(
                {
                    "type": "Feature",
                    "id": f"block-{name.lower()}",
                    "geometry": mapping(geom),
                    "properties": {"feature_type": "t-block", "title": name, "attributes": {"source": "synthetic"}},
                }
            )
    gdf = _features_to_gdf({"type": "FeatureCollection", "features": features}, FEATURE_TYPES)
    return gdf, all_blocks


def _report(rng, serial, when, zone, key, frm, to, count, blocks):
    details = {"communityzone": zone, f"{key}_from": frm[0], f"{key}_to": to[0], "count": count}
    if len(frm) > 1:
        details["from"] = frm[1]
    if len(to) > 1:
        details["to_block"] = to[1]
    target = blocks.get(to[0])
    if target is not None:
        c = target.centroid
        point = Point(c.x + rng.uniform(-0.002, 0.002), c.y + rng.uniform(-0.002, 0.002))
    else:  # a block with no feature: the report's own position is somewhere in the zone
        point = list(blocks.values())[0].centroid
    return {
        "id": str(uuid.UUID(int=rng.getrandbits(128))),
        "time": when.astimezone(timezone.utc),
        "event_type": "livestock_block_movement",
        "event_category": "monitoring",
        "title": "Livestock Block Movement",
        "reported_by": {"id": f"herder-{key}", "name": f"{zone} herder", "subject_type": "person"},
        "created_at": (when + timedelta(minutes=rng.randint(5, 90))).astimezone(timezone.utc).isoformat(),
        "serial_number": serial,
        "is_collection": False,
        "event_details": details,
        "event_type_display": "Livestock Block Movement",
        "geometry": point,
    }


def build_events(all_blocks: dict[str, dict]) -> gpd.GeoDataFrame:
    rng = random.Random(SEED)
    rows = []
    serial = 1000
    for zone, key, prefix, herd, (shortest, longest) in ZONES:
        blocks = all_blocks[zone]
        last_used = {b: START - timedelta(days=90) for b in blocks}
        current = [f"{prefix}6"]  # where the herd was before the first report
        last_used[current[0]] = START
        when = START
        moves = 0
        while when < END:
            # Next: one of the two blocks rested longest, sometimes with a neighbour.
            rested = sorted((b for b in blocks if b not in current), key=lambda b: last_used[b])
            first = rng.choice(rested[:2])
            to = [first]
            if rng.random() < 0.125:
                to.append(_neighbour(first, blocks))
            count = herd if not (key == "south" and when >= datetime(2026, 5, 1, tzinfo=EAT)) else 90
            count += rng.randint(-12, 12)
            frm = list(current)
            moves += 1
            if key == "south" and moves == 9:  # a FROM that isn't where the herd was
                frm = [b for b in blocks if b not in current and b not in to][:1]
            reported_to = ["R9"] if key == "river" and moves == 12 else to
            serial += 1
            rows.append(_report(rng, serial, when, zone, key, frm, reported_to, count, blocks))
            if key == "north" and moves == 7:  # the same move reported twice the same morning
                serial += 1
                rows.append(_report(rng, serial, when + timedelta(minutes=40), zone, key, frm, to, count, blocks))
            stay = timedelta(days=rng.randint(shortest, longest), hours=rng.randint(-2, 3))
            for b in current:
                last_used[b] = when
            current = to
            when += stay
    events = gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)
    return events.sort_values("time").reset_index(drop=True)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    features, all_blocks = build_features()
    events = build_events(all_blocks)
    features.to_parquet(OUT / "get-features-by-type.example-return.parquet")
    events.to_parquet(OUT / "get-events.example-return.parquet")
    print(f"{len(features)} features ({(features['feature_type'] == 'Grazing blocks').sum()} blocks)")
    print(f"{len(events)} movement reports, {events['time'].min()} to {events['time'].max()}")
    for zone, group in events.groupby(events["event_details"].map(lambda d: d["communityzone"])):
        print(f"  {zone}: {len(group)} reports")


if __name__ == "__main__":
    main()
