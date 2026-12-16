"""Build the synthetic mock-IO fixtures for the test cases that run with `mock_io: true`.

    pixi run --manifest-path ecoscope-workflows-livestock-grazing-intensity-workflow/pixi.toml -e default \
        python dev/fixtures/build_mock_fixtures.py

Writes, into dev/mock-io/, what the two EarthRanger tasks would load:

- get-features-by-type.example-return.parquet: the grazing blocks and zones (get_features_by_type),
  built with that task's own row builder, so the columns are the real ones.
- get-events.example-return.parquet: livestock block movement reports (get_events), with the columns
  get_events returns for the workflow's event_columns.
- create-ee-raster-series.example-return.json: the vegetation imagery for the animated map
  (create_ee_raster_series, "Vegetation (NDVI, MODIS 16-day)"): an NDVI-like field that greens up with
  the long rains and browns off in each block while a herd grazes it, recovering as it rests.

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
  target. One move is reported twice on the same day, and one is split between two reports on the
  same day, each taking part of the herd to a different block.
- River Zone (R1-R6): about 260 head, stays of 4-9 days, so blocks come back into use too soon.
  One move goes to R9, a block with no feature, and in one the herd keeps a block it is in and
  takes up another.
- South Zone (S1-S6): about 120 head, cut to about 90 at the start of May. One move reports a FROM
  block that isn't where the herd was.

About one move in eight takes two neighbouring blocks at once. The last move in each zone is still
open at the end. Everything is generated (seeded, so a re-run writes the same files): no EarthRanger or
Earth Engine data. dev/pytest-cli.sh points the three tasks at these files for every mock_io case.
Re-run this script rather than editing the files.
"""

from __future__ import annotations

import base64
import io
import json
import math
import random
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import geopandas as gpd
import numpy as np
from ecoscope_workflows_ext_distance_sample_counts.tasks.io._features import _features_to_gdf
from PIL import Image, ImageDraw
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
NDVI_PALETTE = ["#A0522D", "#C4A882", "#D4CC6A", "#8FBC6B", "#5A8C4A", "#2E5E2E"]  # the NDVI preset's
LO, HI = 0.1, 0.8  # colour range of the vegetation frames, as NDVI
FRAME_PX = 256  # width of each vegetation frame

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


