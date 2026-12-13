"""Measured routing congestion for a validated v16 board.

The report intentionally separates physical occupancy from heuristic pressure.
Pressure is useful for ranking and visual inspection; it is not a claim about a
fixed number of legal tracks in every board cell.
"""

from collections import defaultdict
from html import escape
from math import floor
from statistics import mean

from .tc_geometry import layout_footprint
from .tc_layout_quality import _net_geometries
from .tc_validation import layout_components


LEVELS = ("low", "elevated", "high", "critical")


def _bucket(point, origin, size):
    return ((point[0]-origin[0])//size, (point[1]-origin[1])//size)


def _level(pressure, overflow=False):
    if overflow or pressure >= .75:
        return "critical"
    if pressure >= .55:
        return "high"
    if pressure >= .3:
        return "elevated"
    return "low"


def _channel_rect(record):
    axis = int(record["axis"])
    low, high = int(record["low"]), int(record["high"])
    along_low, along_high = (int(value) for value in record["along"])
    if axis == 0:
        return low, along_low, high, along_high
    return along_low, low, along_high, high


def analyze_congestion(graph, board, *, demand=(), bucket_size=25, geometry=None):
    """Aggregate real wires, pins, crossings and channel demand into local buckets."""
    if bucket_size <= 0:
        raise ValueError("Congestion bucket size must be positive")
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    nets = _net_geometries(graph, board, geometry=geometry)

    points = []
    for shape in shapes:
        points.extend(shape.body)
        points.extend(shape.inputs)
        points.extend(shape.outputs)
    for net in nets.values():
        for a, b in net.edges:
            points.extend((a, b))
    if not points:
        return {
            "bucket_size": bucket_size,
            "bounds": None,
            "origin": None,
            "buckets": [],
            "hotspots": [],
            "level_counts": dict.fromkeys(LEVELS, 0),
            "max_pressure": 0.0,
            "mean_pressure": 0.0,
            "wire_edges": 0,
            "crossings": 0,
            "channel_overflow_count": 0,
            "unavailable": "no physical geometry",
        }

    min_x, min_y = min(x for x, _ in points), min(y for _, y in points)
    max_x, max_y = max(x for x, _ in points), max(y for _, y in points)
    origin = (floor(min_x/bucket_size)*bucket_size,
              floor(min_y/bucket_size)*bucket_size)
    high = _bucket((max_x, max_y), origin, bucket_size)
    records = {
        (x, y): {
            "horizontal": set(), "vertical": set(), "nets": set(),
            "wire_cells": set(), "body_cells": set(), "pin_cells": set(),
            "crossings": 0, "channels": {},
        }
        for x in range(high[0]+1) for y in range(high[1]+1)
    }
    horizontal_owners = defaultdict(set)
    vertical_owners = defaultdict(set)

    def record(point):
        return records[_bucket(point, origin, bucket_size)]

    for index, (component, shape) in enumerate(zip(components, shapes, strict=True)):
        vertical = component["kind"].startswith("cc_")
        for point in (*shape.inputs, *shape.outputs):
            item = record(point)
            item["pin_cells"].add(point)
            item["nets"].add(index if not vertical else -1)
        for point in shape.body:
            record(point)["body_cells"].add(point)

    for net in nets.values():
        for a, b in net.edges:
            item = record(a)
            key = tuple(sorted((a, b)))
            if a[1] == b[1]:
                item["horizontal"].add(key)
                horizontal_owners[a].add(net.net_id)
                horizontal_owners[b].add(net.net_id)
            elif a[0] == b[0]:
                item["vertical"].add(key)
                vertical_owners[a].add(net.net_id)
                vertical_owners[b].add(net.net_id)
            item["nets"].add(net.net_id)
            item["wire_cells"].update((a, b))

    for point in horizontal_owners.keys() & vertical_owners.keys():
        if any(one != two for one in horizontal_owners[point]
               for two in vertical_owners[point]):
            record(point)["crossings"] += 1

    overflow_channels = 0
    for channel in demand:
        x0, y0, x1, y1 = _channel_rect(channel)
        required = int(channel.get("required_capacity", 0))
        available = int(channel.get("available_capacity", 0))
        overflow = bool(channel.get("overflow"))
        overflow_channels += overflow
        ratio = required / max(1, available) if required else 0
        low = _bucket((x0, y0), origin, bucket_size)
        high_cell = _bucket((x1, y1), origin, bucket_size)
        for x in range(low[0], high_cell[0]+1):
            for y in range(low[1], high_cell[1]+1):
                if (x, y) not in records:
                    continue
                item = records[(x, y)]
                current = item["channels"].setdefault(channel["channel_id"], {
                    "required_capacity": 0, "available_capacity": 0,
                    "overflow": False, "cause": channel.get("cause", ""),
                })
                current["required_capacity"] = max(current["required_capacity"], required)
                current["available_capacity"] = max(current["available_capacity"], available)
                current["overflow"] |= overflow
                if ratio >= .75:
                    current["cause"] = channel.get("cause", "")

    buckets = []
    level_counts = dict.fromkeys(LEVELS, 0)
    for (x, y), item in sorted(records.items()):
        area = bucket_size*bucket_size
        body_count = len(item["body_cells"])
        wire_count = len(item["wire_cells"])
        pin_count = len(item["pin_cells"])
        free_area = max(1, area-body_count)
        wire_density = min(1.0, wire_count/free_area)
        pin_density = min(1.0, pin_count/free_area)
        horizontal = len(item["horizontal"])
        vertical = len(item["vertical"])
        crossing_ratio = min(1.0, item["crossings"]/max(1, min(horizontal, vertical)))
        channel_ratio = 0.0
        channel_overflow = False
        for channel in item["channels"].values():
            channel_overflow |= channel["overflow"]
            if channel["required_capacity"]:
                channel_ratio = max(
                    channel_ratio,
                    min(1.5, channel["required_capacity"] /
                        max(1, channel["available_capacity"])) / 1.5,
                )
        pressure = min(1.0, .45*wire_density + .15*pin_density +
                       .25*crossing_ratio + .15*channel_ratio)
        level = _level(pressure, channel_overflow)
        level_counts[level] += 1
        if not (body_count or wire_count or pin_count or item["crossings"] or
                item["channels"]):
            continue
        bucket_origin = (origin[0]+x*bucket_size, origin[1]+y*bucket_size)
        buckets.append({
            "x": bucket_origin[0], "y": bucket_origin[1],
            "size": bucket_size,
            "level": level,
            "pressure": pressure,
            "wire_density": wire_density,
            "pin_density": pin_density,
            "crossing_ratio": crossing_ratio,
            "channel_ratio": channel_ratio,
            "wire_cells": wire_count,
            "body_cells": body_count,
            "pin_cells": pin_count,
            "horizontal_edges": horizontal,
            "vertical_edges": vertical,
            "crossings": item["crossings"],
            "net_count": len({net for net in item["nets"] if net >= 0}),
            "channels": [
                {"channel_id": key, **value}
                for key, value in sorted(item["channels"].items())
            ],
        })

    hotspots = sorted(
        (item for item in buckets if item["pressure"] > 0 or item["crossings"]),
        key=lambda item: (
            -item["pressure"], -item["crossings"], -item["channel_ratio"],
            item["y"], item["x"],
        ),
    )[:16]
    return {
        "bucket_size": bucket_size,
        "bounds": (min_x, min_y, max_x, max_y),
        "origin": origin,
        "buckets": buckets,
        "hotspots": hotspots,
        "level_counts": level_counts,
        "max_pressure": max((item["pressure"] for item in buckets), default=0.0),
        "mean_pressure": mean(item["pressure"] for item in buckets) if buckets else 0.0,
        "hot_bucket_count": level_counts["high"]+level_counts["critical"],
        "wire_edges": sum(len(net.edges) for net in nets.values()),
        "wire_cells": sum(item["wire_cells"] for item in buckets),
        "crossings": sum(item["crossings"] for item in buckets),
        "channel_overflow_count": overflow_channels,
        "unavailable": {},
    }


def congestion_summary(report):
    """Compact comparison-safe fields; the full bucket map stays in diagnostics."""
    return {
        key: report.get(key) for key in (
            "bucket_size", "bounds", "max_pressure", "mean_pressure",
            "hot_bucket_count", "wire_edges", "wire_cells", "crossings",
            "channel_overflow_count", "level_counts",
        )
    } | {"hotspots": report.get("hotspots", [])[:8]}


def congestion_delta(before, after):
    fields = (
        "max_pressure", "mean_pressure", "hot_bucket_count",
        "wire_cells", "crossings", "channel_overflow_count",
    )
    return {key: after.get(key, 0)-before.get(key, 0) for key in fields}


def congestion_svg(report):
    """Render a deterministic heatmap for the physical bucket map."""
    bounds = report.get("bounds")
    size = report.get("bucket_size", 25)
    if not bounds:
        return '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="80">' \
               '<text x="12" y="28">No physical congestion geometry</text></svg>\n'
    x0, y0, x1, y1 = bounds
    scale = max(1, min(8, 800/max(1, max(x1-x0+1, y1-y0+1))))
    width = max(320, int((x1-x0+1)*scale+24))
    height = max(120, int((y1-y0+1)*scale+48))
    colors = {
        "low": "#51b77b", "elevated": "#e4c95b",
        "high": "#ed913d", "critical": "#e4524d",
    }
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        'viewBox="0 0 %d %d">' % (width, height),
        '<rect width="100%" height="100%" fill="#111820"/>',
        '<g font-family="monospace" fill="#e9eef5">',
        f'<text x="12" y="18" font-size="12">congestion · '
        f'max {report.get("max_pressure", 0):.3f} · hot {report.get("hot_bucket_count", 0)}</text>',
    ]
    for item in report.get("buckets", []):
        x = 12+(item["x"]-x0)*scale
        y = 34+(item["y"]-y0)*scale
        opacity = .18+.78*min(1, item["pressure"])
        tooltip = (
            f'pressure={item["pressure"]:.3f}; wire={item["wire_density"]:.3f}; '
            f'crossings={item["crossings"]}; channels='
            + ",".join(channel["channel_id"] for channel in item["channels"])
        )
        out.append(
            f'<rect x="{x:.2f}" y="{y:.2f}" width="{size*scale:.2f}" '
            f'height="{size*scale:.2f}" fill="{colors[item["level"]]}" '
            f'fill-opacity="{opacity:.3f}" stroke="#263341" stroke-width=".4">'
            f'<title>{escape(tooltip)}</title></rect>'
        )
    out.extend(("</g>", "</svg>", ""))
    return "\n".join(out)
