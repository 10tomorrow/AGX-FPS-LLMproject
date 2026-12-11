"""Route selection on the nav graph supplied in the AGX observation."""
from collections import OrderedDict, defaultdict
from heapq import heappop, heappush
import math


# Public landmark hints. Each hint is snapped to the actual match's nav graph.
# A pair names the direct approach and a separate or central approach.
LAYOUT = {
    "dust2": {
        "a_main": ("LONG A", (131, 140)), "a_alt": ("CATWALK", (137, 104)),
        "b_main": ("TUNNELS", (127, 57)), "b_alt": ("MID", (131, 89)),
        "mid": ("MID", (131, 89)), "a_def": ("CATWALK", (137, 104)),
        "b_def": ("TUNNELS", (127, 57)), "cut": ("CATWALK", (137, 104)),
    },
    "mirage": {
        "a_main": ("A RAMP", (62, 96)), "a_alt": ("PALACE", (78, 80)),
        "b_main": ("WINDOW", (101, 66)), "b_alt": ("MID", (88, 95)),
        "mid": ("CONNECTOR", (86, 58)), "a_def": ("A RAMP", (62, 96)),
        "b_def": ("WINDOW", (101, 66)), "cut": ("CONNECTOR", (86, 58)),
    },
    "borgo": {
        "a_main": ("kiln_entry", (110, 78, 2.4)), "a_alt": ("kiln_hall_n", (86, 88, 2.4)),
        "b_main": ("mill_yard", (8, 76, 0)), "b_alt": ("service_yard", (42, 76, 0)),
        "mid": ("mid", (62, 56, 1.2)), "a_def": ("pump_gate", (110, 104, 0)),
        "b_def": ("logistics_w", (32, 104, 0)), "cut": ("retake_s", (72, 76, 1.2)),
    },
    "molo": {
        "a_main": ("quay_front", (50, 86, 1.2)), "a_alt": ("customs_w", (54, 74, 1.2)),
        "b_main": ("warehouse_s", (110, 18, 0)), "b_alt": ("forklift_door", (94, 44, 0)),
        "mid": ("customs", (80, 54, 0)), "a_def": ("quay_gate", (94, 90, 1.2)),
        "b_def": ("office_door", (110, 76, 0)), "cut": ("customs_n", (80, 74, 1.2)),
    },
    "nevaio": {
        "a_main": ("observation", (96, 90, 2.4)), "a_alt": ("clean_e", (112, 66, 2.4)),
        "b_main": ("ice_s", (28, 26, 0)), "b_alt": ("drill_entry", (52, 34, 0)),
        "mid": ("clean_s", (80, 66, 1.2)), "a_def": ("equipment_n", (118, 90, 2.4)),
        "b_def": ("rear_door", (52, 22, 0)), "cut": ("maintenance", (64, 52, 1.2)),
    },
}
BUCKET = 6
UP_EDGES = {"jump", "climb", "vault"}


def xyz(value):
    if isinstance(value, dict):
        if "x" in value:
            value = (value.get("x"), value.get("y"), value.get("z"))
        else:
            value = value.get("position") or value.get("center") or value.get("xyz")
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        x, y = value[:2]
        z = value[2] if len(value) >= 3 else None
        if all(type(n) in (float, int) and math.isfinite(n) for n in (x, y)):
            if z is None or (type(z) in (float, int) and math.isfinite(z)):
                return (x, y, z)
    return None


def wrap(value):
    return (value + math.pi) % (math.tau) - math.pi


def clamp(value):
    return max(-1., min(1., value))