def build_events(all_blocks: dict[str, dict]) -> tuple[gpd.GeoDataFrame, list[tuple]]:
    """The movement reports, and the stays behind them: (block, start, end, head count) for each block a
    herd was in, which the vegetation fixture uses."""
    rng = random.Random(SEED)
    rows, stays = [], []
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
            if key == "river" and moves == 5:  # the herd keeps one of its blocks and takes up a rested one
                to = [current[-1], first]
            split = key == "north" and moves == 4  # part of the herd to one block, the rest to another
            if split and len(to) == 1:
                to.append(_neighbour(first, blocks))
            if key == "south" and moves == 9:  # a FROM that isn't where the herd was
                frm = [b for b in blocks if b not in current and b not in to][:1]
            reported_to = ["R9"] if key == "river" and moves == 12 else to
            serial += 1
            if split:
                # Each report carries the head count of its part of the herd (counts on one day add up).
                rows.append(_report(rng, serial, when, zone, key, frm, to[:1], count // 2, blocks))
                serial += 1
                later = when + timedelta(minutes=30)
                rows.append(_report(rng, serial, later, zone, key, frm, to[1:], count - count // 2, blocks))
            else:
                rows.append(_report(rng, serial, when, zone, key, frm, reported_to, count, blocks))
            if key == "north" and moves == 7:  # the same move reported twice the same morning
                serial += 1
                rows.append(_report(rng, serial, when + timedelta(minutes=40), zone, key, frm, to, count, blocks))
            stay = timedelta(days=rng.randint(shortest, longest), hours=rng.randint(-2, 3))
            stays += [(b, when, when + stay, count) for b in to]
            for b in current:
                last_used[b] = when
            current = to
            when += stay
    events = gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)
    return events.sort_values("time").reset_index(drop=True), stays


def _mercator_y(lat):
    s = math.sin(math.radians(lat))
    return 0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)


def _palette(values):
    """values in [0, 1] -> RGB, linearly between the palette's colours (as Earth Engine colours them)."""
    rgb = np.array([[int(c[i : i + 2], 16) for i in (1, 3, 5)] for c in NDVI_PALETTE], dtype=float)
    pos = np.clip(values, 0, 1) * (len(rgb) - 1)
    lo = np.floor(pos).astype(int)
    hi = np.minimum(lo + 1, len(rgb) - 1)
    t = (pos - lo)[..., None]
    return rgb[lo] * (1 - t) + rgb[hi] * t


def _png_uri(rgba) -> str:
    buf = io.BytesIO()
    Image.fromarray(rgba, "RGBA").save(buf, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def build_vegetation(features: gpd.GeoDataFrame, all_blocks: dict[str, dict], stays: list[tuple]) -> dict:
    """What create_ee_raster_series makes for "Vegetation (NDVI, MODIS 16-day)": one frame per 16 days from
    February to June, coloured with the preset's palette and transparent outside the zones, with its legend.

    An NDVI-like field: dry-season brown greening up with the long rains (April and May), a little texture,
    and in each block a drop while a herd grazes it (deeper the more cattle and the longer the stay) that
    recovers over the next 40 days of rest. So the blocks being grazed brown off and rested ones green up.
    """
    rng = np.random.default_rng(SEED)
    west, south, east, north = (float(v) for v in features.total_bounds)
    span_x, span_y = east - west, abs(_mercator_y(south) - _mercator_y(north)) * 360
    w, h = FRAME_PX, max(1, round(FRAME_PX * span_y / span_x))
    xs = west + (np.arange(w) + 0.5) / w * (east - west)
    ys_merc = _mercator_y(north) + (np.arange(h) + 0.5) / h * (_mercator_y(south) - _mercator_y(north))
    ys = np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * ys_merc))))
    lon, lat = np.meshgrid(xs, ys)

    def to_px(x, y):
        return (
            (x - west) / (east - west) * w,
            (_mercator_y(y) - _mercator_y(north)) / (_mercator_y(south) - _mercator_y(north)) * h,
        )

    def mask(geom) -> np.ndarray:
        img = Image.new("L", (w, h), 0)
        ImageDraw.Draw(img).polygon([to_px(x, y) for x, y in geom.exterior.coords], fill=255)
        return np.asarray(img) > 0

    blocks = {name: geom for zone in all_blocks.values() for name, geom in zone.items()}
    block_masks = {name: mask(geom) for name, geom in blocks.items()}
    inside = np.any(np.stack([mask(g) for g in features.geometry]), axis=0)
    texture = rng.normal(0, 0.02, size=lon.shape) + 0.04 * np.sin(lon * 900) * np.cos(lat * 700)

    frames = []
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    while start < datetime(2026, 7, 1, tzinfo=timezone.utc):
        end = start + timedelta(days=16)
        mid = start + timedelta(days=8)
        # Long rains: green-up from late March, peaking in early May.
        days = (mid - datetime(2026, 5, 5, tzinfo=timezone.utc)).days
        ndvi = 0.30 + 0.30 * math.exp(-((days / 30) ** 2)) + texture
        for name, m in block_masks.items():
            drop = 0.0
            for block, s, e, count in stays:
                if block != name or s > mid:
                    continue
                grazed = (min(e, mid) - s).days
                rested = max((mid - e).days, 0)
                drop += min(0.25, count / 900 * grazed / 10) * max(0.0, 1 - rested / 40)
            ndvi = np.where(m, ndvi - min(drop, 0.3), ndvi)
        rgb = _palette((np.clip(ndvi, LO, HI) - LO) / (HI - LO))
        rgba = np.dstack([rgb.astype(np.uint8), np.where(inside, 255, 0).astype(np.uint8)])
        frames.append({"image": _png_uri(rgba), "start": start.isoformat(), "end": end.isoformat()})
        start = end

    marks = [LO + (HI - LO) * i / 4 for i in range(5)]
    legend_rgb = _palette(np.array([(m - LO) / (HI - LO) for m in marks]))
    legend = {
        "title": "NDVI (synthetic)",
        "values": [
            {"label": f"{m:.2f}", "color": "#" + "".join(f"{int(round(c)):02x}" for c in rgb)}
            for m, rgb in zip(marks, legend_rgb)
        ],
    }
    return {
        "frames": frames,
        "bounds": [west, south, east, north],
        "opacity": 0.8,
        "cross_fade": 0.3,
        "drape": True,
        "legend": legend,
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    features, all_blocks = build_features()
    events, stays = build_events(all_blocks)
    vegetation = build_vegetation(features, all_blocks, stays)
    features.to_parquet(OUT / "get-features-by-type.example-return.parquet")
    events.to_parquet(OUT / "get-events.example-return.parquet")
    (OUT / "create-ee-raster-series.example-return.json").write_text(json.dumps(vegetation) + "\n")
    print(f"{len(features)} features ({(features['feature_type'] == 'Grazing blocks').sum()} blocks)")
    print(f"{len(events)} movement reports, {events['time'].min()} to {events['time'].max()}")
    for zone, group in events.groupby(events["event_details"].map(lambda d: d["communityzone"])):
        print(f"  {zone}: {len(group)} reports")
    print(f"{len(vegetation['frames'])} vegetation frames over {[round(v, 3) for v in vegetation['bounds']]}")


if __name__ == "__main__":
    main()
