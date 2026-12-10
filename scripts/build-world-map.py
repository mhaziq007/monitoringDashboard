#!/usr/bin/env python3
"""Build frontend/data/world-map.json, the country outlines the Security
page's map draws, from world-atlas's countries-110m.json (Natural Earth
1:110m, public domain; world-atlas is ISC-licensed, (c) Michael Bostock).

The outlines are projected here, once, with the Equal Earth projection, so
the page only draws SVG paths; frontend/js/world-map.js projects each
location's latitude and longitude with the same formula and constants. Each
country is keyed by its ISO 3166-1 alpha-2 code, which is what the IP
location databases give. Antarctica is left out.

Only needed if the outlines change. To run it:

    npm pack world-atlas@2 && tar xzf world-atlas-2.*.tgz
    pip install pycountry
    python3 scripts/build-world-map.py package/countries-110m.json
"""

import json
import math
import os
import sys

import pycountry

WIDTH = 1000                       # the SVG's viewBox width; its height follows
A1, A2, A3, A4 = 1.340264, -0.081106, 0.000893, 0.003796
M = math.sqrt(3) / 2

# Natural Earth names some places with no ISO numeric code, or with one that
# pycountry files differently.
EXTRA = {"-99": None}
NAMED = {"Kosovo": "XK", "N. Cyprus": "CY", "Somaliland": "SO"}


def equal_earth(lon: float, lat: float):
    """Raw Equal Earth (Šavrič, Patterson & Jenny, 2018); x, y in radians-ish units."""
    lam, phi = math.radians(lon), math.radians(lat)
    theta = math.asin(M * math.sin(phi))
    t2 = theta * theta
    t6 = t2 * t2 * t2
    x = lam * math.cos(theta) / (M * (A1 + 3 * A2 * t2 + t6 * (7 * A3 + 9 * A4 * t2)))
    y = theta * (A1 + A2 * t2 + t6 * (A3 + A4 * t2))
    return x, y


X_MAX = equal_earth(180, 0)[0]
Y_MAX = equal_earth(0, 90)[1]
SCALE = WIDTH / (2 * X_MAX)
HEIGHT = round(2 * Y_MAX * SCALE)


def to_svg(lon: float, lat: float):
    x, y = equal_earth(lon, lat)
    return (x + X_MAX) * SCALE, (Y_MAX - y) * SCALE


def outline() -> str:
    """The map's edge: the 180° meridian down the right, back up the left."""
    right = [to_svg(180, lat) for lat in range(90, -91, -2)]
    left = [to_svg(-180, lat) for lat in range(-90, 91, 2)]
    return "M" + "L".join(f"{x:.1f},{y:.1f}" for x, y in right + left) + "Z"


def decode_arcs(topology: dict):
    scale = topology["transform"]["scale"]
    translate = topology["transform"]["translate"]
    arcs = []
    for arc in topology["arcs"]:
        x = y = 0
        points = []
        for dx, dy in arc:
            x += dx
            y += dy
            points.append((x * scale[0] + translate[0], y * scale[1] + translate[1]))
        arcs.append(points)
    return arcs


def ring(arcs, indices):
    points = []
    for i in indices:
        arc = arcs[i] if i >= 0 else list(reversed(arcs[~i]))
        points.extend(arc if not points else arc[1:])
    return points


def unwrap(r):
    """Keep a ring's longitudes continuous where it crosses the 180° line
    (Fiji, the far east of Russia), then add a copy shifted a full turn so the
    part beyond the edge shows on the other side. The page clips both to the
    map's outline."""
    out, offset, last = [], 0.0, None
    for lon, lat in r:
        if last is not None and abs(lon + offset - last) > 180:
            offset += 360 if last > lon + offset else -360
        out.append((lon + offset, lat))
        last = lon + offset
    rings = [out]
    if max(p[0] for p in out) > 180:
        rings.append([(lon - 360, lat) for lon, lat in out])
    if min(p[0] for p in out) < -180:
        rings.append([(lon + 360, lat) for lon, lat in out])
    return rings


def path(rings) -> str:
    out = []
    for r in (piece for whole in rings for piece in unwrap(whole)):
        coords, last = [], None
        for lon, lat in r:
            x, y = to_svg(lon, lat)
            point = (round(x, 1), round(y, 1))
            if point != last:
                coords.append(point)
                last = point
        if len(coords) < 3:
            continue
        out.append("M" + "L".join(f"{x:g},{y:g}" for x, y in coords) + "Z")
    return "".join(out)


def alpha2(numeric, name):
    if name in NAMED:
        return NAMED[name]
    if numeric in EXTRA or numeric is None:
        return EXTRA.get(numeric)
    country = pycountry.countries.get(numeric=numeric)
    return country.alpha_2 if country else None


def main(source: str):
    with open(source) as f:
        topology = json.load(f)
    arcs = decode_arcs(topology)
    countries = {}
    for geometry in topology["objects"]["countries"]["geometries"]:
        name = geometry.get("properties", {}).get("name", "")
        code = alpha2(geometry.get("id"), name)
        if not code or code == "AQ":
            continue
        polygons = geometry["arcs"] if geometry["type"] == "MultiPolygon" else [geometry["arcs"]]
        d = path(ring(arcs, r) for polygon in polygons for r in polygon)
        if code in countries:            # e.g. N. Cyprus joins Cyprus
            countries[code]["d"] += d
        else:
            country = pycountry.countries.get(alpha_2=code)
            countries[code] = {"name": getattr(country, "common_name", None)
                               or (country.name if country else name), "d": d}
    out = {
        "source": "Natural Earth 1:110m via world-atlas 2 (ISC); Equal Earth projection",
        "width": WIDTH, "height": HEIGHT,
        "projection": {"x_max": X_MAX, "y_max": Y_MAX, "scale": SCALE},
        "outline": outline(),
        "countries": dict(sorted(countries.items())),
    }
    target = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend", "data", "world-map.json")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"{len(countries)} countries, {os.path.getsize(target) / 1024:.0f} KB -> {os.path.normpath(target)}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "countries-110m.json")
