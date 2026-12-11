"""Round purchases for AGX's BALANCED economy."""
from dataclasses import dataclass
from collections import Counter

LOSS_PAY = (1400, 1900, 2400, 2900, 3400)
PRICES = {
    "armor": 650, "helmet": 1000, "defusekit": 400,
    "smokegrenade": 300, "flashbang": 200, "hegrenade": 300,
    "molotov": 400, "incgrenade": 500, "decoy": 50,
    "ak47": 2700, "m4a1": 2900, "m4a4": 2900, "awp": 4750,
    "galilar": 1800, "mac10": 1050, "mp9": 1250, "mp7": 1400,
    "p250": 300, "tec9": 500, "fiveseven": 500, "deagle": 700,
    "nova": 1050, "mag7": 1300, "bizon": 1300, "scar20": 5000,
    "ssg08": 1700, "xm1014": 2000, "sawedoff": 1100, "sg553": 3000,
}
RIFLES = frozenset(("ak47", "m4a1", "m4a4", "galilar", "sg553", "awp", "scar20", "ssg08"))
PRIMARY = RIFLES | {"mac10", "mp9", "mp7", "bizon", "nova", "mag7", "xm1014", "sawedoff"}
UTILITIES = {
    "smokegrenade": 1, "flashbang": 2, "hegrenade": 1,
    "molotov": 1, "incgrenade": 1, "decoy": 1,
}


def weapon_id(value):
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, dict):
        for key in ("weapon_id", "kind", "id", "weapon", "name"):
            item = value.get(key)
            if isinstance(item, str) and item.lower() in PRICES:
                return item.lower()
        return next((value[k].lower() for k in ("id", "kind")
                     if isinstance(value.get(k), str)), "")
    return ""


def item_counts(value, choices):
    """Read named inventory items where the observation gives their kind or count."""
    result = Counter()
    if isinstance(value, dict):
        kind = weapon_id(value)
        count = value.get("count", 1)
        if kind in choices and type(count) is int:
            result[kind] = max(0, min(count, 4))
            return result
        for key, entry in value.items():
            if key in choices and type(entry) in (int, bool):
                result[key] = max(0, min(int(entry), 4))
            elif isinstance(entry, (dict, list, tuple, str)):
                result.update(item_counts(entry, choices))
    elif isinstance(value, (list, tuple)):
        for entry in value:
            result.update(item_counts(entry, choices))
    elif isinstance(value, str) and value in choices:
        result[value] += 1
    return result


def utilities(me):
    stock = me.get("throwables")
    counts = item_counts(stock, UTILITIES)
    if counts or stock in ([], {}):
        return counts
    return item_counts(me.get("throwable_kinds"), UTILITIES)


def primary(me):
    weapons = me.get("weapons") or ()
    if weapons and weapons[0]:
        return weapon_id(weapons[0])
    slots = me.get("slots")
    return weapon_id(slots.get("primary")) if isinstance(slots, dict) else ""


def score_pair(value, default=(0, 0)):
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        if type(value[0]) is int and type(value[1]) is int:
            return value[0], value[1]
    if isinstance(value, dict):
        a, b = value.get("0", value.get(0)), value.get("1", value.get(1))
        if type(a) is int and type(b) is int:
            return a, b
    return default


@dataclass
class Budget:
    seat: int
    cash: int
    main: str = ""
    armor: bool = False
    kit: bool = False


def roster(o):
    me = o["me"]
    result = {o["seat"]: Budget(o["seat"], me["cash"], primary(me),
                                  me.get("armor", 0) >= 50, bool(me.get("has_kit")))}
    for other in o.get("teammates") or ():
        seat, cash = other.get("seat"), other.get("cash")
        if type(seat) is not int or type(cash) is not int:
            continue
        equipment = other.get("equipment") or {}
        items = item_counts(equipment, PRIMARY | {"armor", "helmet", "defusekit"})
        main = next((kind for kind in items if kind in PRIMARY and items[kind]), "")
        armor = equipment.get("armor", 0) if isinstance(equipment, dict) else 0
        kit = equipment.get("has_kit") if isinstance(equipment, dict) else False
        result[seat] = Budget(seat, cash, main, bool(items["armor"] or items["helmet"] or armor is True or
                                                     (isinstance(armor, (float, int)) and armor >= 50)),
                              bool(kit or items["defusekit"]))
    return result


