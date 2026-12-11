"""Competition policy for AGX's rsi-fps-5.5 game."""
import gc
import hashlib
import math

from fps_economy import Economy, PRIMARY, RIFLES, item_counts, primary, score_pair, utilities, weapon_id
from fps_routes import Board, Travel, clamp, face, position, wrap, xy_distance, xyz

HZ = 60
SEMI_AUTO = {"pistol", "usp", "elite", "p250", "fiveseven", "deagle", "tec9",
             "nova", "mag7", "sawedoff", "awp", "ssg08"}
SCOPED = {"awp", "ssg08", "scar20", "sg553"}
PART_HEIGHT = {"head": 1.64, "chest": 1.18, "abdomen": .88}
# Numeric AGX signals. A check-in during buy identifies peers using this policy.
CHECK_IN = 10
EXECUTE = {"A": 1, "B": 2}
PRESSURE = {"A": 3, "B": 4}
PLANTED = {"A": 5, "B": 6}


def active_slot(me):
    slot = me.get("active_slot", 1)
    return slot if type(slot) is int and 0 <= slot < 3 else 1


def drawable(me):
    weapons = me.get("weapons") or ()
    for slot in (0, 1):
        if slot < len(weapons) and weapons[slot]:
            gun = weapons[slot]
            if gun.get("ammo") or gun.get("reserve"):
                return slot, gun
    slot = 1 if len(weapons) > 1 and weapons[1] else active_slot(me)
    return slot, weapons[slot] if slot < len(weapons) else None


def signal_events(o):
    """Accept finite numeric team traffic carrying an explicit sender seat."""
    team_seats = {row["seat"] for row in o.get("teammates") or () if type(row.get("seat")) is int}
    tick = o["match_tick"]
    events = set()
    for row in o.get("messages") or ():
        if not isinstance(row, dict):
            continue
        seat = row.get("sender_seat", row.get("from_seat",
                       row.get("seat", row.get("sender", row.get("from")))))
        if isinstance(seat, dict):
            seat = seat.get("seat")
        value = row.get("signal")
        if type(value) is not int and row.get("kind", row.get("type")) in ("signal", "team_signal"):
            value = row.get("value")
        age = row.get("tick", row.get("match_tick", tick))
        if (type(seat) is int and seat in team_seats and type(value) is int and 1 <= value <= 15
                and type(age) is int and 0 <= tick - age <= 180):
            events.add((seat, value))
    return events


def anchor_site(board, team):
    count = {"A": 0, "B": 0}
    for peer in team:
        if peer.get("alive"):
            site = board.site_name(peer.get("zone"))
            if site:
                count[site] += 1
    return count


def sees_pressure(o):
    seen = set()
    here = position(o["me"])
    for enemy in o.get("visible") or ():
        if (enemy["x"] - here[0]) ** 2 + (enemy["y"] - here[1]) ** 2 <= 38. ** 2:
            seen.add(enemy.get("seat"))
    seen.discard(None)
    return len(seen)


