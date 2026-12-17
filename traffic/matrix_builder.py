#!/usr/bin/env python3
"""Build VROOM custom matrices from TomTom live traffic and Vegagerðin road conditions.

Reads a VROOM problem (jobs/shipments/vehicles with [lon, lat] locations) and
writes the same problem with `matrices.<profile>` and matching location indices.

    python3 matrix_builder.py problem.json > problem_with_matrices.json

Travel times come from one TomTom Orbis route request per ordered pair of
locations. The time spent on road sections that Vegagerðin reports as slippery,
snowy etc. is multiplied by SLOWDOWN; a route using a closed section gets
CLOSED_DURATION.
"""
import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

TOMTOM_ROUTE = "https://api.tomtom.com/maps/orbis/routing/calculateRoute/{}:{}/json?apiVersion=2&traffic=live"
DATEX = "https://datex.vegagerdin.is/"
CONDITIONS_URL = DATEX + "situationpublication3_1/RoadConditionService/pullsnapshotdata"
SECTIONS_URL = DATEX + "predefinedlocationspublication3_1/PredefinedLocationsPublicationService/pullsnapshotdata"

# Travel-time multipliers per DATEX II condition type. These are first guesses,
# not measured values: tune them against real driving times.
SLOWDOWN = {
    "icyPatches": 1.1,
    "slippery": 1.25,
    "slushOnRoad": 1.25,
    "snow": 1.4,
    "snowfall": 1.2,
    "blowingSnow": 1.3,
    "blizzard": 1.5,
    "passableWithCare": 1.3,
    "hazardous": 1.5,
}
# Vegagerðin uses closedPermanentlyForTheWinter for "Ekki í þjónustu" (no winter
# service, condition unknown), also on city streets, so it is not treated as closed.
CLOSED = {"roadClosed"}
CLOSED_DURATION = 7 * 24 * 3600  # seconds; large enough that VROOM never picks the leg
CLOSED_MIN_M = 100  # a route must share this much with a closed section to count as closed
MATCH_M = 30  # a route point this close to a section is on that section
STEP_M = 25  # routes are sampled at this spacing
CELL_M = 1000


def to_isn93(lat, lon):
    """WGS84 degrees to ISN93 (EPSG:3057) metres, the projection of Vegagerðin's geometry."""
    a, f = 6378137.0, 1 / 298.257222101
    e = math.sqrt(f * (2 - f))

    def m(phi):
        return math.cos(phi) / math.sqrt(1 - (e * math.sin(phi)) ** 2)

    def t(phi):
        s = e * math.sin(phi)
        return math.tan(math.pi / 4 - phi / 2) / ((1 - s) / (1 + s)) ** (e / 2)

    p1, p2, p0 = math.radians(64.25), math.radians(65.75), math.radians(65)
    n = math.log(m(p1) / m(p2)) / math.log(t(p1) / t(p2))
    big_f = m(p1) / (n * t(p1) ** n)
    r = a * big_f * t(math.radians(lat)) ** n
    r0 = a * big_f * t(p0) ** n
    theta = n * math.radians(lon + 19)
    return 500000 + r * math.sin(theta), 500000 + r0 - r * math.cos(theta)


def parse_sections(xml):
    """Section id -> list of polylines, each a list of ISN93 (x, y)."""
    sections = {}
    for loc in ET.fromstring(xml).iter("{http://datex2.eu/schema/3/locationReferencing}predefinedLocationReference"):
        lines = []
        for pos in loc.iter("{http://datex2.eu/schema/3/locationReferencing}posList"):
            v = [float(s) for s in pos.text.split()]
            lines.append(list(zip(v[0::2], v[1::2])))
        if lines:
            sections[loc.get("id")] = lines
    return sections


def parse_conditions(xml):
    """Section id -> set of condition types (e.g. {"slippery"}) for affected sections."""
    conditions = {}
    for record in ET.fromstring(xml).iter("{http://datex2.eu/schema/3/situation}situationRecord"):
        ref = next((e for e in record.iter() if e.tag.endswith("}predefinedLocationReference")), None)
        if ref is None:
            continue
        # A record limited to some vehicles (e.g. roadClosed above an axle weight) is skipped.
        if any(e.tag.endswith("}forVehiclesWithCharacteristicsOf") for e in record):
            continue
        types = {e.text for e in record if e.tag.endswith("Type") and not e.tag.endswith("}commentType")}
        types &= SLOWDOWN.keys() | CLOSED
        if types:
            conditions.setdefault(ref.get("id"), set()).update(types)
    return conditions


