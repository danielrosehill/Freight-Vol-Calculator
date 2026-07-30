#!/usr/bin/env python3
"""Freight volume arithmetic: pallet quantity, container load, packing options, cost.

Every number printed here is geometry over `data/pallets.csv` and
`data/containers.csv`, plus a derate that is always stated. Nothing is estimated
at run time and nothing is looked up online, so the same inputs always give the
same answer -- which is the point: a container load is arithmetic, and if a
supplier's figure differs from this one by more than the derate, one of the two
sets of external dimensions is wrong.

Subcommands
    units      list the pallet standards and transport units in the data files
    pallet     units per pallet, for one standard or all of them
    container  units per container, palletised and/or floor loaded
    options    enumerate master-carton permutations and rank them by load
    cost       price a shipment against a computed load
    selftest   assert the packer against published trade figures

All lengths are millimetres, weights kilograms, volumes cubic metres.
Stdlib only; no third-party packages, no network.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import permutations
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

# Loading slack along the container length. Without it the packer returns each
# standard's theoretical maximum, which nobody can actually stuff: 50 mm turns
# 12 EUR-1 in a 20 ft (geometry) into the 11 the trade plans on.
DEFAULT_CLEARANCE = 50

# Floor-loaded cartons never achieve the geometric fit -- gaps at the doors,
# bracing, dunnage, walls that are not perfectly square. 5% is the conservative
# default; ask a forwarder for a lane-specific number if the decision is tight.
DEFAULT_LOOSE_DERATE = 0.05

# Chargeable-weight divisors, kg per cubic metre. Sea LCL bills 1 m3 = 1000 kg;
# air uses the IATA 6000 cm3/kg volumetric factor = 167 kg/m3; road groupage in
# Europe commonly 333 kg/m3 (3 m3 = 1 tonne) or by loading metre instead.
DIVISORS = {"sea": 1000.0, "air": 167.0, "road": 333.0, "courier": 200.0}


# --------------------------------------------------------------------------- #
# reference data
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Pallet:
    key: str
    label: str
    l: int
    w: int
    deck: int
    tare_kg: float
    standard: str
    region: str
    provenance: str
    notes: str

    @property
    def deck_area_mm2(self) -> int:
        return self.l * self.w


@dataclass(frozen=True)
class Unit:
    """A shipping container, or any other transport envelope in containers.csv."""
    key: str
    label: str
    mode: str
    int_l: int
    int_w: int
    int_h: int
    door_w: int
    door_h: int
    cube_m3: float
    payload_kg: float
    provenance: str
    notes: str


def _rows(name: str) -> list[dict]:
    with open(DATA / name, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def load_pallets() -> dict[str, Pallet]:
    return {
        r["key"]: Pallet(
            key=r["key"], label=r["label"], l=int(r["length_mm"]), w=int(r["width_mm"]),
            deck=int(r["deck_mm"]), tare_kg=float(r["tare_kg"]), standard=r["standard"],
            region=r["region"], provenance=r["provenance"], notes=r["notes"],
        )
        for r in _rows("pallets.csv")
    }


def load_units() -> dict[str, Unit]:
    return {
        r["key"]: Unit(
            key=r["key"], label=r["label"], mode=r["mode"], int_l=int(r["int_l_mm"]),
            int_w=int(r["int_w_mm"]), int_h=int(r["int_h_mm"]), door_w=int(r["door_w_mm"]),
            door_h=int(r["door_h_mm"]), cube_m3=float(r["cube_m3"]),
            payload_kg=float(r["payload_kg"]), provenance=r["provenance"], notes=r["notes"],
        )
        for r in _rows("containers.csv")
    }


PALLETS = load_pallets()
UNITS = load_units()


# --------------------------------------------------------------------------- #
# 2D layer packing
# --------------------------------------------------------------------------- #

@lru_cache(maxsize=None)
def _lane_plan(area_l: int, area_w: int, item_l: int, item_w: int):
    """Best guillotine-lane layout: (count, ((lane_w, along, n), ...)).

    Lanes run the full length of the area. Each lane picks one of the two
    orientations, so lanes may differ from each other but items inside a lane do
    not. This is how a container is actually stuffed, and it reproduces the
    trade's own pallet-per-container figures -- see `selftest`.
    """
    options = []
    for lane_w, along in {(item_w, item_l), (item_l, item_w)}:
        if lane_w <= area_w and along <= area_l:
            options.append((lane_w, along, area_l // along))
    best: tuple[int, tuple] = (0, ())
    for lane_w, along, n in options:
        sub_n, sub_lanes = _lane_plan(area_l, area_w - lane_w, item_l, item_w)
        total = n + sub_n
        if total > best[0]:
            best = (total, ((lane_w, along, n),) + sub_lanes)
    return best


def _lane_placements(lanes) -> list[tuple[int, int, int, int]]:
    out, y = [], 0
    for lane_w, along, n in lanes:
        out += [(i * along, y, along, lane_w) for i in range(n)]
        y += lane_w
    return out


def _offset(placements, dx: int, dy: int):
    return [(x + dx, y + dy, l, w) for x, y, l, w in placements]


def _pinwheel_plan(area_l: int, area_w: int, item_l: int, item_w: int):
    """Bounded search over the four-block pinwheel template plus a centre block.

    Guillotine lanes cannot express a pinwheel, and a pinwheel is the right
    answer on square-ish decks: 600 x 400 on an 1100 x 1100 Asia pallet fits 4
    that way against 3 in lanes. The search is bounded to cut positions at 1-3
    item widths from each edge, which is where real pinwheels sit, so this stays
    milliseconds rather than an optimiser.

    Blocks, with c/d/e/f the cut offsets:
        B1 x[0, L-c)   y[0, d)        B2 x[L-c, L) y[0, W-e)
        B3 x[f, L)     y[W-e, W)      B4 x[0, f)   y[d, W)
        centre x[f, L-c) y[d, W-e)
    """
    cands_l = sorted({k * d for d in (item_l, item_w) for k in (1, 2, 3)} | {0})
    cands_w = list(cands_l)
    best: tuple[int, list] = (0, [])
    for c in (v for v in cands_l if v <= area_l):
        for f in (v for v in cands_l if v <= area_l - c):
            for d in (v for v in cands_w if v <= area_w):
                for e in (v for v in cands_w if v <= area_w - d):
                    blocks = (
                        (0, 0, area_l - c, d),
                        (area_l - c, 0, c, area_w - e),
                        (f, area_w - e, area_l - f, e),
                        (0, d, f, area_w - d),
                        (f, d, area_l - c - f, area_w - e - d),
                    )
                    total, placements = 0, []
                    for bx, by, bl, bw in blocks:
                        if bl <= 0 or bw <= 0:
                            continue
                        n, lanes = _lane_plan(bl, bw, item_l, item_w)
                        if n:
                            total += n
                            placements += _offset(_lane_placements(lanes), bx, by)
                    if total > best[0]:
                        best = (total, placements)
    return best


def validate_placements(placements, area_l: int, area_w: int, item_l: int, item_w: int) -> None:
    """Assert nothing overhangs the area or overlaps a neighbour."""
    for i, (x, y, l, w) in enumerate(placements):
        assert {l, w} == {item_l, item_w}, f"placement {i} is not the item"
        assert 0 <= x and x + l <= area_l, f"placement {i} overhangs the length"
        assert 0 <= y and y + w <= area_w, f"placement {i} overhangs the width"
        for j, (x2, y2, l2, w2) in enumerate(placements[i + 1:], i + 1):
            if x < x2 + l2 and x2 < x + l and y < y2 + w2 and y2 < y + w:
                raise AssertionError(f"placements {i} and {j} overlap")


@dataclass
class Layer:
    count: int
    pattern: str
    placements: list = field(default_factory=list)
    util: float = 0.0


def layer_pack(area_l: int, area_w: int, item_l: int, item_w: int,
               allow_pinwheel: bool = True) -> Layer:
    """Items of item_l x item_w in an area_l x area_w rectangle, either way up.

    `allow_pinwheel=False` restricts the answer to lanes. Use it for pallets
    going into a container: a mixed floor plan is valid geometry but has to be
    loaded in a particular order off a placement diagram, and forwarders plan on
    the lane figure. A packer building a pallet at a table has no such problem,
    so leave it on there.
    """
    if min(item_l, item_w, area_l, area_w) <= 0:
        return Layer(0, "none")
    n, lanes = _lane_plan(area_l, area_w, item_l, item_w)
    best = Layer(n, "lanes", _lane_placements(lanes))
    # Skip the pinwheel search when lanes already leave less than one item of
    # slack, or when they are within 3% of filling the area -- it is the
    # expensive half of this function and on a floor holding thousands of small
    # cartons one more unit is noise, not a decision.
    area = area_l * area_w
    lane_util = n * item_l * item_w / area if area else 0.0
    if allow_pinwheel and lane_util < 0.97 and (n + 1) * item_l * item_w <= area:
        pn, pl = _pinwheel_plan(area_l, area_w, item_l, item_w)
        if pn > best.count:
            best = Layer(pn, "pinwheel", pl)
    best.util = best.count * item_l * item_w / area if area else 0.0
    if len(best.placements) <= 200:
        validate_placements(best.placements, area_l, area_w, item_l, item_w)
    return best


def stack_count(clear_h: int, item_h: int, nesting: float = 0.0) -> int:
    """Units in one column of clear_h, nesting where the product nests.

    The first unit costs its full height; each further one adds only the part
    standing clear of the one below. nesting=0 is a plain stack.
    """
    if item_h <= 0 or item_h > clear_h:
        return 0
    if not nesting:
        return clear_h // item_h
    pitch = item_h * (1 - nesting)
    return 1 + int((clear_h - item_h) // pitch)


def column_height(n: int, item_h: int, nesting: float = 0.0) -> float:
    if n <= 0:
        return 0.0
    return item_h + (n - 1) * item_h * (1 - nesting)


def orientations(l: int, w: int, h: int, upright: bool) -> list[tuple[int, int, int]]:
    """Distinct (footprint_l, footprint_w, height) placements of a box.

    `upright` keeps the marked height vertical -- the usual case for anything
    with a this-way-up arrow, liquids, or a stacking rim. Rotation about the
    vertical axis is not listed because the layer packer tries both ways round.
    """
    if upright:
        return [(l, w, h)]
    seen, out = set(), []
    for a, b, c in permutations((l, w, h)):
        key = (min(a, b), max(a, b), c)
        if key not in seen:
            seen.add(key)
            out.append((a, b, c))
    return out


# --------------------------------------------------------------------------- #
# pallet fit
# --------------------------------------------------------------------------- #

@dataclass
class PalletFit:
    pallet: Pallet
    per_layer: int
    layers: int
    per_pallet: int
    build_h: int
    deck_util: float
    pattern: str
    footprint: tuple[int, int, int]
    gross_kg: float
    volume_m3: float
    binding: str
    overhang_mm: int

    def as_dict(self) -> dict:
        return {
            "pallet": self.pallet.key, "pallet_label": self.pallet.label,
            "per_layer": self.per_layer, "layers": self.layers,
            "per_pallet": self.per_pallet, "build_height_mm": self.build_h,
            "deck_utilisation": round(self.deck_util, 4), "layer_pattern": self.pattern,
            "unit_placed_as": {"l": self.footprint[0], "w": self.footprint[1],
                               "h": self.footprint[2]},
            "gross_kg": round(self.gross_kg, 2),
            "cube_m3": round(self.volume_m3, 3),
            "limited_by": self.binding, "overhang_mm": self.overhang_mm,
        }


def fit_pallet(
    pallet: Pallet, dims: tuple[int, int, int], *, max_height: int = 1800,
    unit_kg: float = 0.0, nesting: float = 0.0, upright: bool = True,
    overhang: int = 0, max_layers: int | None = None,
    max_pallet_kg: float | None = None,
) -> PalletFit:
    """Best fit of one product on one pallet standard under the given limits."""
    clear = max_height - pallet.deck
    deck_l, deck_w = pallet.l + 2 * overhang, pallet.w + 2 * overhang
    best: PalletFit | None = None

    for fl, fw, fh in orientations(*dims, upright):
        layer = layer_pack(deck_l, deck_w, fl, fw)
        if not layer.count:
            continue
        layers = stack_count(clear, fh, nesting)
        binding = "build height"
        if max_layers is not None and max_layers < layers:
            layers, binding = max_layers, "stack limit"
        if max_pallet_kg and unit_kg:
            per_layer_kg = layer.count * unit_kg
            cap = int((max_pallet_kg - pallet.tare_kg) // per_layer_kg) if per_layer_kg else layers
            if cap < layers:
                layers, binding = max(cap, 0), "pallet weight limit"
        if layers <= 0:
            continue
        per_pallet = layer.count * layers
        build = int(round(pallet.deck + column_height(layers, fh, nesting)))
        cand = PalletFit(
            pallet=pallet, per_layer=layer.count, layers=layers, per_pallet=per_pallet,
            build_h=build, deck_util=layer.count * fl * fw / pallet.deck_area_mm2,
            pattern=layer.pattern, footprint=(fl, fw, fh),
            gross_kg=pallet.tare_kg + per_pallet * unit_kg,
            volume_m3=pallet.l * pallet.w * build / 1e9, binding=binding,
            overhang_mm=overhang,
        )
        if best is None or (cand.per_pallet, cand.deck_util) > (best.per_pallet, best.deck_util):
            best = cand

    if best is None:
        return PalletFit(pallet, 0, 0, 0, 0, 0.0, "none", dims, 0.0, 0.0,
                         "does not fit", overhang)
    return best


# --------------------------------------------------------------------------- #
# container load
# --------------------------------------------------------------------------- #

@dataclass
class Load:
    unit: Unit
    method: str
    units_total: int
    detail: str
    cube_used_m3: float
    weight_kg: float
    limited_by: str
    fit: PalletFit | None = None
    pallets: int = 0
    tiers: int = 1
    derate: float = 0.0
    notes: list[str] = field(default_factory=list)

    @property
    def cube_util(self) -> float:
        return self.cube_used_m3 / self.unit.cube_m3 if self.unit.cube_m3 else 0.0

    @property
    def payload_util(self) -> float:
        return self.weight_kg / self.unit.payload_kg if self.unit.payload_kg else 0.0

    def as_dict(self) -> dict:
        d = {
            "container": self.unit.key, "container_label": self.unit.label,
            "method": self.method, "units": self.units_total, "layout": self.detail,
            "cube_used_m3": round(self.cube_used_m3, 2),
            "cube_utilisation": round(self.cube_util, 4),
            "gross_weight_kg": round(self.weight_kg, 1),
            "payload_utilisation": round(self.payload_util, 4),
            "limited_by": self.limited_by, "derate_applied": self.derate,
            "notes": self.notes,
        }
        if self.fit and self.fit.per_pallet:
            d["pallets"] = self.pallets
            d["pallet_tiers"] = self.tiers
            d["per_pallet"] = self.fit.per_pallet
            d["pallet"] = self.fit.pallet.key
        return d


def _weight_cap(units_geometric: int, unit_kg: float, tare_total: float,
                payload_kg: float) -> tuple[int, bool]:
    """Trim a geometric count to what the payload allows."""
    if not unit_kg or not payload_kg:
        return units_geometric, False
    allowed = int((payload_kg - tare_total) // unit_kg)
    if allowed < units_geometric:
        return max(allowed, 0), True
    return units_geometric, False


def load_palletised(
    unit: Unit, fit: PalletFit, *, clearance: int = DEFAULT_CLEARANCE,
    unit_kg: float = 0.0, tiers: str | int = 1, derate: float = 0.0,
) -> Load:
    notes: list[str] = []
    if not fit.per_pallet:
        return Load(unit, "palletised", 0, "product does not fit this pallet",
                    0.0, 0.0, "does not fit", fit)

    fp_l = fit.pallet.l + 2 * fit.overhang_mm
    fp_w = fit.pallet.w + 2 * fit.overhang_mm
    floor = layer_pack(unit.int_l - clearance, unit.int_w, fp_l, fp_w,
                       allow_pinwheel=False)
    if not floor.count:
        return Load(unit, "palletised", 0, "pallet footprint does not fit the floor",
                    0.0, 0.0, "does not fit", fit)
    mixed = layer_pack(unit.int_l - clearance, unit.int_w, fp_l, fp_w)
    if mixed.count > floor.count:
        notes.append(
            f"a mixed / offset floor plan fits {mixed.count} pallets rather than "
            f"{floor.count} (+{mixed.count * fit.per_pallet - floor.count * fit.per_pallet} "
            f"units per tier) - valid geometry, but it has to be loaded off a "
            f"placement diagram in the right order")

    door_clear = unit.door_h - 30
    if fit.build_h > door_clear:
        notes.append(
            f"build is {fit.build_h} mm but the door clears only {door_clear} mm - "
            f"this pallet cannot be carried in; rebuild lower or floor load")

    geometric_tiers = max(unit.int_h // fit.build_h, 1)
    if tiers == "auto":
        n_tiers = geometric_tiers
        if n_tiers > 1:
            notes.append(f"{n_tiers} tiers assumed - only valid if the built "
                         f"pallets are stackable; add --tiers 1 if they are not")
    else:
        n_tiers = int(tiers)
        if geometric_tiers > n_tiers:
            notes.append(f"{geometric_tiers} tiers would fit the {unit.int_h} mm "
                         f"internal height ({geometric_tiers} x {fit.build_h} mm) - "
                         f"pass --tiers auto if the pallets can be stacked")

    pallets = floor.count * n_tiers
    total = pallets * fit.per_pallet
    limited = "floor plan"
    if derate:
        total = int(total * (1 - derate))
        limited = "floor plan less derate"
    tare = pallets * fit.pallet.tare_kg
    total, capped = _weight_cap(total, unit_kg, tare, unit.payload_kg)
    if capped:
        limited = "payload"
        pallets = math.ceil(total / fit.per_pallet) if fit.per_pallet else 0
        notes.append("payload binds before the floor plan - the container ships "
                     "part empty")
    cube = pallets * fit.pallet.l * fit.pallet.w * fit.build_h / 1e9
    weight = total * unit_kg + pallets * fit.pallet.tare_kg
    detail = (f"{floor.count} pallets on the floor x {n_tiers} tier"
              f"{'s' if n_tiers > 1 else ''} x {fit.per_pallet} per pallet")
    return Load(unit, "palletised", total, detail, cube, weight, limited, fit,
                pallets, n_tiers, derate, notes)


def load_loose(
    unit: Unit, dims: tuple[int, int, int], *, clearance: int = DEFAULT_CLEARANCE,
    unit_kg: float = 0.0, nesting: float = 0.0, upright: bool = True,
    derate: float = DEFAULT_LOOSE_DERATE,
) -> Load:
    """Floor-loaded (loose) fit: cartons stuffed straight into the box."""
    best: tuple[int, str, float, tuple] = (0, "does not fit", 0.0, dims)
    for fl, fw, fh in orientations(*dims, upright):
        floor = layer_pack(unit.int_l - clearance, unit.int_w, fl, fw)
        if not floor.count:
            continue
        cols = stack_count(unit.int_h, fh, nesting)
        n = floor.count * cols
        if n > best[0]:
            col_h = column_height(cols, fh, nesting)
            detail = (f"{floor.count} per floor layer ({floor.pattern}) x {cols} "
                      f"{'nested' if nesting else 'high'} = {n}, "
                      f"{fl} x {fw} x {fh} mm placement, {col_h:.0f} mm stack")
            # Space each unit actually consumes: its share of the column it
            # stands in. For nesting products that is far less than its own
            # volume, which is the whole reason to nest them.
            per_unit_cube = fl * fw * col_h / 1e9 / cols
            best = (n, detail, per_unit_cube, (fl, fw, fh))
    geometric, detail, per_unit_cube, placed = best
    total = int(geometric * (1 - derate))
    limited = "geometry less derate" if derate else "geometry"
    geometry_fit = total
    total, capped = _weight_cap(total, unit_kg, 0.0, unit.payload_kg)
    if capped:
        limited = "payload"
    cube = total * per_unit_cube
    notes = []
    if geometric and derate:
        notes.append(f"geometric fit {geometric}, derated {derate:.0%} to "
                     f"{geometry_fit}")
    if capped:
        notes.append(f"payload binds well before the geometry - the box would "
                     f"hold {geometry_fit:,} but only {total:,} can be loaded; "
                     f"the layout above is the geometric one")
    return Load(unit, "loose", total, detail, cube, total * unit_kg, limited,
                None, 0, 1, derate, notes)


# --------------------------------------------------------------------------- #
# listing verification
# --------------------------------------------------------------------------- #

# Footprints that tile a 1200 x 800 deck at 100%: ISO 3394 and its submultiples.
ISO_3394 = ((1200, 800), (800, 600), (600, 400), (400, 300), (300, 200), (200, 150))


def fit_in_box(box: tuple[int, int, int], item: tuple[int, int, int],
               upright: bool = False) -> tuple[int, str]:
    """Most `item`s that fit inside `box`, trying every orientation."""
    best = (0, "does not fit")
    for il, iw, ih in orientations(*item, upright):
        layer = layer_pack(box[0], box[1], il, iw)
        if not layer.count:
            continue
        high = stack_count(box[2], ih)
        n = layer.count * high
        if n > best[0]:
            best = (n, f"{layer.count} per layer x {high} high, placed "
                       f"{il} x {iw} x {ih} mm")
    return best


def density_thresholds() -> list[tuple[str, float]]:
    """kg/m3 at which each container runs out of payload before cube."""
    return sorted(
        ((u.key, u.payload_kg / u.cube_m3) for u in UNITS.values() if u.cube_m3),
        key=lambda t: t[1],
    )


# --------------------------------------------------------------------------- #
# carton permutations
# --------------------------------------------------------------------------- #

@dataclass
class CartonOption:
    per_carton: int
    arrangement: tuple[int, int, int]
    unit_placed: tuple[int, int, int]
    ext: tuple[int, int, int]
    carton_kg: float
    fit: PalletFit
    per_container: int
    container: Unit

    @property
    def cartons_per_pallet(self) -> int:
        return self.fit.per_pallet

    @property
    def units_per_pallet(self) -> int:
        return self.fit.per_pallet * self.per_carton

    def as_dict(self) -> dict:
        return {
            "units_per_carton": self.per_carton,
            "arrangement": "x".join(str(n) for n in self.arrangement),
            "unit_placed_as": "x".join(str(n) for n in self.unit_placed),
            "carton_ext_mm": "x".join(str(n) for n in self.ext),
            "carton_kg": round(self.carton_kg, 2),
            "cartons_per_pallet": self.cartons_per_pallet,
            "units_per_pallet": self.units_per_pallet,
            "deck_utilisation": round(self.fit.deck_util, 4),
            "build_height_mm": self.fit.build_h,
            "units_per_container": self.per_container,
            "container": self.container.key,
        }


def carton_options(
    unit_dims: tuple[int, int, int], counts: list[int], *, wall: int = 5,
    unit_kg: float = 0.0, carton_tare: float = 0.5, pallet: Pallet,
    container: Unit, max_carton_kg: float = 20.0, max_carton_mm: int = 800,
    max_height: int = 1800, upright: bool = True, clearance: int = DEFAULT_CLEARANCE,
    tiers: str | int = 1,
) -> list[CartonOption]:
    """Every sensible master carton for these units, ranked by container load.

    Enumerates (nx, ny, nz) arrangements of each requested pack count over each
    distinct orientation of the unit, adds the box wall, drops anything past the
    handling limits, then costs each survivor out to a pallet and a container.
    """
    seen: dict[tuple, CartonOption] = {}
    for count in counts:
        for nx in range(1, count + 1):
            if count % nx:
                continue
            rest = count // nx
            for ny in range(1, rest + 1):
                if rest % ny:
                    continue
                nz = rest // ny
                for ul, uw, uh in orientations(*unit_dims, upright):
                    ext = (nx * ul + 2 * wall, ny * uw + 2 * wall, nz * uh + 2 * wall)
                    if max(ext) > max_carton_mm:
                        continue
                    kg = count * unit_kg + carton_tare
                    if unit_kg and kg > max_carton_kg:
                        continue
                    # A carton is upright once packed: the pack arrangement has
                    # already chosen which way up the units sit inside it.
                    fit = fit_pallet(pallet, ext, max_height=max_height,
                                     unit_kg=kg, upright=True)
                    if not fit.per_pallet:
                        continue
                    load = load_palletised(container, fit, clearance=clearance,
                                           unit_kg=kg, tiers=tiers)
                    opt = CartonOption(
                        per_carton=count, arrangement=(nx, ny, nz),
                        unit_placed=(ul, uw, uh), ext=ext, carton_kg=kg, fit=fit,
                        per_container=load.units_total * count, container=container,
                    )
                    key = (tuple(sorted(ext)), count)
                    prev = seen.get(key)
                    if prev is None or opt.per_container > prev.per_container:
                        seen[key] = opt
    # Ties on container load are common. Break them towards fuller decks and then
    # towards bigger packs: same load, fewer cartons to buy, label and handle.
    return sorted(seen.values(),
                  key=lambda o: (-o.per_container, -o.fit.deck_util, -o.per_carton))


# --------------------------------------------------------------------------- #
# cost
# --------------------------------------------------------------------------- #

@dataclass
class Quote:
    basis: str
    freight: float
    chargeable: str
    per_unit_freight: float
    goods: float
    duty: float
    other: float
    landed: float
    qty: int

    @property
    def per_unit_landed(self) -> float:
        return self.landed / self.qty if self.qty else 0.0

    @property
    def freight_pct(self) -> float:
        return self.freight / self.goods if self.goods else 0.0

    def as_dict(self) -> dict:
        return {
            "basis": self.basis, "chargeable": self.chargeable,
            "freight": round(self.freight, 2),
            "freight_per_unit": round(self.per_unit_freight, 4),
            "goods": round(self.goods, 2), "duty": round(self.duty, 2),
            "other": round(self.other, 2), "landed_total": round(self.landed, 2),
            "landed_per_unit": round(self.per_unit_landed, 4),
            "freight_pct_of_goods": round(self.freight_pct, 4),
        }


def tier_price(qty: int, tiers: list[tuple[int, float]], unit_price: float | None) -> float:
    """Unit price for qty from a break list [(min_qty, price), ...]."""
    applicable = [p for q, p in sorted(tiers) if qty >= q]
    if applicable:
        return applicable[-1]
    # Below every break: a stated unit price wins, otherwise the lowest break is
    # the only figure available and is flagged as such by the caller.
    if unit_price is not None:
        return unit_price
    return sorted(tiers)[0][1] if tiers else 0.0


def chargeable_weight(cbm: float, actual_kg: float, divisor: float) -> tuple[float, str]:
    volumetric = cbm * divisor
    if volumetric >= actual_kg:
        return volumetric, f"{volumetric:,.0f} kg volumetric ({cbm:.2f} m3 x {divisor:g})"
    return actual_kg, f"{actual_kg:,.0f} kg actual"


# --------------------------------------------------------------------------- #
# CLI plumbing
# --------------------------------------------------------------------------- #

def parse_dims(text: str, unit: str = "mm") -> tuple[int, int, int]:
    parts = [p for p in text.lower().replace("×", "x").replace("*", "x").split("x") if p]
    if len(parts) != 3:
        raise SystemExit(f"--dims wants LxWxH, got {text!r}")
    scale = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4}[unit]
    vals = [int(round(float(p.strip()) * scale)) for p in parts]
    if min(vals) <= 0:
        raise SystemExit("dimensions must be positive")
    return tuple(vals)  # type: ignore[return-value]


def parse_tiers(text: str) -> str | int:
    return "auto" if text == "auto" else int(text)


def pallet_keys(text: str) -> list[str]:
    if text == "all":
        return list(PALLETS)
    keys = [k.strip() for k in text.split(",")]
    for k in keys:
        if k not in PALLETS:
            raise SystemExit(f"unknown pallet {k!r}; try `units`")
    return keys


def unit_keys(text: str) -> list[str]:
    if text == "all":
        return list(UNITS)
    if text == "sea":
        return [k for k, u in UNITS.items() if u.mode == "sea"]
    keys = [k.strip() for k in text.split(",")]
    for k in keys:
        if k not in UNITS:
            raise SystemExit(f"unknown container {k!r}; try `units`")
    return keys


def add_product_args(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--dims", required=True, metavar="LxWxH",
                    help="external dimensions of the thing being loaded")
    ap.add_argument("--dim-units", default="mm", choices=("mm", "cm", "m", "in"))
    ap.add_argument("--weight", type=float, default=0.0, metavar="KG",
                    help="gross weight of one unit; omit to skip weight checks")
    ap.add_argument("--nesting", type=float, default=0.0, metavar="RATIO",
                    help="0.75 means a nested unit adds 25%% of its height "
                         "(empty crates, buckets); default 0 = plain stack")
    ap.add_argument("--any-orientation", action="store_true",
                    help="allow the product on its side or end; default keeps "
                         "the stated height vertical")


def emit(payload: dict, as_json: bool, text: str) -> None:
    if as_json:
        json.dump(payload, sys.stdout, indent=2)
        print()
    else:
        print(text)


def pct(x: float) -> str:
    return f"{x * 100:.0f}%"


# --------------------------------------------------------------------------- #
# subcommands
# --------------------------------------------------------------------------- #

def cmd_units(a) -> None:
    if a.json:
        json.dump({
            "pallets": [p.__dict__ for p in PALLETS.values()],
            "containers": [u.__dict__ for u in UNITS.values()],
        }, sys.stdout, indent=2)
        print()
        return
    print("Pallet standards\n")
    print(f"{'key':<9} {'footprint':<13} {'deck':>4} {'tare':>6}  standard")
    for p in PALLETS.values():
        print(f"{p.key:<9} {f'{p.l} x {p.w}':<13} {p.deck:>4} {p.tare_kg:>6.1f}  "
              f"{p.standard} [{p.provenance}]")
    print("\nTransport units\n")
    print(f"{'key':<11} {'internal (mm)':<22} {'door h':>6} {'cube':>6} "
          f"{'payload':>8}")
    for u in UNITS.values():
        print(f"{u.key:<11} {f'{u.int_l} x {u.int_w} x {u.int_h}':<22} "
              f"{u.door_h:>6} {u.cube_m3:>6.1f} {u.payload_kg:>8.0f}  "
              f"[{u.provenance}]")
    print("\nProvenance: specified = fixed by the standard; typical / "
          "carrier-typical = common build,\nverify before planning; indicative = "
          "varies by make, always verify. Notes in data/*.csv.")


def cmd_pallet(a) -> None:
    dims = parse_dims(a.dims, a.dim_units)
    fits = [
        fit_pallet(PALLETS[k], dims, max_height=a.max_height, unit_kg=a.weight,
                   nesting=a.nesting, upright=not a.any_orientation,
                   overhang=a.overhang, max_layers=a.max_layers,
                   max_pallet_kg=a.max_pallet_weight)
        for k in pallet_keys(a.pallet)
    ]
    fits.sort(key=lambda f: -f.per_pallet)
    unit_cbm = dims[0] * dims[1] * dims[2] / 1e9
    payload = {
        "unit_mm": {"l": dims[0], "w": dims[1], "h": dims[2]},
        "unit_cube_m3": round(unit_cbm, 4), "unit_kg": a.weight,
        "max_build_height_mm": a.max_height, "nesting": a.nesting,
        "fits": [f.as_dict() for f in fits],
    }
    lines = [
        f"{dims[0]} x {dims[1]} x {dims[2]} mm"
        + (f", {a.weight} kg" if a.weight else "")
        + f"  ->  {unit_cbm:.4f} m3 each"
        + (f", nesting {a.nesting:.0%}" if a.nesting else ""),
        f"max build height {a.max_height} mm gross, including the deck"
        + (f", {a.overhang} mm overhang allowed" if a.overhang else ""),
        "",
        f"{'pallet':<9} {'per layer':>9} {'layers':>7} {'per pallet':>11} "
        f"{'build':>7} {'gross':>8} {'deck':>5}  limited by",
    ]
    for f in fits:
        if not f.per_pallet:
            lines.append(f"{f.pallet.key:<9} {'-':>9} {'-':>7} {'does not fit':>11}")
            continue
        lines.append(
            f"{f.pallet.key:<9} {f.per_layer:>9} {f.layers:>7} {f.per_pallet:>11} "
            f"{f.build_h:>6} {f.gross_kg:>7.1f} {pct(f.deck_util):>5}  {f.binding}"
            + ("  [pinwheel]" if f.pattern == "pinwheel" else "")
        )
    best = fits[0] if fits and fits[0].per_pallet else None
    if not best:
        lines += [
            "",
            f"Nothing fits. A {dims[0]} x {dims[1]} mm footprint is larger than "
            f"every deck offered, or {dims[2]} mm is taller than the "
            f"{a.max_height} mm build limit.",
            "Try --any-orientation if it can travel on its side, --overhang if "
            "the buyer allows it, a taller --max-height, or treat it as "
            "out-of-gauge cargo on a flat rack.",
        ]
    if best:
        lines += [
            "",
            f"Best: {best.pallet.label} - {best.per_layer} per layer x "
            f"{best.layers} layer{'s' if best.layers > 1 else ''} = "
            f"{best.per_pallet} units, {best.build_h} mm gross, "
            f"{best.volume_m3:.2f} m3 of pallet space.",
        ]
        if best.deck_util < 0.85:
            lines.append(
                f"Deck utilisation is only {pct(best.deck_util)} - freight is "
                f"charged on the footprint, so the empty deck is paid for. Check "
                f"whether a different carton module tiles this pallet ("
                f"`options`).")
        if any(f.pattern == "pinwheel" for f in fits):
            lines.append("Pinwheel layers need the loader to follow the pattern; "
                         "put the placement diagram in the packing instruction.")
    emit(payload, a.json, "\n".join(lines))


def cmd_container(a) -> None:
    dims = parse_dims(a.dims, a.dim_units)
    pal = PALLETS[pallet_keys(a.pallet)[0]]
    fit = fit_pallet(pal, dims, max_height=a.max_height, unit_kg=a.weight,
                     nesting=a.nesting, upright=not a.any_orientation,
                     overhang=a.overhang)
    loads: list[Load] = []
    for k in unit_keys(a.container):
        u = UNITS[k]
        if a.method in ("palletised", "both"):
            loads.append(load_palletised(
                u, fit, clearance=a.clearance, unit_kg=a.weight,
                tiers=parse_tiers(a.tiers), derate=a.pallet_derate))
        if a.method in ("loose", "both"):
            loads.append(load_loose(
                u, dims, clearance=a.clearance, unit_kg=a.weight,
                nesting=a.nesting, upright=not a.any_orientation,
                derate=a.derate))
    unit_cbm = dims[0] * dims[1] * dims[2] / 1e9
    payload = {
        "unit_mm": {"l": dims[0], "w": dims[1], "h": dims[2]},
        "unit_cube_m3": round(unit_cbm, 4), "unit_kg": a.weight,
        "pallet": fit.as_dict(), "loads": [l.as_dict() for l in loads],
    }
    lines = [
        f"{dims[0]} x {dims[1]} x {dims[2]} mm"
        + (f", {a.weight} kg" if a.weight else "") + f"  ->  {unit_cbm:.4f} m3 each",
        f"pallet basis: {fit.pallet.label}, {fit.per_pallet} per pallet "
        f"({fit.per_layer} x {fit.layers}) at {fit.build_h} mm gross"
        if fit.per_pallet else f"pallet basis: does not fit {fit.pallet.label}",
        f"clearance {a.clearance} mm along the length; loose derate {a.derate:.0%}",
        "",
        f"{'container':<11} {'method':<11} {'units':>7} {'cube':>6} {'payload':>8}  layout",
    ]
    for l in loads:
        lines.append(
            f"{l.unit.key:<11} {l.method:<11} {l.units_total:>7} "
            f"{pct(l.cube_util):>6} {pct(l.payload_util):>8}  {l.detail}")
        for n in l.notes:
            lines.append(f"{'':<11} {'':<11} {'':>7} {'':>6} {'':>8}  ! {n}")
    if a.quantity:
        lines += ["", f"For an order of {a.quantity:,} units:"]
        for l in loads:
            if not l.units_total:
                continue
            share = a.quantity / l.units_total
            if share > 1.02:
                n = math.ceil(share)
                verdict = (f"{n} containers, the last one "
                           f"{pct(share - (n - 1))} full")
            elif share >= 0.9:
                verdict = "one container, effectively full"
            elif share >= 0.7:
                verdict = "one container, shipping some air"
            else:
                verdict = "too little for FCL - price it as LCL groupage too"
            lines.append(f"  {l.unit.key:<11} {l.method:<11} "
                         f"{share:>6.2f} x container - {verdict}")
    lines += ["", "Palletised figures are exact geometry: the floor plan times the "
              "pallet build.", "Loose figures are geometry less the derate - they "
              "assume a loader who fills every gap."]
    emit(payload, a.json, "\n".join(lines))


def cmd_options(a) -> None:
    dims = parse_dims(a.dims, a.dim_units)
    counts = sorted({int(c) for c in a.per_carton.split(",")})
    pal = PALLETS[pallet_keys(a.pallet)[0]]
    con = UNITS[unit_keys(a.container)[0]]
    opts = carton_options(
        dims, counts, wall=a.wall, unit_kg=a.weight, carton_tare=a.carton_tare,
        pallet=pal, container=con, max_carton_kg=a.max_carton_weight,
        max_carton_mm=a.max_carton_dim, max_height=a.max_height,
        upright=not a.any_orientation, clearance=a.clearance,
        tiers=parse_tiers(a.tiers))
    opts = opts[:a.top]
    payload = {
        "unit_mm": {"l": dims[0], "w": dims[1], "h": dims[2]},
        "pallet": pal.key, "container": con.key, "wall_mm": a.wall,
        "options": [o.as_dict() for o in opts],
    }
    lines = [
        f"unit {dims[0]} x {dims[1]} x {dims[2]} mm"
        + (f", {a.weight} kg each" if a.weight else "")
        + f"; {a.wall} mm carton wall",
        f"on {pal.label} to {a.max_height} mm, into a {con.label}",
        f"limits: carton <= {a.max_carton_weight} kg and <= {a.max_carton_dim} mm "
        f"on any side",
        "",
        f"{'per ctn':>7} {'arrangement':<12} {'carton ext (mm)':<20} {'kg':>6} "
        f"{'ctn/plt':>7} {'units/plt':>9} {'deck':>5} {'build':>6} {'units/' + con.key:>12}",
    ]
    for o in opts:
        lines.append(
            f"{o.per_carton:>7} {'x'.join(map(str, o.arrangement)):<12} "
            f"{'x'.join(map(str, o.ext)):<20} {o.carton_kg:>6.2f} "
            f"{o.cartons_per_pallet:>7} {o.units_per_pallet:>9} "
            f"{pct(o.fit.deck_util):>5} {o.fit.build_h:>6} {o.per_container:>12}")
    if opts:
        top = opts[0]
        lines += [
            "",
            f"Best load: {top.per_carton} per carton as "
            f"{'x'.join(map(str, top.arrangement))} -> "
            f"{'x'.join(map(str, top.ext))} mm, {top.per_container:,} units per "
            f"{con.key} at {pct(top.fit.deck_util)} deck utilisation.",
            "Ranking is by units per container only. Weigh it against carton cost, "
            "shelf pack, the buyer's minimum order and what the packer can "
            "actually run before committing.",
        ]
    else:
        lines.append("No carton in the requested pack counts clears the limits. "
                     "Raise --max-carton-weight / --max-carton-dim, or try other "
                     "counts.")
    emit(payload, a.json, "\n".join(lines))


def cmd_cost(a) -> None:
    # --- how many units are we shipping, and in what --------------------------
    per_container = a.units_per_container
    load: Load | None = None
    fit: PalletFit | None = None
    dims = parse_dims(a.dims, a.dim_units) if a.dims else None
    con = UNITS[unit_keys(a.container)[0]] if a.container else None

    if per_container is None and dims and con:
        fit = fit_pallet(PALLETS[pallet_keys(a.pallet)[0]], dims,
                         max_height=a.max_height, unit_kg=a.weight,
                         nesting=a.nesting, upright=not a.any_orientation)
        if a.method == "loose":
            load = load_loose(con, dims, clearance=a.clearance, unit_kg=a.weight,
                              nesting=a.nesting, upright=not a.any_orientation,
                              derate=a.derate)
        else:
            load = load_palletised(con, fit, clearance=a.clearance,
                                   unit_kg=a.weight, tiers=parse_tiers(a.tiers))
        per_container = load.units_total

    qty = a.units or per_container
    if not qty:
        raise SystemExit("need --units, or --dims plus --container so the load "
                         "can be computed")

    unit_cbm = (dims[0] * dims[1] * dims[2] / 1e9) if dims else a.unit_cbm
    if unit_cbm is None:
        raise SystemExit("need --dims or --unit-cbm to work out volume")

    # Shipped volume: on pallets you pay for the pallet's footprint and build
    # height, air included. Loose, you pay for the cartons.
    if a.method != "loose" and fit and fit.per_pallet:
        n_pallets = math.ceil(qty / fit.per_pallet)
        full, remainder = divmod(qty, fit.per_pallet)
        cbm = 0.0
        for units_on in ([fit.per_pallet] * full + ([remainder] if remainder else [])):
            layers = math.ceil(units_on / fit.per_layer)
            h = fit.pallet.deck + column_height(layers, fit.footprint[2], a.nesting)
            cbm += fit.pallet.l * fit.pallet.w * h / 1e9
        volume_basis = (f"{n_pallets} x {fit.pallet.label} built to "
                        f"{fit.build_h} mm (last pallet short)")
    else:
        n_pallets = 0
        cbm = qty * unit_cbm
        volume_basis = f"{qty:,} cartons at {unit_cbm:.4f} m3"

    actual_kg = qty * a.weight + n_pallets * (fit.pallet.tare_kg if fit else 0.0)
    divisor = a.divisor if a.divisor else DIVISORS[a.mode]

    # --- goods --------------------------------------------------------------
    tiers = []
    for spec in (a.price_for or []):
        for part in spec.split(","):
            q, _, p = part.partition("@")
            if not p:
                raise SystemExit(f"--price-for wants QTY@PRICE, got {part!r}")
            tiers.append((int(q), float(p)))
    unit_price = tier_price(qty, tiers, a.unit_price)
    goods = a.total_goods if a.total_goods else qty * unit_price

    # --- freight, one row per basis given -----------------------------------
    quotes: list[Quote] = []

    def add(basis: str, freight: float, chargeable: str) -> None:
        freight = max(freight, a.min_charge or 0.0)
        duty_base = goods + freight if a.duty_base == "cif" else goods
        duty = duty_base * (a.duty_pct / 100.0) if a.duty_pct else 0.0
        landed = goods + freight + duty + a.other
        quotes.append(Quote(basis, freight, chargeable, freight / qty, goods, duty,
                            a.other, landed, qty))

    if a.per_container is not None:
        if not per_container:
            raise SystemExit("--per-container needs a load: pass --dims plus "
                             "--container, or --units-per-container")
        n = math.ceil(qty / per_container)
        add(f"{n} x {con.key if con else 'container'} at {a.per_container:,.2f}",
            n * a.per_container,
            f"{n} container{'s' if n > 1 else ''} ({per_container:,} units each)")
    if a.per_cbm is not None:
        billed = max(cbm, a.min_cbm or 0.0)
        add(f"{a.per_cbm:,.2f} per m3", billed * a.per_cbm,
            f"{billed:.2f} m3 billed ({volume_basis})")
    if a.per_pallet is not None:
        n = n_pallets or math.ceil(qty * unit_cbm / 1.5)
        add(f"{n} pallets at {a.per_pallet:,.2f}", n * a.per_pallet,
            f"{n} pallet{'s' if n > 1 else ''}")
    if a.per_kg is not None:
        cw, how = chargeable_weight(cbm, actual_kg, divisor)
        add(f"{a.per_kg:,.2f} per kg ({a.mode}, 1 m3 = {divisor:g} kg)",
            cw * a.per_kg, how)
    if a.flat is not None:
        add(f"flat {a.flat:,.2f}", a.flat, "one shipment")
    if not quotes:
        raise SystemExit("give at least one rate: --per-container, --per-cbm, "
                         "--per-pallet, --per-kg or --flat")

    quotes.sort(key=lambda q: q.landed)
    payload = {
        "qty": qty, "unit_price": unit_price, "goods": round(goods, 2),
        "cube_m3": round(cbm, 3), "actual_kg": round(actual_kg, 1),
        "volume_basis": volume_basis, "currency": a.currency,
        "units_per_container": per_container,
        "load": load.as_dict() if load else None,
        "quotes": [q.as_dict() for q in quotes],
    }
    cur = a.currency
    lines = [
        f"{qty:,} units"
        + (f" at {cur} {unit_price:,.2f} each = {cur} {goods:,.2f} goods value"
           if goods else ""),
        f"volume {cbm:.2f} m3 - {volume_basis}",
    ]
    if a.weight:
        lines.append(f"weight {actual_kg:,.0f} kg actual, "
                     f"{cbm * divisor:,.0f} kg volumetric at {divisor:g} kg/m3")
    if load:
        lines.append(f"load    {load.units_total:,} units per {load.unit.key} "
                     f"({load.method}: {load.detail})")
    lines += ["", f"{'basis':<42} {'freight':>12} {'per unit':>10} "
              f"{'% goods':>8} {'landed/unit':>12}"]
    for q in quotes:
        lines.append(
            f"{q.basis:<42} {cur} {q.freight:>9,.2f} {q.per_unit_freight:>10.3f} "
            f"{(pct(q.freight_pct) if goods else '-'):>8} "
            f"{q.per_unit_landed:>12.3f}")
    if a.duty_pct or a.other:
        d = quotes[0]
        lines.append(f"\nCheapest row includes duty {cur} {d.duty:,.2f} "
                     f"({a.duty_pct:g}% on {a.duty_base}) and other charges "
                     f"{cur} {d.other:,.2f}.")

    # LCL / FCL crossover, when both bases were given
    if a.per_cbm is not None and a.per_container is not None and per_container:
        cbm_per_unit = cbm / qty
        cross = math.ceil(a.per_container / (a.per_cbm * cbm_per_unit))
        if cross <= per_container:
            lines.append(
                f"\nCrossover: past ~{cross:,} units the container beats "
                f"{cur} {a.per_cbm:,.2f}/m3 groupage, and it holds "
                f"{per_container:,}. This order is "
                f"{'above' if qty >= cross else 'below'} that line.")
        else:
            lines.append(
                f"\nAt {cur} {a.per_cbm:,.2f}/m3 the container never wins: it "
                f"would take {cross:,} units to break even and only "
                f"{per_container:,} fit. Ship groupage.")
    lines.append("\nRates are yours, not this tool's - it only divides them by a "
                 "load. Duty and VAT treatment vary by country and HS code; "
                 "confirm with a broker.")
    emit(payload, a.json, "\n".join(lines))


def cmd_verify(a) -> None:
    """Cross-check what a product listing claims before computing anything on it.

    Listings are wrong in a small number of predictable ways: product dimensions
    where the carton was meant, the internal cavity where the external was meant,
    centimetres read as millimetres, net weight labelled gross, a pack count that
    does not physically fit. Each one silently changes a container quantity by
    tens of percent, and none of them announce themselves.
    """
    # Listings mix units freely -- the product in millimetres in the spec table,
    # the carton in centimetres in the packaging block -- so each figure carries
    # its own unit rather than sharing one flag.
    pkg = parse_dims(a.package, a.dim_units)
    unit_units = a.unit_dim_units or a.dim_units
    unit = parse_dims(a.unit, unit_units) if a.unit else None
    findings: list[tuple[str, str]] = []          # (severity, message)

    def flag(sev: str, msg: str) -> None:
        findings.append((sev, msg))

    # --- external vs internal ------------------------------------------------
    if a.internal:
        inner = pkg
        outer = tuple(d + 2 * a.wall for d in pkg)
        flag("note", f"treating {pkg[0]} x {pkg[1]} x {pkg[2]} mm as the internal "
                     f"cavity, so the external is about {outer[0]} x {outer[1]} x "
                     f"{outer[2]} mm at {a.wall} mm walls - freight is charged on "
                     f"the external figure")
    else:
        outer = pkg
        inner = tuple(max(d - 2 * a.wall, 0) for d in pkg)

    cbm = outer[0] * outer[1] * outer[2] / 1e9
    unit_cbm = unit[0] * unit[1] * unit[2] / 1e9 if unit else None

    # --- unit-of-measure sanity ---------------------------------------------
    if max(outer) < 100:
        flag("error", f"the largest side is {max(outer)} mm. A carton that small "
                      f"is unlikely - these are probably centimetres. Re-run with "
                      f"--dim-units cm, which would make it "
                      f"{max(outer) * 10} mm.")
    elif max(outer) > 3000:
        flag("check", f"the largest side is {max(outer)} mm ({max(outer) / 1000:.1f} m). "
                      f"That exceeds a container door - confirm the units, and if "
                      f"correct treat it as out-of-gauge cargo.")
    if min(outer) < 20:
        flag("error", f"the smallest side is {min(outer)} mm - check the units.")

    # --- stated volume ------------------------------------------------------
    if a.stated_cbm:
        diff = abs(cbm - a.stated_cbm) / a.stated_cbm
        if diff <= 0.02:
            flag("ok", f"stated volume {a.stated_cbm:.4f} m3 matches the "
                       f"dimensions ({cbm:.4f} m3).")
        else:
            ratio = a.stated_cbm / cbm
            hint = ""
            for factor, why in ((1000, "the listing may be quoting litres as m3"),
                                (1 / 1000, "the listing may be quoting m3 as litres")):
                if abs(ratio - factor) / factor < 0.1:
                    hint = f" - {why}"
            flag("check", f"stated volume {a.stated_cbm:.4f} m3 but the dimensions "
                          f"give {cbm:.4f} m3, {diff:.0%} apart{hint}. One of the "
                          f"two figures is for something else - ask which.")

    # --- weight -------------------------------------------------------------
    if a.gross_weight and a.net_weight:
        if a.net_weight > a.gross_weight:
            flag("error", f"net {a.net_weight} kg exceeds gross "
                          f"{a.gross_weight} kg - the two are swapped.")
        # A corrugated master carton is a few hundred grams, so a small absolute
        # difference is normal. Only a difference near zero says the 'gross'
        # figure never had packaging in it.
        elif a.gross_weight - a.net_weight < max(0.1, 0.01 * a.gross_weight):
            flag("check", f"gross {a.gross_weight} kg is barely above net "
                          f"{a.net_weight} kg, so the packaging is unaccounted "
                          f"for. The 'gross' figure may actually be net, which "
                          f"understates the payload.")
    if a.gross_weight:
        density = a.gross_weight / cbm
        flag("info", f"density {density:,.0f} kg/m3 gross.")
        if density < 30:
            flag("check", f"{density:,.0f} kg/m3 is very light even for packaging. "
                          f"A common cause is a weight quoted per unit against "
                          f"dimensions quoted per master carton.")
        elif density > 1500:
            flag("check", f"{density:,.0f} kg/m3 is denser than water. Confirm the "
                          f"weight is per carton and not per pallet.")
        binds = [k for k, t in density_thresholds() if density > t]
        if binds:
            flag("info", f"weight will bind before volume in: "
                         f"{', '.join(binds)}. Those ship part empty.")
        else:
            lightest = density_thresholds()[0]
            flag("info", f"volume binds everywhere - the first container to run "
                         f"out of payload is {lightest[0]} at "
                         f"{lightest[1]:,.0f} kg/m3.")
        if a.gross_weight > a.max_carton_weight:
            flag("check", f"{a.gross_weight} kg per carton is over the "
                          f"{a.max_carton_weight:g} kg handling limit - expect "
                          f"two-person handling or a repack.")

    # --- does the claimed pack physically fit -------------------------------
    if unit and a.per_carton:
        capacity, how = fit_in_box(inner, unit, upright=a.upright)
        if capacity >= a.per_carton:
            flag("ok", f"{a.per_carton} units fit the {inner[0]} x {inner[1]} x "
                       f"{inner[2]} mm cavity - it holds up to {capacity} "
                       f"({how}).")
        else:
            flag("error", f"{a.per_carton} units do NOT fit: the cavity holds at "
                          f"most {capacity} ({how}). Either the carton is bigger "
                          f"than stated, the unit is smaller, or the pack count is "
                          f"for a different carton.")
        if unit_cbm:
            fill = a.per_carton * unit_cbm / cbm
            flag("info", f"packing efficiency {fill:.0%} - "
                         f"{a.per_carton} x {unit_cbm:.4f} m3 in a {cbm:.4f} m3 "
                         f"carton.")
            if fill > 1.0:
                flag("error", f"{a.per_carton} units come to {fill:.1f}x the "
                              f"carton's own volume, so no arrangement can work. "
                              f"Check the units on each figure ({a.dim_units} for "
                              f"the carton, {unit_units} for the product) before "
                              f"anything else - a product quoted in millimetres "
                              f"against a carton in centimetres looks exactly "
                              f"like this.")
            elif fill > 0.95:
                flag("check", f"{fill:.0%} fill leaves no room for walls, dividers "
                              f"or void fill. The stated carton is probably the "
                              f"internal cavity - ask for the external.")
            elif fill < 0.5:
                flag("check", f"over half the carton is air. Freight is charged on "
                              f"the carton, so this is paid for on every unit - "
                              f"worth running `options` for a better pack.")
    elif unit and unit_cbm:
        if unit_cbm > cbm:
            flag("error", f"the product ({unit_cbm:.4f} m3) is larger than its "
                          f"carton ({cbm:.4f} m3) - the two figures are swapped or "
                          f"one is per-set.")
        else:
            flag("note", "no --per-carton given, so the pack claim was not "
                         "checked. Ask how many units are in a carton; it is the "
                         "figure most often missing from a listing.")

    # --- how the footprint sits on a deck -----------------------------------
    pal = PALLETS[pallet_keys(a.pallet)[0]]
    layer = layer_pack(pal.l, pal.w, outer[0], outer[1])
    if layer.count:
        flag("info", f"{layer.count} per layer on a {pal.label} at "
                     f"{layer.util:.0%} deck utilisation ({layer.pattern}).")
        if layer.util < 0.85:
            # Suggest the module nearest this footprint in area, not the one with
            # the highest piece count -- nobody repacks a 550 mm carton into a
            # 200 x 150 one, and a same-count module at a fuller deck is the real
            # win: same freight, more product in it.
            area = outer[0] * outer[1]
            better = [
                (abs(ml * mw - area), ml, mw, cand)
                for ml, mw in ISO_3394
                for cand in [layer_pack(pal.l, pal.w, ml, mw)]
                if cand.util > layer.util + 0.05
            ]
            if better:
                _, ml, mw, cand = min(better, key=lambda t: t[0])
                lever = ("the same pieces per layer on a full deck, so a bigger "
                         "carton ships for the same freight"
                         if cand.count == layer.count else
                         f"{cand.count} per layer against {layer.count}")
                flag("check", f"{layer.util:.0%} of the deck is doing work. A "
                              f"{ml} x {mw} mm footprint would give {cand.util:.0%} "
                              f"- {lever}. If the carton is not yet fixed, that is "
                              f"the cheapest change available.")
    else:
        flag("check", f"the carton does not fit a {pal.label} deck at all.")

    order = {"error": 0, "check": 1, "ok": 2, "info": 3, "note": 4}
    findings.sort(key=lambda f: order.get(f[0], 5))
    errors = sum(1 for s, _ in findings if s == "error")
    checks = sum(1 for s, _ in findings if s == "check")

    payload = {
        "package_external_mm": {"l": outer[0], "w": outer[1], "h": outer[2]},
        "package_internal_mm": {"l": inner[0], "w": inner[1], "h": inner[2]},
        "carton_cbm": round(cbm, 4),
        "unit_mm": ({"l": unit[0], "w": unit[1], "h": unit[2]} if unit else None),
        "unit_cbm": round(unit_cbm, 5) if unit_cbm else None,
        "per_carton": a.per_carton,
        "gross_kg": a.gross_weight or None,
        "density_kg_m3": round(a.gross_weight / cbm, 1) if a.gross_weight else None,
        "errors": errors, "checks": checks,
        "findings": [{"severity": s, "message": m} for s, m in findings],
    }
    verdict = ("do not compute on these figures yet" if errors else
               "usable, with the queries below" if checks else
               "consistent")
    lines = [
        f"carton external {outer[0]} x {outer[1]} x {outer[2]} mm = {cbm:.4f} m3"
        + (f", {a.gross_weight} kg gross" if a.gross_weight else ""),
    ]
    if unit:
        lines.append(f"product        {unit[0]} x {unit[1]} x {unit[2]} mm"
                     + (f", {a.per_carton} per carton" if a.per_carton else ""))
    lines += ["", f"verdict: {verdict}"
                  f" ({errors} error{'s' if errors != 1 else ''}, "
                  f"{checks} to check)", ""]
    for sev, msg in findings:
        lines.append(f"  [{sev:<5}] {msg}")
    lines += [
        "",
        "Next, on the external carton figure:",
        f"  freight.py pallet    --dims {outer[0]}x{outer[1]}x{outer[2]}"
        + (f" --weight {a.gross_weight}" if a.gross_weight else ""),
        f"  freight.py container --dims {outer[0]}x{outer[1]}x{outer[2]}"
        + (f" --weight {a.gross_weight}" if a.gross_weight else "")
        + " --container 20gp,40hc",
    ]
    if errors:
        lines.append("")
        lines.append("Resolve the errors first. A container quantity computed on "
                     "figures that contradict each other is worse than no figure, "
                     "because it looks like one.")
    emit(payload, a.json, "\n".join(lines))


def cmd_selftest(a) -> None:
    """Published figures the packer has to reproduce, plus geometry invariants."""
    checks: list[tuple[str, object, object]] = []

    def chk(name, got, want):
        checks.append((name, got, want))

    eur1, cn, asia, au = PALLETS["eur1"], PALLETS["cn"], PALLETS["asia"], PALLETS["au"]
    gp20, gp40, hc40 = UNITS["20gp"], UNITS["40gp"], UNITS["40hc"]
    trailer = UNITS["eutrailer"]

    def pal_in(u: Unit, p: Pallet, clearance: int) -> int:
        return layer_pack(u.int_l - clearance, u.int_w, p.l, p.w,
                          allow_pinwheel=False).count

    # Pallets per container: the numbers the trade quotes, lane-planned.
    chk("EUR-1 in a 20 ft, no clearance", pal_in(gp20, eur1, 0), 11)
    chk("EUR-1 in a 40 ft, no clearance", pal_in(gp40, eur1, 0), 25)
    chk("EUR-1 in a 40 ft, 50 mm clearance", pal_in(gp40, eur1, 50), 23)
    chk("EUR-1 on a 13.6 m trailer", pal_in(trailer, eur1, 50), 33)
    chk("CN 1200x1000 in a 20 ft", pal_in(gp20, cn, 50), 9)
    chk("CN 1200x1000 in a 40 ft", pal_in(gp40, cn, 50), 20)
    chk("Asia 1100x1100 in a 20 ft", pal_in(gp20, asia, 50), 10)
    chk("AU 1165x1165 in a 20 ft", pal_in(gp20, au, 50), 10)
    chk("AU 1165x1165 in a 40 ft", pal_in(gp40, au, 50), 20)
    # Offset rows beat lanes by one on this footprint. Loadable, but only off a
    # diagram, so it is a note in the output rather than the planning figure.
    chk("CN 1200x1000 in a 20 ft, mixed plan",
        layer_pack(gp20.int_l - 50, gp20.int_w, 1200, 1000).count, 10)

    # ISO 3394 modules on a deck.
    chk("600x400 on a EUR-1", layer_pack(1200, 800, 600, 400).count, 4)
    chk("400x300 on a EUR-1", layer_pack(1200, 800, 400, 300).count, 8)
    chk("600x400 on a CN 1200x1000", layer_pack(1200, 1000, 600, 400).count, 5)
    chk("600x400 on a GMA 1219x1016", layer_pack(1219, 1016, 600, 400).count, 5)
    # Lanes manage 3 here; the pinwheel is the only way to 4.
    pw = layer_pack(1100, 1100, 600, 400)
    chk("600x400 on an Asia 1100x1100", pw.count, 4)
    chk("...and it needed the pinwheel", pw.pattern, "pinwheel")

    # Stacking and nesting.
    chk("310 mm cartons in a 2393 mm box", stack_count(2393, 310), 7)
    chk("nothing taller than the box", stack_count(2000, 2100), 0)
    chk("10 crates nesting 75%", stack_count(1000, 300, 0.75), 10)
    chk("nested column height", round(column_height(10, 300, 0.75)), 975)

    # Full pipeline: a 600x400x230 crate, EUR-1, 1800 mm build.
    fit = fit_pallet(eur1, (600, 400, 230), max_height=1800, unit_kg=1.9)
    chk("crate per layer", fit.per_layer, 4)
    chk("crate layers under 1800 mm", fit.layers, 7)
    chk("crate per pallet", fit.per_pallet, 28)
    chk("deck fully used", round(fit.deck_util, 3), 1.0)
    load = load_palletised(gp20, fit, unit_kg=1.9)
    chk("crates per 20 ft palletised", load.units_total, 11 * 28)
    # Loose beats palletised by a wide margin on this crate: no deck, no
    # headroom lost under the ceiling, and the floor takes 52 rather than 44.
    floor_52 = layer_pack(gp20.int_l - 50, gp20.int_w, 600, 400).count
    chk("600x400 on a 20 ft floor", floor_52, 52)
    chk("230 mm crates in a 2393 mm box", stack_count(gp20.int_h, 230), 10)
    loose = load_loose(gp20, (600, 400, 230), unit_kg=1.9, derate=0.0)
    chk("crates per 20 ft loose, no derate", loose.units_total, 52 * 10)
    derated = load_loose(gp20, (600, 400, 230), unit_kg=1.9)
    chk("...and 5% derated", derated.units_total, int(520 * 0.95))

    # Weight can bind before volume: 40 kg in a 600x400x230 box.
    heavy = load_loose(hc40, (600, 400, 230), unit_kg=40.0, derate=0.0)
    chk("heavy load is payload limited", heavy.limited_by, "payload")
    chk("heavy load count", heavy.units_total, int(hc40.payload_kg // 40))

    # Chargeable weight picks the larger side.
    chk("air chargeable weight", chargeable_weight(2.0, 100.0, 167.0)[0], 334.0)
    chk("sea chargeable weight", chargeable_weight(1.0, 1500.0, 1000.0)[0], 1500.0)

    # Price breaks.
    chk("price break below first tier", tier_price(100, [(500, 3.9), (1000, 3.6)], 4.2), 4.2)
    chk("price break at 500", tier_price(500, [(500, 3.9), (1000, 3.6)], 4.2), 3.9)
    chk("price break at 5000", tier_price(5000, [(500, 3.9), (1000, 3.6)], 4.2), 3.6)

    # Listing verification: the pack-fit check is the one that cannot be eyeballed.
    chk("12 of 190x140x120 fit a 590x390x250 cavity",
        fit_in_box((590, 390, 250), (190, 140, 120))[0], 16)
    chk("6 of 390x290x265 do not fit a 590x390x470 cavity",
        fit_in_box((590, 390, 470), (390, 290, 265))[0], 2)
    chk("upright constraint costs capacity",
        fit_in_box((590, 390, 250), (190, 140, 300), upright=True)[0], 0)
    # Laid flat the 300 mm side runs along the floor: 4 per layer, one layer high.
    chk("...but it fits on its side", fit_in_box((590, 390, 250), (190, 140, 300))[0], 4)
    # A near-miss footprint is worth 25% of the deck: 610x381 is one centimetre
    # longer than a Eurobox and drops a EUR-1 layer from 4 to 3.
    chk("600x400 tiles a EUR-1", layer_pack(1200, 800, 600, 400).count, 4)
    chk("610x381 does not", layer_pack(1200, 800, 610, 381).count, 3)
    thresholds = dict(density_thresholds())
    chk("40hc payload/cube threshold", round(thresholds["40hc"]), 347)
    chk("20gp payload/cube threshold", round(thresholds["20gp"]), 849)

    # Placement validity on the awkward cases.
    for al, aw, il, iw in ((1100, 1100, 600, 400), (1219, 1016, 600, 400),
                           (1200, 800, 400, 300), (1165, 1165, 600, 400)):
        lay = layer_pack(al, aw, il, iw)
        validate_placements(lay.placements, al, aw, il, iw)
    chk("placements validated", True, True)

    failed = [(n, g, w) for n, g, w in checks if g != w]
    for name, got, want in checks:
        flag = "ok  " if got == want else "FAIL"
        print(f"{flag} {name:<42} {got!r}" + ("" if got == want else f" != {want!r}"))
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
    if failed:
        sys.exit(1)


# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="freight.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("units", help="list pallet standards and transport units")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_units)

    p = sub.add_parser("pallet", help="units per pallet")
    add_product_args(p)
    p.add_argument("--pallet", default="all",
                   help="pallet key, comma list, or 'all' (default)")
    p.add_argument("--max-height", type=int, default=1800,
                   help="max gross build height in mm including the deck "
                        "(default 1800; a 20/40 ft door clears 2250)")
    p.add_argument("--overhang", type=int, default=0,
                   help="mm the load may overhang each edge (default 0)")
    p.add_argument("--max-layers", type=int, default=None,
                   help="crush limit: most layers the product will take")
    p.add_argument("--max-pallet-weight", type=float, default=None,
                   help="gross kg limit per pallet")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_pallet)

    p = sub.add_parser("container", help="units per container")
    add_product_args(p)
    p.add_argument("--container", default="20gp,40hc",
                   help="container key, comma list, 'sea', or 'all'")
    p.add_argument("--pallet", default="eur1", help="pallet standard for the "
                   "palletised figure (default eur1)")
    p.add_argument("--method", default="both",
                   choices=("palletised", "loose", "both"))
    p.add_argument("--max-height", type=int, default=1800)
    p.add_argument("--overhang", type=int, default=0)
    p.add_argument("--tiers", default="1",
                   help="pallet tiers: 1 (default), a number, or 'auto' to "
                        "double-stack wherever the height allows")
    p.add_argument("--clearance", type=int, default=DEFAULT_CLEARANCE,
                   help=f"loading slack along the length in mm "
                        f"(default {DEFAULT_CLEARANCE})")
    p.add_argument("--derate", type=float, default=DEFAULT_LOOSE_DERATE,
                   help=f"buffer on the loose figure "
                        f"(default {DEFAULT_LOOSE_DERATE:g} = 5%%)")
    p.add_argument("--pallet-derate", type=float, default=0.0,
                   help="buffer on the palletised figure (default 0 - the floor "
                        "plan is already exact)")
    p.add_argument("--quantity", type=int, default=None,
                   help="order quantity, to report its share of a container")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_container)

    p = sub.add_parser("options", help="rank master-carton permutations")
    add_product_args(p)
    p.add_argument("--per-carton", default="1,2,3,4,6,8,10,12,16,20,24",
                   help="pack counts to try (comma list)")
    p.add_argument("--wall", type=int, default=5,
                   help="carton wall thickness per side in mm (default 5, "
                        "double-wall corrugate)")
    p.add_argument("--carton-tare", type=float, default=0.5,
                   help="empty carton weight in kg (default 0.5)")
    p.add_argument("--max-carton-weight", type=float, default=20.0,
                   help="handling limit in kg (default 20)")
    p.add_argument("--max-carton-dim", type=int, default=800,
                   help="longest allowed carton side in mm (default 800)")
    p.add_argument("--pallet", default="eur1")
    p.add_argument("--container", default="20gp")
    p.add_argument("--max-height", type=int, default=1800)
    p.add_argument("--tiers", default="1")
    p.add_argument("--clearance", type=int, default=DEFAULT_CLEARANCE)
    p.add_argument("--top", type=int, default=12, help="rows to show (default 12)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_options)

    p = sub.add_parser("cost", help="price a shipment against a computed load")
    p.add_argument("--dims", metavar="LxWxH",
                   help="carton dimensions, so the load is computed not assumed")
    p.add_argument("--dim-units", default="mm", choices=("mm", "cm", "m", "in"))
    p.add_argument("--weight", type=float, default=0.0, metavar="KG")
    p.add_argument("--nesting", type=float, default=0.0)
    p.add_argument("--any-orientation", action="store_true")
    p.add_argument("--unit-cbm", type=float, default=None,
                   help="cubic metres per unit, if you have no dimensions")
    p.add_argument("--units", type=int, default=None,
                   help="order quantity (default: one full container)")
    p.add_argument("--units-per-container", type=int, default=None,
                   help="skip the geometry and state the load")
    p.add_argument("--container", default="20gp")
    p.add_argument("--pallet", default="eur1")
    p.add_argument("--method", default="palletised",
                   choices=("palletised", "loose"))
    p.add_argument("--max-height", type=int, default=1800)
    p.add_argument("--tiers", default="1")
    p.add_argument("--clearance", type=int, default=DEFAULT_CLEARANCE)
    p.add_argument("--derate", type=float, default=DEFAULT_LOOSE_DERATE)
    p.add_argument("--per-container", type=float, default=None,
                   help="all-in rate for one container")
    p.add_argument("--per-cbm", type=float, default=None, help="LCL rate per m3")
    p.add_argument("--min-cbm", type=float, default=None,
                   help="minimum billed volume for the LCL rate")
    p.add_argument("--per-pallet", type=float, default=None)
    p.add_argument("--per-kg", type=float, default=None)
    p.add_argument("--flat", type=float, default=None,
                   help="flat charge for the whole shipment")
    p.add_argument("--min-charge", type=float, default=None,
                   help="carrier minimum, applied to every basis")
    p.add_argument("--mode", default="sea", choices=tuple(DIVISORS),
                   help="chargeable-weight regime for --per-kg (default sea)")
    p.add_argument("--divisor", type=float, default=None,
                   help="override the kg-per-m3 volumetric divisor")
    p.add_argument("--unit-price", type=float, default=None)
    p.add_argument("--price-for", action="append", metavar="QTY@PRICE",
                   help="quantity break, repeatable or comma separated "
                        "(e.g. 500@3.90,1000@3.60)")
    p.add_argument("--total-goods", type=float, default=None,
                   help="total goods value, instead of a unit price")
    p.add_argument("--duty-pct", type=float, default=0.0)
    p.add_argument("--duty-base", default="cif", choices=("cif", "goods"),
                   help="duty on goods+freight (cif, default) or goods alone")
    p.add_argument("--other", type=float, default=0.0,
                   help="fixed charges: clearance, delivery, port fees")
    p.add_argument("--currency", default="USD")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_cost)

    p = sub.add_parser("verify", help="cross-check dimensions taken from a listing")
    p.add_argument("--package", required=True, metavar="LxWxH",
                   help="the carton or package dimensions the listing states")
    p.add_argument("--unit", metavar="LxWxH",
                   help="the product's own dimensions, if the listing gives both")
    p.add_argument("--dim-units", default="mm", choices=("mm", "cm", "m", "in"),
                   help="units of --package (default mm)")
    p.add_argument("--unit-dim-units", default=None,
                   choices=("mm", "cm", "m", "in"),
                   help="units of --unit, when the listing states the product in "
                        "different units from the carton (defaults to --dim-units)")
    p.add_argument("--internal", action="store_true",
                   help="the --package figure is the internal cavity, not the "
                        "external carton")
    p.add_argument("--wall", type=int, default=5,
                   help="wall thickness per side in mm, for converting between "
                        "internal and external (default 5)")
    p.add_argument("--per-carton", type=int, default=None,
                   help="units per carton the listing claims")
    p.add_argument("--gross-weight", type=float, default=None, metavar="KG")
    p.add_argument("--net-weight", type=float, default=None, metavar="KG")
    p.add_argument("--stated-cbm", type=float, default=None,
                   help="volume per carton the listing states, to cross-check")
    p.add_argument("--max-carton-weight", type=float, default=20.0)
    p.add_argument("--upright", action="store_true",
                   help="units must stay upright inside the carton")
    p.add_argument("--pallet", default="eur1")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("selftest", help="assert the packer against known figures")
    p.set_defaults(func=cmd_selftest)
    return ap


def main() -> None:
    a = build_parser().parse_args()
    sys.setrecursionlimit(10000)
    a.func(a)


if __name__ == "__main__":
    main()