class Round:
    def __init__(self, o, economy, board):
        self.index = o["round_index"]
        self.member = o["seat"] % 5
        self.team = o["team"]
        self.attack = o["side"] == "attack"
        self.economy = economy
        self.travel = Travel(board)
        key = f'{o.get("map_id", "")}:{self.team}:{self.index}'.encode()
        choice = hashlib.blake2s(key, digest_size=3).digest()
        self.base_site = self.site = "A" if choice[0] % 2 == 0 else "B"
        self.opening = "control"
        score = score_pair(o.get("round_wins"))
        target = o.get("win_target") or 13
        opponent_match_point = score[1 - self.team] == target - 1
        if economy.mode != "eco" and not opponent_match_point:
            if choice[1] % 10 in (0, 1):
                self.opening = "rush"
            elif choice[1] % 10 == 2:
                self.opening = "fake"
        self.cutoff = self.opening != "rush" and choice[2] % 3 == 0
        self.push_window = choice[2] % 3 == 0 and not opponent_match_point
        self.commit_at = HZ * (21 if self.opening == "fake" else 25 + choice[2] % 8)
        self.commit = self.opening == "rush"
        self.switches = 0
        self.peers = set()
        self.bomb_site = None
        self.bomb_position = None
        self.searched = set()
        self.next_signal = 0
        self.next_review = 0
        self.rotated = None
        self.rotate_until = 0
        self.far_call = 0
        self.last_pressure = -9999
        self.carrier_rally = None
        self.throwing = None
        self.aiming_at = None
        self.aiming_until = 0
        self.next_throw = 0
        self.thrown = 0
        self.last_shot = -1000
        self.fire_pressed = False
        self.target_enemy = None

    def leader(self, o):
        carrier = o["bomb"].get("carrier")
        if type(carrier) is int and carrier // 5 == o["seat"] // 5:
            return carrier
        return min([o["seat"]] + [p["seat"] for p in o.get("teammates", ())
                                 if p.get("alive") and type(p.get("seat")) is int])

    def signal(self, o, events):
        phase, tick = o["phase"], o["match_tick"]
        if phase == "buy":
            self.peers.update(seat for seat, value in events if value == CHECK_IN)
            self.economy.note_signals({event for event in events if event[0] in self.peers})
        if tick < self.next_signal:
            return 0
        value = 0
        if phase == "buy":
            # Repeat check-ins before and between actual recipient requests.
            request = self.economy.request_signal(o)
            if request and (o.get("round_tick", 0) // 21) % 3:
                value = request
            else:
                value = CHECK_IN
        elif not self.attack and self.bomb_site:
            value = PLANTED[self.bomb_site]
        elif self.attack and self.commit and self.leader(o) == o["seat"]:
            value = EXECUTE[self.site]
        elif not self.attack and not self.bomb_site:
            defenders = "A" if self.member < 2 else "B" if self.member > 2 else None
            if defenders and sees_pressure(o) >= 2:
                value = PRESSURE[defenders]
        if value:
            self.next_signal = tick + (21 if phase == "buy" else 42)
        return value

    def update(self, o, board, events):
        tick = o["match_tick"]
        bomb = o["bomb"]
        planted = bomb.get("state") == "planted" or (
            type(bomb.get("fuse_end_tick")) is int and bomb["fuse_end_tick"] > tick)
        if planted:
            reported_site = board.site_name(bomb.get("site"))
            point = xyz(bomb.get("position"))
            if point and point[2] is not None:
                self.bomb_position = point
                reported_site = reported_site or board.site_at(point)
            if not reported_site and not self.bomb_site:
                codes = {value for seat, value in events if seat in self.peers and value in (5, 6)}
                if len(codes) == 1:
                    reported_site = "A" if 5 in codes else "B"
            self.bomb_site = reported_site or self.bomb_site
        if tick < self.next_review or planted:
            return planted
        self.next_review = tick + 12
        team = o.get("teammates", ())
        alive = score_pair(o.get("alive_by_team"), (5, 5))
        ours, theirs = alive[self.team], alive[1 - self.team]
        elapsed = max(0, o.get("round_tick", 360) - 360)
        remaining = o.get("phase_remaining_ticks", 115 * HZ - elapsed)
        remaining = remaining if type(remaining) is int else 115 * HZ - elapsed
        around = anchor_site(board, team)
        if self.attack:
            leader = self.leader(o)
            for sender, value in sorted(events):
                if sender == leader and sender in self.peers and value in (1, 2):
                    self.site = "A" if value == 1 else "B"
                    self.commit = True
            if self.site not in board.sites and board.sites:
                self.site = min(board.sites)
            # Actual team movement can inform a single seat playing with other agents.
            alt = "B" if self.site == "A" else "A"
            owns_call = not self.peers or leader == o["seat"]
            if owns_call and not self.commit and alt in board.sites and self.switches == 0:
                team_already_there = around[alt] >= 2 and around[alt] > around[self.site]
                under_pressure = (self.leader(o) == o["seat"] and sees_pressure(o) >= 3
                                  and around[self.site] < 2 and remaining > 40 * HZ)
                if team_already_there or under_pressure:
                    self.site = alt
                    self.switches += 1
            late = remaining <= 23 * HZ
            if late and not self.commit and not self.peers and o["me"].get("carrying_bomb"):
                pos = position(o["me"])
                eta = {}
                start = board.closest(pos)
                if start:
                    for site, (center, _) in board.sites.items():
                        ends = board.closest(center)
                        route = board.route(start[0], ends[0]) if ends else None
                        if route is not None:
                            cur = pos
                            total = 0.
                            for node, _ in route:
                                nxt = board.nodes[node]
                                total += math.dist(cur, nxt)
                                cur = nxt
                            eta[site] = total
                if eta:
                    self.site = min(eta, key=eta.get)
            if ours > theirs or elapsed >= self.commit_at or late:
                self.commit = True
        else:
            alerts = {value for seat, value in events if seat in self.peers and value in (3, 4)}
            if self.member == 2 and len(alerts) == 1:
                self.rotated = "A" if 3 in alerts else "B"
                self.rotate_until = tick + 6 * HZ
            elif tick > self.rotate_until:
                self.rotated = None
        return planted


class Agent:
    def __init__(self):
        self.board = Board()
        self.map_data = None
        self.map_key = None
        self.round = None
        self.pistol_score = None
        self.sniper_count = 0
        self.last_sniper_round = -99

    def new_round(self, o):
        score = score_pair(o.get("round_wins"))
        number, team = o["round_index"], o["team"]
        pistol_won = None
        if number % 12 == 0:
            self.pistol_score = score
            self.sniper_count = 0
            self.last_sniper_round = -99
        elif number % 12 == 1:
            if self.pistol_score is not None and score != self.pistol_score:
                pistol_won = score[team] > self.pistol_score[team]
            elif number == 1 and sum(score) == 1:
                pistol_won = score[team] == 1
        econ = Economy(o, pistol_won, self.sniper_count, self.last_sniper_round)
        self.round = Round(o, econ, self.board)

    def _with_signal(self, o, events, action):
        value = self.round.signal(o, events)
        if value:
            action["signal"] = value
        return action

    def _buy(self, o, events):
        r = self.round
        action = r.economy.action(o)
        if r.economy.bought_awp:
            self.sniper_count += 1
            self.last_sniper_round = r.index
            r.economy.bought_awp = False
        return self._with_signal(o, events, action)

    def _gun_on_ground(self, o, action, freeze=False):
        me, econ, travel = o["me"], self.round.economy, self.round.travel
        if primary(me) in RIFLES:
            return None
        tick = o["match_tick"]
        if tick < (me.get("pickup_ready_tick") or 0):
            return None
        pos = position(me)
        limit = 4. if econ.get_from is not None else 2.3
        best, best_score = None, math.inf
        for item in o.get("world_items") or ():
            item_id, point = item.get("id"), xyz(item.get("position"))
            kind = weapon_id(item)
            if not isinstance(item_id, str) or not 1 <= len(item_id) <= 128 or not point or point[2] is None:
                continue
            if kind not in RIFLES and (kind not in PRIMARY or primary(me)):
                continue
            dist = math.dist(pos, point)
            quality = dist - (1.2 if kind in RIFLES else 0.)
            if dist <= limit and quality < best_score:
                best, best_score = (item_id, point, dist), quality
        if best is None:
            return None
        item_id, point, dist = best
        if dist < 1.95:
            return {"weapon_slot": active_slot(me), "use": "pickup", "pickup_id": item_id}
        if not freeze and not o.get("visible") and econ.get_from is not None and o.get("round_tick", 999) < 470:
            return travel.move(o, action, ("gun", item_id), point, direct=True)
        return None

    def _plant_or_defuse(self, o, planted):
        r, me, board = self.round, o["me"], self.board
        pos, bomb = position(me), o["bomb"]
        slot = active_slot(me)
        ready = me.get("grounded") and math.sqrt(sum((me.get(v) or 0.) ** 2
                                                      for v in ("vx", "vy", "vz"))) <= .10
        if r.attack:
            if planted or not me.get("carrying_bomb") or board.site_at(pos) is None:
                return None
            underway = (bomb.get("plant_progress") or 0) > 0
            if not underway and (not r.commit or (
                    board.site_at(pos) != r.site and o.get("phase_remaining_ticks", 2000) > 18 * HZ)):
                return None
            slot_guns = me.get("weapons") or ()
            gun = slot_guns[slot] if slot < len(slot_guns) else None
            reloading = bool(gun and (gun.get("reload_until") or 0) > o["match_tick"])
            if (o.get("visible") and not underway) or reloading:
                return None
            return {"weapon_slot": slot, **({"use": "plant"} if ready else {})}
        if not planted or r.bomb_position is None or math.dist(pos, r.bomb_position) >= 2.75:
            return None
        underway = (bomb.get("defuse_progress") or 0) > 0
        end = bomb.get("fuse_end_tick")
        length = 300 if me.get("has_kit") else 600
        if type(end) is int and end - o["match_tick"] <= length and not underway:
            return None
        if not underway:
            if o.get("visible") and (type(end) is not int or end - o["match_tick"] > length + 105):
                return None
            if r.bomb_site and type(end) is int and end - o["match_tick"] > 760:
                if self._cover_defuser(o, r.bomb_site):
                    return None
        return {"weapon_slot": slot, **({"use": "defuse"} if ready else {})}

    def _combat(self, o, action, gun):
        r, me, tick = self.round, o["me"], o["match_tick"]
        if me.get("blind_ticks") or not o.get("visible"):
            r.target_enemy = None
            return None
        x, y, z = position(me)
        eye = .95 if me.get("crouch") else 1.62
        punch = (gun or {}).get("aim_punch") or {}
        if not isinstance(punch, dict):
            punch = {}
        recoil_yaw = punch.get("yaw", 0.) or 0.
        recoil_pitch = punch.get("pitch", 0.) or 0.
        best, best_score = None, math.inf
        for enemy in o["visible"]:
            dx, dy = enemy["x"] - x, enemy["y"] - y
            distance = math.hypot(dx, dy)
            part = next((p for p in ("chest", "head", "abdomen") if p in (enemy.get("parts") or ())), None)
            if part is None:
                continue
            height = PART_HEIGHT[part] * (.6 if enemy.get("crouch") else 1.)
            yaw = wrap(math.atan2(-dy, dx) - me["yaw"] - 2. * recoil_yaw)
            pitch = math.atan2(enemy["z"] + height - z - eye, max(.1, distance))
            pitch -= me["pitch"] + 2. * recoil_pitch
            score = .028 * distance + abs(yaw) * .8 + abs(pitch) * .5
            if r.target_enemy == enemy.get("seat"):
                score -= .3
            if score < best_score:
                best, best_score = (enemy.get("seat"), yaw, pitch, distance), score
        if best is None:
            return None
        r.target_enemy, yaw, pitch, distance = best
        action.update(yaw_rate=clamp(yaw / .15), pitch_rate=clamp(pitch / .1),
                      crouch=bool(distance > 7. and me.get("grounded")))
        if gun is None:
            return action
        gun_id = weapon_id(gun)
        if gun_id in SCOPED and distance >= 15. and action["weapon_slot"] == active_slot(me):
            action.update(ads=True, zoom_level=1)
        if action["weapon_slot"] != active_slot(me):
            return action
        ready = gun.get("shot_ready", me.get("shot_ready", True))
        blocked = max((gun.get("reload_until") or 0), (me.get("switch_until") or 0))
        precision = min(.055, max(.012, .012 + .42 / max(distance, .1)))
        aligned = abs(yaw) < precision and abs(pitch) < precision
        semi = gun_id in SEMI_AUTO or action["weapon_slot"] == 1
        if (ready and blocked <= tick and gun.get("ammo") and aligned
                and (not semi or (not r.fire_pressed and tick - r.last_shot >= 6))):
            action["fire"] = True
            r.last_shot = tick
        return action

    def _utility(self, o, action, target, role):
        r, me, tick = self.round, o["me"], o["match_tick"]
        slot = active_slot(me)
        if r.throwing:
            kind, start = r.throwing
            if o.get("visible") or not me.get("alive") or tick - start > 27:
                r.throwing, r.next_throw = None, tick + 90
                return {"weapon_slot": slot, "throw": kind, "throw_state": "cancel"}
            if tick - start >= 9:
                r.throwing, r.next_throw = None, tick + 4 * HZ
                r.thrown += 1
                return {"weapon_slot": slot, "throw": kind, "throw_state": "release",
                        "throw_mode": "full"}
            return {"weapon_slot": slot, "throw": kind, "throw_state": "prime",
                    "throw_mode": "full"}
        if (target is None or tick < r.next_throw or r.thrown >= 2 or me.get("carrying_bomb")
                or o.get("visible") or me.get("blind_ticks") or not me.get("grounded")
                or me.get("throw_ready") is False):
            return None
        x, y, z = position(me)
        distance = xy_distance((x, y), target)
        if not 8. <= distance <= 22. or (target[2] is not None and abs(target[2] - z) > 5.):
            return None
        stock = utilities(me)
        if role == "attack" and r.member in (0, 1, 4):
            options = ("smokegrenade", "flashbang") if r.member != 1 else ("flashbang", "smokegrenade")
        elif role == "defend" and r.member in (1, 2, 4):
            options = ("smokegrenade", "incgrenade", "hegrenade")
        else:
            return None
        kind = next((item for item in options if stock[item]), None)
        if kind is None:
            return None
        bearing = wrap(math.atan2(y - target[1], target[0] - x) - me["yaw"])
        elevation = .20 if distance < 14. else .28
        pitch = elevation - me["pitch"]
        if abs(bearing) > .09 or abs(pitch) > .09:
            if abs(bearing) > .45:
                return None
            if r.aiming_at != target:
                r.aiming_at, r.aiming_until = target, tick + 30
            elif tick >= r.aiming_until:
                r.aiming_at, r.next_throw = None, tick + 120
                return None
            return {"weapon_slot": slot, "yaw_rate": clamp(bearing / .15),
                    "pitch_rate": clamp(pitch / .1)}
        r.aiming_at = None
        r.throwing = (kind, tick)
        return {"weapon_slot": slot, "throw": kind, "throw_state": "prime",
                "throw_mode": "full"}

    def _attack(self, o, action, planted):
        r, board, me, bomb = self.round, self.board, o["me"], o["bomb"]
        travel, pos = r.travel, position(me)
        point = xyz(bomb.get("position"))
        if bomb.get("state") in ("world", "dropped") and point and point[2] is not None:
            # The game automatically collects a visible dropped bomb at close range.
            if math.dist(pos, point) < 2.25:
                item = bomb.get("id")
                if isinstance(item, str) and 1 <= len(item) <= 128:
                    return {"weapon_slot": active_slot(me), "use": "pickup", "pickup_id": item}
                return face(me, action, point)
            return travel.move(o, action, ("recover", point), point, direct=True, quick=True)
        site = r.bomb_site if planted and r.bomb_site else r.site
        center = board.target("site", site)
        if center is None:
            return action
        prefix = site.lower()
        main = board.target(prefix + "_main", site)
        alternate = board.target(prefix + "_alt", site)
        alive = score_pair(o.get("alive_by_team"), (5, 5))
        close_up = alive[r.team] > alive[1 - r.team]
        if planted:
            is_cutoff = r.member == 4 and r.cutoff and not close_up
            place = board.target("cut") if is_cutoff else (main, alternate, center,
                     board.target(prefix + "_def", site), center)[r.member]
            if place is None or xy_distance(place, center) > (14. if close_up else 27.):
                place = board.guard(site, 1 + r.member % 3)
            look = board.target(prefix + ("_def" if r.member % 2 else "_alt"), site)
            return travel.move(o, action, ("post", site, place), place,
                               look=look or r.bomb_position or center, fallback=center)

        if not r.commit:
            if me.get("carrying_bomb"):
                dx, dy = pos[0] - main[0], pos[1] - main[1]
                length = max(1., math.hypot(dx, dy))
                place = (main[0] + 3.5 * dx / length, main[1] + 3.5 * dy / length, main[2])
                # Keep this rally target stable as the carrier travels.
                if travel.key == ("rally", site, "carrier") and r.carrier_rally:
                    place = r.carrier_rally
                r.carrier_rally = place
                return travel.move(o, action, ("rally", site, "carrier"), place, look=center, fallback=main)
            if r.opening == "fake" and r.member in (2, 3):
                other = "B" if site == "A" else "A"
                place = board.target(other.lower() + "_main", other) or alternate
            elif r.member < 2:
                place = main
            elif r.member < 4:
                place = alternate
            else:
                place = board.target("mid") or alternate
            return travel.move(o, action, ("rally", site, place), place, look=center, fallback=center)

        if (r.member == 4 and r.cutoff and not close_up and not me.get("carrying_bomb")
                and o.get("phase_remaining_ticks", 9999) > 25 * HZ):
            place = board.target("cut")
            if place is not None:
                return travel.move(o, action, ("cut", site), place,
                                   look=board.target(prefix + "_def", site), fallback=center)
        if r.member in (0, 1, 4):
            utility = self._utility(o, action, center, "attack")
            if utility is not None:
                return utility
        quick = r.opening == "rush" or o.get("phase_remaining_ticks", 9999) < 18 * HZ
        if me.get("carrying_bomb"):
            return travel.move(o, action, ("plant", site), center, direct=True, quick=quick, look=main)
        # Break up arrivals without sending players outside the team objective.
        place = board.guard(site, 1 + r.member % 4)
        return travel.move(o, action, ("execute", site, place), place, quick=quick,
                           look=main, fallback=center)

    def _defend(self, o, action, planted):
        r, board, me = self.round, self.board, o["me"]
        travel = r.travel
        site = "A" if r.member < 2 else "B" if r.member > 2 else r.rotated
        if planted:
            site = r.bomb_site or site
            if site is None:
                site = r.base_site
            point = r.bomb_position or board.target("site", site)
            if point is None:
                return action
            if not r.bomb_position and r.bomb_site is None:
                other = "B" if site == "A" else "A"
                if xy_distance(position(me), point) < 2.5:
                    r.searched.add(site)
                if site in r.searched:
                    point = board.target("site", other) or point
            if r.bomb_position and site and self._cover_defuser(o, site):
                cover = board.guard(site, 1 + r.member % 3)
                return travel.move(o, action, ("cover", site, cover), cover,
                                   look=board.target(site.lower() + "_main", site), fallback=point)
            return travel.move(o, action, ("retake", point), point, direct=bool(r.bomb_position),
                               quick=True, look=board.target((site or "A").lower() + "_main", site))
        if site not in board.sites:
            hold = board.target("mid") or board.target("site", r.base_site)
            return travel.move(o, action, ("mid",), hold, look=board.target("site", r.base_site))
        pos, prefix = position(me), site.lower()
        look = board.target(prefix + "_main", site)
        place = board.guard(site, 0 if r.member in (0, 3) else 1)
        alive = score_pair(o.get("alive_by_team"), (5, 5))
        elapsed = max(0, o.get("round_tick", 360) - 360)
        # One assigned defender can take the forward anchor after a confirmed
        # far-side call, while a partner remains on this site.
        if (r.member in (0, 3) and r.push_window and r.far_call >= o["match_tick"]
                and 7 * HZ <= elapsed < 34 * HZ and alive[r.team] >= alive[1-r.team]):
            place = look if xy_distance(pos, look) < 16. else place
        if r.member in (1, 2, 4) and elapsed > 7 * HZ and o["match_tick"] - r.last_pressure < 6 * HZ:
            utility = self._utility(o, action, look, "defend")
            if utility is not None:
                return utility
        return travel.move(o, action, ("guard", site, place), place,
                           look=look, fallback=board.target("site", site))

    def _cover_defuser(self, o, site):
        r = self.round
        end = o["bomb"].get("fuse_end_tick")
        if type(end) is int and end - o["match_tick"] < 450:
            return False
        own_rank = (not o["me"].get("has_kit"), o["seat"])
        for peer in o.get("teammates") or ():
            seat = peer.get("seat")
            if not peer.get("alive") or seat not in r.peers or self.board.site_name(peer.get("zone")) != site:
                continue
            equipment = peer.get("equipment")
            has_kit = bool(item_counts(equipment, {"defusekit"})["defusekit"])
            if isinstance(equipment, dict) and "has_kit" in equipment:
                has_kit |= bool(equipment["has_kit"])
            if equipment is None and seat in r.economy.team:
                has_kit = r.economy.team[seat].kit
            if has_kit and (False, seat) < own_rank:
                return True
        return False

    def act(self, o):
        me, phase, tick = o["me"], o["phase"], o["match_tick"]
        if "map" in o and self.map_key != (o.get("map_id"), o.get("static_schema_hash")):
            if self.map_key is not None:
                self.board = Board()
                self.round = None
            self.map_data = o["map"]
            self.map_key = o.get("map_id"), o.get("static_schema_hash")
        if self.map_data is not None and ("map" not in o or phase == "live"):
            self.board.load(self.map_data, o.get("map_id", ""))
            self.map_data = None
        if self.round is None or self.round.index != o["round_index"]:
            self.new_round(o)
        r = self.round
        if not me.get("alive") or phase not in ("buy", "live"):
            r.fire_pressed = False
            return {}
        events = signal_events(o)
        if phase == "buy":
            buy = self._buy(o, events)
            if not buy.get("buy") and not buy.get("drop") and r.economy.get_from is not None:
                pickup = self._gun_on_ground(o, {}, freeze=True)
                if pickup:
                    buy.update(pickup)
            return buy

        slot, gun = drawable(me)
        action = {"weapon_slot": slot}
        planted = r.update(o, self.board, events)
        if not r.attack and r.member != 2:
            site = "A" if r.member < 2 else "B"
            other = "B" if site == "A" else "A"
            if any(sender in r.peers and val == PRESSURE[other] for sender, val in events):
                r.far_call = tick + 6 * HZ
        if not r.attack and o.get("visible"):
            r.last_pressure = tick
        if r.throwing:
            result = self._utility(o, action, None, "")
        else:
            result = self._plant_or_defuse(o, planted)
        if result is None:
            result = self._combat(o, action, gun)
        if result is not None:
            r.travel.anchor = None
        if result is None and not planted:
            result = self._gun_on_ground(o, action)
        # A known recipient can still collect a handoff around spawn in early live.
        econ = r.economy
        needs_handoff = econ.give_to in econ.requesters or econ.drop_pending or econ.drop_rebuy
        awaiting_gun = econ.get_from is not None and not primary(me)
        if (result is None and not planted and not o.get("visible") and (needs_handoff or awaiting_gun)
                and o.get("round_tick", 999) < 468):
            result = self._buy(o, events) or None
        if result is None:
            if gun and not gun.get("ammo") and gun.get("reserve") and slot == active_slot(me):
                action["reload"] = True
            result = self._attack(o, action, planted) if r.attack else self._defend(o, action, planted)
        if result.get("throw"):
            result.pop("reload", None)
        r.fire_pressed = bool(result.get("fire"))
        if "signal" not in result:
            self._with_signal(o, events, result)
        return result


_agent = Agent()


def init(context):
    global _agent
    # Match observations are acyclic JSON. Do not rescan the large static payload.
    gc.disable()
    _agent = Agent()


def act(observation):
    return _agent.act(observation)