def xy_distance(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def position(me):
    return me["x"], me["y"], me["z"]


def normal_zone(value):
    if isinstance(value, dict):
        value = value.get("id", value.get("name"))
    return value.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(value, str) else ""


class Board:
    def __init__(self):
        self.nodes = []
        self.edges = []
        self.buckets = defaultdict(list)
        self.sites = {}
        self.hints = {}
        self.zones = {}
        self.paths = OrderedDict()

    def load(self, raw, map_id):
        nav = raw.get("nav") or {}
        ids = {}
        for row in nav.get("nodes") or ():
            point = xyz(row.get("position"))
            if point is None or point[2] is None or row.get("id") is None:
                continue
            node = len(self.nodes)
            ids[row["id"]] = node
            self.nodes.append(point)
            self.edges.append([])
            self.buckets[self.bucket(point)].append(node)
        for edge in nav.get("edges") or ():
            a, b = ids.get(edge.get("from")), ids.get(edge.get("to"))
            kind = edge.get("kind", "walk")
            if a is None or b is None or a == b or kind == "ladder":
                continue
            length = max(0.1, math.dist(self.nodes[a], self.nodes[b]))
            cost = length + (1.7 if kind in UP_EDGES else .2 if kind == "drop" else 0.)
            self.edges[a].append((b, cost, kind))
            if kind in ("walk", "ramp", "stairs", "source-adjacency", "crouch") and not edge.get("one_way"):
                self.edges[b].append((a, cost, kind))
        rows = raw.get("sites") or raw.get("bombsites") or ()
        if isinstance(rows, dict):
            rows = [dict(row, id=key) for key, row in rows.items() if isinstance(row, dict)]
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            site = str(row.get("id", row.get("name", "A" if index == 0 else "B"))).upper()
            site = {"SITE_A": "A", "SITE_B": "B", "BOMBSITE_A": "A", "BOMBSITE_B": "B"}.get(site, site)
            center = xyz(row.get("center") or row.get("position"))
            radius = row.get("radius", row.get("radius_m", 4.))
            if site in ("A", "B") and center and center[2] is not None and type(radius) in (float, int):
                self.sites[site] = (center, radius)
        raw_marks = raw.get("route_landmarks") or {}
        marks = {normal_zone(k): p for k, value in raw_marks.items()
                 if (p := xyz(value)) is not None} if isinstance(raw_marks, dict) else {}
        layout = LAYOUT.get(str(map_id).split("-")[0], {})
        for key, (label, fallback) in layout.items():
            zone = normal_zone(label)
            self.hints[key] = marks.get(zone, fallback + (None,) if len(fallback) == 2 else fallback)
            if key.startswith("a_") or key.startswith("b_"):
                self.zones.setdefault(zone, key[0].upper())
        for key in self.sites:
            self.zones[key.lower()] = key
            self.zones["site_" + key.lower()] = key
            self.zones["bombsite_" + key.lower()] = key
        for key, point in marks.items():
            site = self.site_at(point, padding=5.)
            if site is not None:
                self.zones[key] = site

    def site_name(self, value):
        return self.zones.get(normal_zone(value))

    def site_at(self, point, padding=0.):
        for site, (center, radius) in self.sites.items():
            if xy_distance(center, point) < radius + padding and (
                    point[2] is None or abs(center[2] - point[2]) < 2.6):
                return site
        return None

    @staticmethod
    def bucket(point):
        return math.floor(point[0] / BUCKET), math.floor(point[1] / BUCKET)

    def closest(self, point, count=1, exclude=()):
        if not self.nodes or point is None:
            return []
        x, y = self.bucket(point)
        candidates = []
        for ring in range(3):
            for i in range(x - ring, x + ring + 1):
                for j in range(y - ring, y + ring + 1):
                    if max(abs(i - x), abs(j - y)) == ring:
                        candidates.extend(self.buckets.get((i, j), ()))
            if ring >= 1 and len(candidates) >= max(count, 5):
                break
        if len(candidates) < count and len(self.nodes) <= 256:
            candidates = range(len(self.nodes))
        if not candidates:
            return []
        px, py, pz = point
        def cost(node):
            nx, ny, nz = self.nodes[node]
            level = 0. if pz is None else (nz - pz) ** 2 * 3.
            return (nx - px) ** 2 + (ny - py) ** 2 + level
        return sorted((n for n in candidates if n not in exclude), key=cost)[:count]

    def route(self, start, end):
        """Return graph node and incoming-edge pairs, excluding the start node."""
        if start == end:
            return ()
        key = (start, end)
        if key in self.paths:
            self.paths.move_to_end(key)
            return self.paths[key]
        nodes, edges = self.nodes, self.edges
        goal = nodes[end]
        queue, costs, prev = [(math.dist(nodes[start], goal), 0., start)], {start: 0.}, {}
        result = None
        expanded = 0
        while queue and expanded < 2200:
            _, cost, node = heappop(queue)
            if cost != costs[node]:
                continue
            if node == end:
                path = []
                while node != start:
                    parent, kind = prev[node]
                    path.append((node, kind))
                    node = parent
                result = tuple(reversed(path))
                break
            expanded += 1
            for other, weight, kind in edges[node]:
                new = cost + weight
                if new < costs.get(other, math.inf):
                    costs[other] = new
                    prev[other] = node, kind
                    heappush(queue, (new + math.dist(nodes[other], goal), new, other))
        self.paths[key] = result
        if len(self.paths) > 64:
            self.paths.popitem(last=False)
        return result

    def target(self, key, site=None):
        if key == "site":
            entry = self.sites.get(site)
            return entry[0] if entry else None
        point = self.hints.get(key)
        if point is None and site:
            return self.target("site", site)
        return point

    def guard(self, site, index):
        center = self.target("site", site)
        if center is None:
            return None
        def_hint = self.target(site.lower() + "_def", site)
        if index == 0 and def_hint and xy_distance(center, def_hint) <= 36:
            return def_hint
        approach = self.target(site.lower() + "_main", site)
        dx, dy = center[0] - approach[0], center[1] - approach[1]
        length = max(1., math.hypot(dx, dy))
        flank = -1 if index % 2 else 1
        return center[0] + flank * 3.2 * dy / length, center[1] - flank * 3.2 * dx / length, center[2]


class Travel:
    def __init__(self, board):
        self.board = board
        self.key = None
        self.steps = ()
        self.index = 0
        self.end = None
        self.next_plan = 0
        self.anchor = None
        self.last_progress = 0
        self.failed = 0
        self.recover_until = 0
        self.escape_angle = 0.

    def _plan(self, pos, target):
        board = self.board
        sources = board.closest(pos, 2)
        ends = board.closest(target, 3)
        if not sources or not ends:
            return None, ()
        # Use a near source on the correct floor. Alternative sources are
        # considered only when they are locally reachable from the player.
        for start in sources:
            if abs(board.nodes[start][2] - pos[2]) > 3.5:
                continue
            if math.dist(board.nodes[start], pos) > math.dist(board.nodes[sources[0]], pos) + 2.:
                continue
            for end in ends:
                route = board.route(start, end)
                if route is None:
                    continue
                if math.dist(board.nodes[start], pos) > 1.8 and (
                        not route or xy_distance(pos, board.nodes[route[0][0]]) > 5.):
                    route = ((start, "walk"),) + route
                return end, route
        return None, ()

    def move(self, o, action, key, target, *, direct=False, quick=False, look=None, fallback=None):
        if target is None:
            return action
        me, tick = o["me"], o["match_tick"]
        pos = position(me)
        if key != self.key:
            self.key, self.end, self.index = key, None, 0
            self.next_plan = self.recover_until = 0
            self.anchor = None
            self.failed = 0
        if tick < self.recover_until:
            return self._drive(o, action, self.escape_angle, .65, False,
                               jump=bool(me.get("grounded") and tick % 24 == 0))

        allowance = 1.15 if direct else 1.6
        if direct and target[2] is not None and math.dist(pos, target) < allowance:
            self.anchor = None
            return face(me, action, look)
        if self.end is None and tick >= self.next_plan:
            self.end, self.steps = self._plan(pos, target)
            if self.end is None and fallback is not None and fallback != target:
                self.end, self.steps = self._plan(pos, fallback)
            self.index = 0
            self.next_plan = tick + 90
        if self.end is None:
            if direct and target[2] is not None and math.dist(pos, target) < 3.2:
                return self._toward(o, action, target, False)
            return face(me, action, look)
        while self.index < len(self.steps):
            node, kind = self.steps[self.index]
            point = self.board.nodes[node]
            height = abs(pos[2] - point[2])
            if xy_distance(pos, point) > 1.35 or height > (1.1 if kind in UP_EDGES else 1.75):
                break
            self.index += 1
        if self.index < len(self.steps):
            node, kind = self.steps[self.index]
            point = self.board.nodes[node]
        else:
            point, kind = self.board.nodes[self.end], "walk"
            if direct and target[2] is not None and math.dist(pos, target) < 4.:
                point = target
            if math.dist(pos, point) < allowance or (
                    xy_distance(pos, point) < .7 and abs(pos[2] - point[2]) < 1.7):
                self.anchor = None
                return face(me, action, look)

        if self.anchor is None or xy_distance(pos, self.anchor) > .6:
            self.anchor, self.last_progress = pos, tick
        elif tick - self.last_progress > 72:
            self.failed += 1
            direction = 1 if (o["seat"] + self.failed) % 2 else -1
            self.escape_angle = me["yaw"] + direction * (1.3 + (self.failed % 3) * .35)
            self.recover_until = tick + 42 + 12 * (self.failed % 2)
            self.next_plan = self.recover_until
            self.end, self.anchor = None, None
            return self._drive(o, action, self.escape_angle, .65, False,
                               jump=bool(me.get("grounded")))
        jump = (me.get("grounded") and tick % 18 == 0 and xy_distance(pos, point) < 2.2
                and (kind in UP_EDGES or point[2] - pos[2] > .48))
        if kind == "crouch":
            action["crouch"] = True
            quick = False
        return self._toward(o, action, point, quick, bool(jump))

    def _toward(self, o, action, point, quick, jump=False):
        pos = position(o["me"])
        bearing = math.atan2(pos[1] - point[1], point[0] - pos[0])
        return self._drive(o, action, bearing, 1.0 if quick else .82, quick, jump)

    @staticmethod
    def _drive(o, action, bearing, speed, quick, jump=False):
        me = o["me"]
        error = wrap(bearing - me["yaw"])
        action.update(move_forward=speed * math.cos(error), move_right=-speed * math.sin(error),
                      yaw_rate=clamp(error / .15), pitch_rate=clamp(-me["pitch"] / .12),
                      walk=False, sprint=bool(quick and abs(error) < .35), jump=jump)
        return action


def face(me, action, point):
    if point:
        x, y, z = position(me)
        if xy_distance((x, y), point) > .5:
            yaw = math.atan2(y - point[1], point[0] - x)
            action["yaw_rate"] = clamp(wrap(yaw - me["yaw"]) / .17)
        action["pitch_rate"] = clamp(-me["pitch"] / .12)
    return action
