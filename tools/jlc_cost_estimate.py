#!/usr/bin/env python3
"""Estimate JLCPCB production cost of a KiCad design at several quantities.

The estimate has three parts:

* Components: live JLCPCB assembly prices (quantity tiers), stock and
  basic/extended status, fetched per LCSC part number from the public
  part-detail endpoint of the JLCPCB parts library.
* Assembly: a fee table (setup, stencil, feeder loading, per-joint fee).
  The defaults are the figures JLCPCB published on 2026-10-09.
* PCB fabrication: totals copied from the JLCPCB quote page if the config
  has them (``[fab.quotes]``), otherwise a rough area-based model.

JLCPCB publishes no quote formula, so only the component part is exact.
Shipping, duties and taxes are not included.

Inputs are the board file (``*.kicad_pcb``) for size, layer count, assembled
sides and solder joints, and the JLCPCB BOM (``production/*/bom.csv`` as
written by the Fabrication Toolkit plugin) for parts and quantities.
A ``cost-estimate.toml`` in the project directory overrides the defaults.

Usage:
    jlc_cost_estimate.py PROJECT_DIR -q 5 25 100 500 1000
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PART_URL = "https://cart.jlcpcb.com/shoppingCart/smtGood/getComponentDetail?componentCode={code}"
PREFERRED_URL = "https://jlcsearch.tscircuit.com/components/list.json?search={code}"
USER_AGENT = "jlc-cost-estimate/1.0"
CACHE_DIR = Path.home() / ".cache" / "jlc-cost-estimate"
CACHE_MAX_AGE_S = 24 * 3600
REQUEST_DELAY_S = 0.4

# Everything here can be overridden in cost-estimate.toml.
DEFAULTS: dict[str, Any] = {
    "assembly": {
        # "auto" picks standard for two-sided boards, economic otherwise.
        "process": "auto",
        # JLCPCB PCBA pricing as published on 2026-10-09.
        "standard": {
            "setup_per_side": 25.56,
            "stencil_per_side": 8.21,
            "loading_fee": {"basic": 1.53, "preferred": 1.53, "extended": 1.53},
            "smt_joint": 0.0016,
            "min_per_board": 0.48,
            "per_order": 0.45,  # "Confirm Parts Placement"
        },
        "economic": {
            "setup_per_side": 8.18,
            "stencil_per_side": 1.53,
            "loading_fee": {"basic": 0.0, "preferred": 0.0, "extended": 3.07},
            "smt_joint": 0.0016,
            "min_per_board": 0.0,
            "per_order": 0.45,
        },
        "tht_joint": 0.0164,
        "tht_per_order": 3.58,
    },
    "fab": {
        # qty (as string key) -> order total in USD, copied from the quote page.
        "quotes": {},
        # Rough placeholder model: total = engineering_fee + area * rate.
        # rate_per_m2 is a list of [minimum order area in m2, USD per m2].
        "model": {
            "2": {"engineering_fee": 8.0, "rate_per_m2": [[0, 70.0], [1, 55.0], [3, 50.0]]},
            "4": {"engineering_fee": 25.0, "rate_per_m2": [[0, 180.0], [1, 140.0], [3, 125.0]]},
            "6": {"engineering_fee": 35.0, "rate_per_m2": [[0, 350.0], [1, 250.0], [3, 220.0]]},
        },
        # Flat extra charges per order, e.g. {"Small-via surcharge" = 70.0}.
        "extras": {},
    },
    # Per-part overrides keyed by LCSC number:
    #   consigned = true      you supply the part, so JLCPCB stock is not checked
    #   unit_price = 0.021    USD per part instead of the JLCPCB price
    #   order_multiple = 3000 reel size, used to report how many reels are needed
    "parts": {},
}


# --------------------------------------------------------------------------
# KiCad board file
# --------------------------------------------------------------------------

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]|[^\s()"]+')


def parse_sexp(text: str) -> list:
    """Parse a KiCad s-expression into nested lists of strings."""
    stack: list[list] = [[]]
    for tok in _TOKEN.findall(text):
        if tok == "(":
            stack.append([])
        elif tok == ")":
            done = stack.pop()
            stack[-1].append(done)
        elif tok[0] == '"':
            stack[-1].append(tok[1:-1].replace('\\"', '"').replace("\\\\", "\\"))
        else:
            stack[-1].append(tok)
    if len(stack) != 1 or not stack[0]:
        raise ValueError("unbalanced s-expression")
    return stack[0][0]


def children(node: list, name: str) -> list[list]:
    return [c for c in node if isinstance(c, list) and c and c[0] == name]


def child(node: list, name: str) -> list | None:
    found = children(node, name)
    return found[0] if found else None


@dataclass
class Footprint:
    side: str  # "top" or "bottom"
    smd_pads: int
    tht_pads: int


@dataclass
class Board:
    width_mm: float
    height_mm: float
    layers: int
    footprints: dict[str, Footprint]

    @property
    def area_m2(self) -> float:
        return self.width_mm * self.height_mm / 1e6


def read_board(path: Path) -> Board:
    root = parse_sexp(path.read_text(encoding="utf-8"))
    layer_table = child(root, "layers") or []
    layers = sum(1 for entry in layer_table[1:] if isinstance(entry, list) and entry[1].endswith(".Cu"))

    xs: list[float] = []
    ys: list[float] = []
    for item in root:
        if not (isinstance(item, list) and item and item[0].startswith("gr_")):
            continue
        layer = child(item, "layer")
        if not layer or layer[1] != "Edge.Cuts":
            continue
        if item[0] == "gr_circle":
            center, end = child(item, "center"), child(item, "end")
            cx, cy = float(center[1]), float(center[2])
            r = math.hypot(float(end[1]) - cx, float(end[2]) - cy)
            xs += [cx - r, cx + r]
            ys += [cy - r, cy + r]
            continue
        points = [child(item, key) for key in ("start", "mid", "end")]
        points += children(child(item, "pts") or [], "xy")
        for point in points:
            if point:
                xs.append(float(point[1]))
                ys.append(float(point[2]))
    if not xs:
        raise ValueError(f"{path}: no board outline on Edge.Cuts")

    footprints: dict[str, Footprint] = {}
    for fp in children(root, "footprint"):
        ref = next((p[2] for p in children(fp, "property") if p[1] == "Reference"), None)
        if ref is None:
            continue
        pad_types = [pad[2] for pad in children(fp, "pad")]
        side = "bottom" if (child(fp, "layer") or ["", "F.Cu"])[1] == "B.Cu" else "top"
        footprints[ref] = Footprint(
            side=side,
            smd_pads=pad_types.count("smd"),
            tht_pads=pad_types.count("thru_hole"),
        )
    return Board(max(xs) - min(xs), max(ys) - min(ys), layers, footprints)


# --------------------------------------------------------------------------
# BOM
# --------------------------------------------------------------------------


@dataclass
class BomLine:
    refs: list[str]
    value: str
    footprint: str
    code: str  # LCSC part number, "" if the line has none

    @property
    def per_board(self) -> int:
        return len(self.refs)


def read_bom(path: Path) -> list[BomLine]:
    lines: list[BomLine] = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            code = next(
                (row[key].strip() for key in ("LCSC Part #", "JLCPCB Part #", "LCSC") if row.get(key)),
                "",
            )
            refs = [r.strip() for r in row["Designator"].split(",") if r.strip()]
            lines.append(BomLine(refs, row.get("Value", ""), row.get("Footprint", ""), code))
    return lines


def find_bom(project: Path) -> Path:
    candidates = sorted(project.glob("production/*/bom.csv"), key=lambda p: p.stat().st_mtime)
    if not candidates:
        raise FileNotFoundError(f"no production/*/bom.csv in {project}; pass --bom")
    return candidates[-1]


def find_board(project: Path) -> Path:
    boards = sorted(project.glob("*.kicad_pcb"))
    if len(boards) != 1:
        raise FileNotFoundError(f"expected one *.kicad_pcb in {project}, found {len(boards)}; pass --pcb")
    return boards[0]


# --------------------------------------------------------------------------
# JLCPCB parts library
# --------------------------------------------------------------------------


@dataclass
class Part:
    code: str
    mpn: str = ""
    library: str = "extended"  # basic | preferred | extended
    stock: int = 0
    min_order: int = 1
    loss_count: int = 0
    loss_ratio: float = 0.0
    tiers: list[tuple[int, float]] = field(default_factory=list)  # (min qty, USD)
    found: bool = True

    def unit_price(self, qty: int) -> float | None:
        price = None
        for start, usd in self.tiers:
            if qty >= start:
                price = usd
        return price


def fetch_json(url: str, cache_key: str, refresh: bool) -> Any:
    cache_file = CACHE_DIR / f"{cache_key}.json"
    if not refresh and cache_file.exists() and time.time() - cache_file.stat().st_mtime < CACHE_MAX_AGE_S:
        return json.loads(cache_file.read_text(encoding="utf-8"))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.load(response)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(data), encoding="utf-8")
    time.sleep(REQUEST_DELAY_S)
    return data


def fetch_part(code: str, want_preferred: bool, refresh: bool) -> Part:
    data = (fetch_json(PART_URL.format(code=code), code, refresh) or {}).get("data")
    if not data:
        return Part(code, found=False)
    part = Part(
        code=code,
        mpn=data.get("componentModelEn") or "",
        library="basic" if data.get("componentLibraryType") == "base" else "extended",
        stock=int(data.get("stockCount") or 0),
        min_order=int(data.get("leastNumber") or 1),
        loss_count=int(data.get("lossNumber") or 0),
        loss_ratio=float(data.get("largeUsageLossRatio") or 0.0),
        tiers=sorted((int(p["startNumber"]), float(p["productPrice"])) for p in data.get("prices") or []),
    )
    if want_preferred and part.library == "extended":
        try:
            hits = fetch_json(PREFERRED_URL.format(code=code), f"{code}-pref", refresh).get("components", [])
        except (urllib.error.URLError, TimeoutError, ValueError):
            hits = []
        if any(f"C{hit.get('lcsc')}" == code and hit.get("is_preferred") for hit in hits):
            part.library = "preferred"
    return part


# --------------------------------------------------------------------------
# Cost model
# --------------------------------------------------------------------------


@dataclass
class LineCost:
    line: BomLine
    part: Part | None
    consigned: bool
    buy: float  # this line's share of the parts bought for the whole order
    unit: float | None
    note: str = ""
    reels: int = 0

    @property
    def total(self) -> float:
        return self.buy * (self.unit or 0.0)


@dataclass
class Estimate:
    qty: int
    lines: list[LineCost]
    components: float
    loading: float
    assembly_fixed: float
    joints: float
    fab: float
    fab_source: str
    extras: float

    @property
    def total(self) -> float:
        return self.components + self.loading + self.assembly_fixed + self.joints + self.fab + self.extras


def merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def purchase_qty(need: int, part: Part | None) -> int:
    """Parts JLCPCB deducts: need plus attrition, at least the minimum order."""
    if part is None:
        return need
    attrition = max(part.loss_count, math.ceil(need * part.loss_ratio))
    return max(need + attrition, part.min_order)


def cost_line(line: BomLine, part: Part | None, override: dict, boards: int, per_board: int) -> LineCost:
    """Cost one BOM line; per_board counts the part over all lines that use it."""
    consigned = bool(override.get("consigned"))
    order = purchase_qty(per_board * boards, part)
    unit = override.get("unit_price")
    if unit is None and part is not None:
        unit = part.unit_price(order)
    multiple = override.get("order_multiple")
    notes: list[str] = []
    if consigned:
        pass
    elif part is None or not part.found:
        notes.append("not in the JLCPCB library")
    elif part.stock < order:
        notes.append(f"need {order:,}, stock {part.stock:,}")
    if unit is None:
        notes.append("no price")
    return LineCost(
        line=line,
        part=part,
        consigned=consigned,
        buy=order * line.per_board / per_board,
        unit=unit,
        note="; ".join(notes),
        reels=math.ceil(order / multiple) if multiple else 0,
    )


def fab_cost(board: Board, boards: int, fab: dict) -> tuple[float, str]:
    quote = fab["quotes"].get(str(boards))
    if quote is not None:
        return float(quote), "quote"
    model = fab["model"].get(str(board.layers))
    if model is None:
        raise ValueError(f"no fab model for {board.layers} layers; add [fab.model.{board.layers}] or [fab.quotes]")
    area = board.area_m2 * boards
    rate = max((r for r in model["rate_per_m2"] if area >= r[0]), key=lambda r: r[0])[1]
    return model["engineering_fee"] + area * rate, "model"


def estimate(board: Board, bom: list[BomLine], parts: dict[str, Part], config: dict, boards: int) -> Estimate:
    assembly = config["assembly"]
    placed = [board.footprints[ref] for line in bom for ref in line.refs if ref in board.footprints]
    sides = len({fp.side for fp in placed}) or 1
    process = assembly["process"]
    if process == "auto":
        process = "standard" if sides == 2 else "economic"
    fees = assembly[process]

    per_board: dict[str, int] = {}
    for line in bom:
        per_board[line.code] = per_board.get(line.code, 0) + line.per_board
    lines = [
        cost_line(
            line,
            parts.get(line.code),
            config["parts"].get(line.code, {}),
            boards,
            per_board[line.code] if line.code else line.per_board,
        )
        for line in bom
    ]

    libraries = {line.code or "/".join(line.refs): (parts[line.code].library if line.code in parts else "extended") for line in bom}
    loading = sum(fees["loading_fee"][library] for library in libraries.values())

    smt = sum(fp.smd_pads for fp in placed)
    tht = sum(fp.tht_pads for fp in placed)
    joints = max(smt * fees["smt_joint"], fees["min_per_board"]) * boards + tht * assembly["tht_joint"] * boards
    fixed = sides * (fees["setup_per_side"] + fees["stencil_per_side"]) + fees["per_order"]
    if tht:
        fixed += assembly["tht_per_order"]

    fab, fab_source = fab_cost(board, boards, config["fab"])
    return Estimate(
        qty=boards,
        lines=lines,
        components=sum(line.total for line in lines),
        loading=loading,
        assembly_fixed=fixed,
        joints=joints,
        fab=fab,
        fab_source=fab_source,
        extras=sum(config["fab"]["extras"].values()),
    )


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def money(value: float) -> str:
    return f"{value:,.2f}"


def table(header: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" if i == 0 else "---:" for i in range(len(header))) + "|"]
    out += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(out)


def report(board: Board, bom: list[BomLine], estimates: list[Estimate], process: str, sources: dict[str, Path]) -> str:
    placed = [board.footprints[ref] for line in bom for ref in line.refs if ref in board.footprints]
    sides = sorted({fp.side for fp in placed})
    missing = [ref for line in bom for ref in line.refs if ref not in board.footprints]
    qtys = [str(e.qty) for e in estimates]

    out = [
        "# JLCPCB cost estimate",
        "",
        f"- Board: {sources['pcb'].name}, {board.width_mm:g} x {board.height_mm:g} mm, {board.layers} layers",
        f"- BOM: {sources['bom']} ({len(bom)} lines, {sum(l.per_board for l in bom)} parts per board)",
        f"- Assembly: {process} PCBA, {' + '.join(sides)} side, "
        f"{sum(fp.smd_pads for fp in placed)} SMT and {sum(fp.tht_pads for fp in placed)} through-hole joints per board",
        f"- Prices fetched {time.strftime('%Y-%m-%d')}, USD, without shipping, duties and taxes",
        "",
        "## Totals",
        "",
    ]
    rows = [
        ["Components"] + [money(e.components) for e in estimates],
        ["Feeder loading fees"] + [money(e.loading) for e in estimates],
        ["Assembly setup + stencil"] + [money(e.assembly_fixed) for e in estimates],
        ["Assembly joints"] + [money(e.joints) for e in estimates],
        ["PCB fabrication"] + [f"{money(e.fab)} ({e.fab_source})" for e in estimates],
    ]
    if any(e.extras for e in estimates):
        rows.append(["Fabrication extras"] + [money(e.extras) for e in estimates])
    rows += [
        ["**Order total**"] + [f"**{money(e.total)}**" for e in estimates],
        ["**Per board**"] + [f"**{money(e.total / e.qty)}**" for e in estimates],
        ["Components per board"] + [money(e.components / e.qty) for e in estimates],
    ]
    out += [table(["Boards"] + qtys, rows), "", "## Components per board", ""]

    rows = []
    for index, line in enumerate(bom):
        costs = [e.lines[index] for e in estimates]
        part = costs[0].part
        rows.append(
            [
                f"{line.refs[0]}{'…' if line.per_board > 1 else ''} {line.value}",
                line.code or "-",
                (part.mpn if part else "") or "-",
                ("consigned" if costs[0].consigned else part.library) if part and part.found else "?",
                str(line.per_board),
            ]
            + [money(c.total / e.qty) if c.unit is not None else "?" for c, e in zip(costs, estimates)]
        )
    header = ["Part", "LCSC", "MPN", "Type", "Per board"] + qtys
    out += [table(header, rows).replace("|---:|---:|---:|", "|---|---|---|", 1), ""]

    warnings = [f"- {ref}: in the BOM but not on the board" for ref in missing]
    seen: set[str] = set()
    for index, line in enumerate(bom):
        key = line.code or line.refs[0]
        if key in seen:
            continue
        seen.add(key)
        costs = [e.lines[index] for e in estimates]
        if any(cost.reels for cost in costs):
            reels = " / ".join(str(cost.reels) for cost in costs)
            warnings.append(f"- {key} ({line.value}): consigned, reels needed at {' / '.join(qtys)} boards: {reels}")
        short = [f"{e.qty} boards ({cost.note})" for e, cost in zip(estimates, costs) if cost.note]
        if short:
            warnings.append(f"- {key} ({line.value}): {', '.join(short)}")
    if warnings:
        out += ["## Notes", "", *warnings, ""]
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("project", type=Path, help="KiCad project directory")
    parser.add_argument("-q", "--quantities", type=int, nargs="+", default=[5, 25, 100, 500, 1000])
    parser.add_argument("--bom", type=Path, help="JLCPCB BOM csv (default: newest production/*/bom.csv)")
    parser.add_argument("--pcb", type=Path, help="board file (default: the *.kicad_pcb in the project)")
    parser.add_argument("--config", type=Path, help="config file (default: PROJECT/cost-estimate.toml)")
    parser.add_argument("-o", "--output", type=Path, help="write the markdown report here instead of stdout")
    parser.add_argument("--refresh", action="store_true", help="ignore cached part data")
    args = parser.parse_args()

    config_path = args.config or args.project / "cost-estimate.toml"
    config = DEFAULTS
    if config_path.exists():
        config = merge(DEFAULTS, tomllib.loads(config_path.read_text(encoding="utf-8")))
    elif args.config:
        parser.error(f"{config_path} does not exist")

    pcb_path = args.pcb or find_board(args.project)
    bom_path = args.bom or find_bom(args.project)
    board = read_board(pcb_path)
    bom = read_bom(bom_path)

    placed_sides = {board.footprints[r].side for line in bom for r in line.refs if r in board.footprints}
    process = config["assembly"]["process"]
    if process == "auto":
        process = "standard" if len(placed_sides) == 2 else "economic"

    parts: dict[str, Part] = {}
    for code in sorted({line.code for line in bom if line.code}):
        print(f"fetching {code}", file=sys.stderr)
        try:
            parts[code] = fetch_part(code, process == "economic", args.refresh)
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            print(f"  failed: {error}", file=sys.stderr)
            parts[code] = Part(code, found=False)

    estimates = [estimate(board, bom, parts, config, qty) for qty in sorted(set(args.quantities))]
    text = report(board, bom, estimates, process, {"pcb": pcb_path, "bom": bom_path})
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