def loss_payout(o):
    level = o.get("loss_level")
    if type(level) is int and 0 <= level < len(LOSS_PAY):
        return LOSS_PAY[level]
    return level if level in LOSS_PAY else LOSS_PAY[1]


class Economy:
    def __init__(self, o, pistol_won, sniper_count, last_sniper_round):
        self.seat = o["seat"]
        self.index = self.seat % 5
        self.attack = o["side"] == "attack"
        self.round = o["round_index"]
        half_round = self.round % 12
        regulation = o.get("period", "regulation") == "regulation"
        # Both regulation halves have a guaranteed last round.
        self.last_round = regulation and half_round == 11
        self.pistol = regulation and half_round == 0
        second_round = regulation and half_round == 1
        self.rifle = "ak47" if self.attack else "m4a1"
        self.light = "mac10" if self.attack else "mp9"
        self.reserve = PRICES[self.rifle] + 650 + 200
        self.team = roster(o)
        self.requesters = set()
        self.give_to = None
        self.get_from = None
        self.drop_attempts = 0
        self.drop_pending = None
        self.drop_rebuy = False
        self.drop_live_retry = False
        self.next_buy = 0
        self.attempts = Counter()
        self.last_purchase = None
        self.bought_awp = False

        cost = PRICES[self.rifle]
        can_field_rifle = sum(p.main in RIFLES or p.cash >= cost for p in self.team.values())
        gap = sum(not p.main and p.cash < PRICES[self.light] for p in self.team.values())
        excess = sum(p.cash >= (cost if p.main not in RIFLES else 0) + cost + 650 + 500
                     for p in self.team.values())
        enough = (can_field_rifle + min(excess, max(0, len(self.team) - can_field_rifle))
                  >= max(1, len(self.team) - 1) and gap <= excess)
        if self.last_round:
            self.mode = "spend"
        elif self.pistol:
            self.mode = "pistol"
        elif second_round and pistol_won is False:
            self.mode = "eco"
        elif second_round and pistol_won is True:
            self.mode = "conversion"
        else:
            self.mode = "full" if enough else "eco"
        # A recipient first opts in using the team's documented signal field.
        if self.mode in ("spend", "full", "conversion"):
            self._match_donors()

        floor = self.reserve - loss_payout(o)
        self.allowance = max(0, self.team[self.seat].cash - floor)
        self.eco_small = None
        if self.mode == "eco":
            richer = sorted((p for p in self.team.values()
                             if not p.main and p.cash - floor >= PRICES[self.light] + 200),
                            key=lambda p: (-p.cash, p.seat))
            if richer:
                self.eco_small = richer[0].seat

        sniper_cushion = PRICES["awp"] + 650 + 400 + 500
        self.want_awp = (not self.attack and self.index == 2
                         and self.mode in ("full", "spend") and not self.team[self.seat].main
                         and self.team[self.seat].cash >= sniper_cushion
                         and can_field_rifle >= 4 and sniper_count < 2
                         and self.round - last_sniper_round >= 3)
        self.initial_cash = o["me"]["cash"]
        self.bomb_support = bool(o["me"].get("carrying_bomb"))

    def _match_donors(self):
        cost = PRICES[self.rifle]
        recipients = sorted((p for p in self.team.values() if p.main not in RIFLES and p.cash < cost),
                            key=lambda p: (p.cash, p.seat))
        donors = sorted((p for p in self.team.values()
                         if p.cash >= cost + (0 if p.main in RIFLES else cost) + 650 + 500),
                        key=lambda p: (-p.cash, p.seat))
        for recipient, donor in zip(recipients, donors):
            if self.seat == recipient.seat:
                self.get_from = donor.seat
            elif self.seat == donor.seat:
                self.give_to = recipient.seat

    def note_signals(self, events):
        if self.give_to is not None and (self.give_to, 11 + self.give_to % 5) in events:
            self.requesters.add(self.give_to)

    def request_signal(self, o):
        if self.get_from is not None and primary(o["me"]) not in RIFLES:
            return 11 + self.index
        return 0

    def _utility_targets(self):
        fire = "molotov" if self.attack else "incgrenade"
        if self.mode == "eco":
            if self.index == 0:
                return ("smokegrenade",)
            if self.index in (1, 3):
                return ("flashbang",)
            return ("hegrenade",) if self.index == 4 else ()
        if self.mode == "pistol":
            if self.attack:
                return ("smokegrenade", "flashbang", "flashbang") if self.index in (1, 4) else ()
            return ("smokegrenade",) if self.index in (1, 4) else (
                ("smokegrenade", "flashbang", "flashbang") if self.index == 2 else ())
        profiles = (
            ("smokegrenade", "flashbang"),
            ("smokegrenade", "flashbang", "flashbang"),
            ("smokegrenade", "hegrenade"),
            ("flashbang", "smokegrenade"),
            ("smokegrenade", "flashbang", fire),
        )
        result = profiles[self.index]
        if self.mode == "spend":
            return result + (fire, "hegrenade", "flashbang", "flashbang", "decoy")
        return result

    def _choices(self, me, round_tick):
        gun = primary(me)
        cash = me["cash"]
        if self.mode == "pistol":
            armor_seats = (0, 2, 3) if self.attack else (0, 3)
            if self.index in armor_seats:
                if me.get("armor", 0) < 50:
                    yield "armor"
            if not self.attack and self.index in (1, 4) and not me.get("has_kit"):
                yield "defusekit"
        elif self.mode == "eco":
            if self.eco_small == self.seat and not gun:
                yield self.light
        else:
            # Leave a short pickup window for the donor pair.
            waiting = (self.get_from is not None and (round_tick < 315 or
                       (round_tick < 418 and me["cash"] < PRICES[self.light])))
            if not gun and self.want_awp and not self.drop_attempts:
                yield "awp"
            if gun not in RIFLES and not waiting:
                yield self.rifle
                if self.attack:
                    yield "galilar"
                if not gun:
                    yield self.light
            if me.get("armor", 0) < 50:
                yield "armor"
            if not self.attack and self.index in (1, 3) and not me.get("has_kit"):
                yield "defusekit"
        counts = utilities(me)
        wanted = Counter()
        if sum(counts.values()) < 4:
            for item in self._utility_targets():
                wanted[item] += 1
                if counts[item] < min(UTILITIES[item], wanted[item]):
                    yield item
        if self.mode == "spend":
            if not self.attack and not me.get("has_kit"):
                yield "defusekit"
            if not me.get("helmet"):
                yield "helmet"
            weapons = me.get("weapons") or ()
            sidearm = weapon_id(weapons[1]) if len(weapons) > 1 else ""
            if sidearm in ("", "pistol", "usp"):
                yield "deagle"
                yield "tec9" if self.attack else "fiveseven"
                yield "p250"

    def action(self, o):
        me, tick = o["me"], o["match_tick"]
        deadline = o.get("buy_deadline_tick")
        if type(deadline) is int and tick > deadline:
            return {}
        if self.last_purchase is not None:
            item, before, purchased_at = self.last_purchase
            if me["cash"] < before or (item == "awp" and primary(me) == item):
                if item == "awp" and primary(me) == item:
                    self.bought_awp = True
                self.last_purchase = None
            elif tick - purchased_at >= 24:
                self.last_purchase = None
        if tick < self.next_buy or self.last_purchase is not None:
            return {}
        round_tick = o.get("round_tick", 0)
        if self.drop_pending is not None and primary(me) != self.drop_pending:
            self.give_to = None
            self.drop_pending = None
            self.drop_rebuy = True
        early_live = o["phase"] == "live" and 360 <= round_tick <= 445
        if (self.give_to in self.requesters and primary(me) in RIFLES
                and (18 <= round_tick <= 245 or early_live)
                and me["cash"] >= PRICES[self.rifle] + 200):
            if (not early_live and self.drop_attempts < 2) or (early_live and not self.drop_live_retry):
                self.drop_pending = primary(me)
                self.drop_attempts += 1
                self.drop_live_retry |= early_live
                self.next_buy = tick + 18
                return {"drop": "primary"}
        if primary(me) in RIFLES:
            self.drop_rebuy = False

        cash = me["cash"]
        if self.mode == "eco":
            cash = min(cash, max(0, self.allowance - (self.initial_cash - cash)))
        for item in self._choices(me, round_tick):
            max_attempts = 3 if item == "flashbang" or (item == self.rifle and self.drop_rebuy) else 2
            if self.attempts[item] >= max_attempts or cash < PRICES[item]:
                continue
            self.attempts[item] += 1
            self.last_purchase = (item, me["cash"], tick)
            self.next_buy = tick + 9
            return {"buy": item}
        return {}