def point_segment_distance(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    u = 0 if length2 == 0 else max(0, min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.hypot(p[0] - a[0] - u * dx, p[1] - a[1] - u * dy)


class SectionIndex:
    """Finds which affected section, if any, a point lies on."""

    def __init__(self, sections, conditions):
        self.cells = {}
        for section_id, types in conditions.items():
            for line in sections.get(section_id, []):
                for a, b in zip(line, line[1:]):
                    x0, x1 = sorted((a[0], b[0]))
                    y0, y1 = sorted((a[1], b[1]))
                    for cx in range(int((x0 - MATCH_M) // CELL_M), int((x1 + MATCH_M) // CELL_M) + 1):
                        for cy in range(int((y0 - MATCH_M) // CELL_M), int((y1 + MATCH_M) // CELL_M) + 1):
                            self.cells.setdefault((cx, cy), []).append((a, b, section_id, types))

    def at(self, p):
        """Section id -> condition types, for the affected sections at point p."""
        found = {}
        for a, b, section_id, types in self.cells.get((int(p[0] // CELL_M), int(p[1] // CELL_M)), []):
            if point_segment_distance(p, a, b) <= MATCH_M:
                found[section_id] = types
        return found


def adjust(seconds, points, index):
    """Travel time of a route after road conditions. `points` are (lat, lon).

    Returns (seconds, closed). Time is spread evenly over the route's length.
    """
    xy = [to_isn93(lat, lon) for lat, lon in points]
    total = extra = 0.0
    closed_m = {}  # per section: passing the junctions of several closed roads is not a closure
    for a, b in zip(xy, xy[1:]):
        steps = max(1, math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) / STEP_M))
        length = math.hypot(b[0] - a[0], b[1] - a[1]) / steps
        for k in range(steps):
            u = (k + 0.5) / steps
            found = index.at((a[0] + u * (b[0] - a[0]), a[1] + u * (b[1] - a[1])))
            total += length
            factors = [1.0]
            for section_id, types in found.items():
                if types & CLOSED:
                    closed_m[section_id] = closed_m.get(section_id, 0) + length
                factors += [SLOWDOWN[t] for t in types - CLOSED]
            extra += length * (max(factors) - 1)
    if max(closed_m.values(), default=0) >= CLOSED_MIN_M:
        return CLOSED_DURATION, True
    return round(seconds * (1 + extra / total)) if total else seconds, False


def http_get(url):
    request = urllib.request.Request(url)
    if "tomtom.com" in url and os.environ.get("TOMTOM_API_KEY"):
        request.add_header("TomTom-Api-Key", os.environ["TOMTOM_API_KEY"])
    for attempt in range(6):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code != 429 or attempt == 5:  # 429: TomTom's requests-per-second limit
                raise
            time.sleep(2**attempt)


def tomtom_route(origin, destination):
    """Fastest route with live traffic, or None if TomTom finds none (e.g. a live closure).

    Arguments are [lon, lat] as in VROOM.
    """
    url = TOMTOM_ROUTE.format(f"{origin[1]},{origin[0]}", f"{destination[1]},{destination[0]}")
    try:
        route = json.loads(http_get(url))["routes"][0]
    except urllib.error.HTTPError as error:
        if error.code == 400 and b"NO_ROUTE_FOUND" in error.read():
            return None
        raise
    points = [(p["latitude"], p["longitude"]) for leg in route["legs"] for p in leg["points"]]
    return route["summary"]["travelTimeInSeconds"], route["summary"]["lengthInMeters"], points


def index_locations(problem):
    """Give every location in the problem a matrix index. Returns the list of [lon, lat]."""
    locations = []

    def assign(obj, key, index_key):
        if key in obj:
            location = list(obj[key])
            if location not in locations:
                locations.append(location)
            obj[index_key] = locations.index(location)

    for job in problem.get("jobs", []):
        assign(job, "location", "location_index")
    for shipment in problem.get("shipments", []):
        assign(shipment["pickup"], "location", "location_index")
        assign(shipment["delivery"], "location", "location_index")
    for vehicle in problem.get("vehicles", []):
        assign(vehicle, "start", "start_index")
        assign(vehicle, "end", "end_index")
    return locations


def build(problem, profile="car", route=tomtom_route, index=None):
    """Add matrices to `problem` in place. Returns the (from, to) index pairs that are closed."""
    if index is None:
        index = SectionIndex(parse_sections(http_get(SECTIONS_URL)), parse_conditions(http_get(CONDITIONS_URL)))
    locations = index_locations(problem)
    n = len(locations)
    durations = [[0] * n for _ in range(n)]
    distances = [[0] * n for _ in range(n)]
    pairs = [(i, j) for i in range(n) for j in range(n) if i != j]
    with ThreadPoolExecutor(2) as pool:
        routes = pool.map(lambda pair: route(locations[pair[0]], locations[pair[1]]), pairs)
    closed = []
    for (i, j), found in zip(pairs, routes):
        if found is None:
            durations[i][j], is_closed = CLOSED_DURATION, True
        else:
            durations[i][j], is_closed = adjust(found[0], found[2], index)
            distances[i][j] = found[1]
        if is_closed:
            closed.append((i, j))
    problem.setdefault("matrices", {})[profile] = {"durations": durations, "distances": distances}
    return closed


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("problem", help="VROOM problem JSON file")
    parser.add_argument("--profile", default="car")
    args = parser.parse_args()
    with open(args.problem) as f:
        problem = json.load(f)
    for i, j in build(problem, args.profile):
        print(f"no open road from location {i} to {j}", file=sys.stderr)
    json.dump(problem, sys.stdout)


if __name__ == "__main__":
    main()
