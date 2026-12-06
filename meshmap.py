#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""meshmap - turn a meshprobe CSV into a physical core grid.

Intel's mesh routes every packet vertically first (in the sender's column),
then horizontally (in the receiver's row). So while one core hammers L3:

  * its requests (AD ring) move vertically only in ITS column   -> column mates
  * the acknowledgements coming back (AK ring) move horizontally
    only in ITS row                                             -> row mates
  * the horizontal leg of its requests passes every other tile
    from the side its column is on                              -> column order
  * vertical traffic tells which rows are above which           -> row order

Direction labels (UP/DN, LEFT/RIGHT) are per tile and some tiles are mirrored.
Two tiles that both report "the other one's traffic moves up" cannot both be
right, so mirrored tiles are found from such pairs before labels are trusted.

usage: meshmap.py run.csv [--svg map.svg]
"""
import argparse
import collections
import csv
import statistics
import sys


class Inconsistent(Exception):
    """The measurements contradict each other; almost always background load."""


def load(path):
    meta = {"model": "unknown CPU", "cpus": {}, "capid": []}
    sockets = collections.defaultdict(lambda: collections.defaultdict(list))
    body = []
    with open(path, newline="") as f:
        for line in f:
            if not line.startswith("#"):
                body.append(line)
                continue
            key, _, val = line[1:].strip().partition(":")
            words = val.split()
            if key == "model":
                meta["model"] = val.strip()
            elif key == "capid":
                meta["capid"].append(words)
            elif key == "cpu":
                meta["cpus"][int(words[0])] = dict(zip(words[1::2], words[2::2]))
    for r in csv.DictReader(body):
        sockets[int(r["socket"])][(int(r["target"]), r["event"], int(r["cha"]))].append(int(r["count"]))
    return meta, sockets


def components(nodes, edges):
    parent = {n: n for n in nodes}

    def find(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for a, b in edges:
        parent[find(a)] = find(b)
    groups = collections.defaultdict(list)
    for n in nodes:
        groups[find(n)].append(n)
    return list(groups.values())


def two_colour(nodes, lab):
    """Group tiles that observed each other and colour each group 0/1 so that
    mutual observations are opposite (same label = one of the two is mirrored)."""
    colour, groups, conflicts = {}, [], 0
    for start in nodes:
        if start in colour:
            continue
        colour[start], todo, group = 0, [start], [start]
        while todo:
            m = todo.pop()
            for a in nodes:
                if lab.get((m, a)) is None or lab.get((a, m)) is None:
                    continue
                want = colour[m] ^ (lab[(m, a)] == lab[(a, m)])
                if a not in colour:
                    colour[a] = want
                    todo.append(a)
                    group.append(a)
                elif colour[a] != want:
                    conflicts += 1
        groups.append(group)
    return groups, colour, conflicts // 2


def rank(n, votes, weight):
    """Order n groups from pairwise majority votes, using transitivity for pairs
    nobody observed directly. Groups whose place is still open are left out
    (lightest first) until the rest is totally ordered. Returns the ranks of the
    ordered groups and, for each one left out, the ranks it lies between."""
    below = [[votes[(i, j)] > votes[(j, i)] for j in range(n)] for i in range(n)]  # i is below/left of j
    for k in range(n):
        for i in range(n):
            for j in range(n):
                below[i][j] = below[i][j] or (below[i][k] and below[k][j])
    if any(below[i][i] for i in range(n)):
        raise Inconsistent("the order of rows or columns is circular")
    kept, floating = set(range(n)), []
    unknown = lambda i: sum(1 for j in kept if j != i and not below[i][j] and not below[j][i])
    while kept:
        worst = max(kept, key=lambda i: (unknown(i), -weight[i]))
        if not unknown(worst):
            break
        kept.remove(worst)
        floating.append(worst)
    ranks = {g: k for k, g in enumerate(sorted(kept, key=lambda i: sum(below[j][i] for j in kept)))}
    bounds = {g: (max((ranks[j] for j in kept if below[j][g]), default=None),
                  min((ranks[j] for j in kept if below[g][j]), default=None)) for g in floating}
    return ranks, bounds


def analyse(raw):
    cpus = sorted({k[0] for k in raw if k[0] >= 0})
    chas = sorted({k[2] for k in raw})
    if not cpus or not any(k[0] < 0 for k in raw):
        raise Inconsistent("the file has no idle baseline or no probed core")

    def idle(ev, c):
        return raw[(-1, ev, c)]

    def delta(t, ev, c):
        return statistics.median(raw[(t, ev, c)]) - statistics.median(idle(ev, c))

    # 1. the tile of each core: where its requests enter the mesh
    own = {t: max(chas, key=lambda c: delta(t, "TXV_AD_AG0", c)) for t in cpus}
    core_of = {c: t for t, c in own.items()}
    if len(core_of) != len(cpus):
        raise Inconsistent("two cores appear to sit in the same tile")
    # traffic one core exchanges with one L3 slice, roughly; weaker signals are noise
    unit = {t: delta(t, "TXV_AD_AG0", own[t]) / max(len(chas) - 1, 1) for t in cpus}

    def label(t, ev_a, ev_b, c, a, b):
        """Dominant direction of the traffic at tile c while cpu t works, or None."""
        x, y = delta(t, ev_a, c), delta(t, ev_b, c)
        noise = max(max(idle(e, c)) - min(idle(e, c)) for e in (ev_a, ev_b))
        if max(x, y) < max(0.3 * unit[t], 3 * noise) or max(x, y) < 3 * min(x, y):
            return None
        return a if x > y else b

    # 2. obs[(observing tile, tile of the working core)] = direction label
    vad, hak, had, vak = {}, {}, {}, {}
    for t in cpus:
        a = own[t]
        for m in chas:
            if m != a:
                vad[(m, a)] = label(t, "VAD_UP", "VAD_DN", m, "U", "D")
                hak[(m, a)] = label(t, "HAK_L", "HAK_R", m, "L", "R")
                had[(m, a)] = label(t, "HAD_L", "HAD_R", m, "L", "R")
                vak[(m, a)] = label(t, "VAK_UP", "VAK_DN", m, "U", "D")
    cols = components(chas, [k for k, v in vad.items() if v])
    rows = components(chas, [k for k, v in hak.items() if v])
    col_of = {c: i for i, g in enumerate(cols) for c in g}
    row_of = {c: i for i, g in enumerate(rows) for c in g}

    # 3. mirrored tiles. Vertically: within each column, the minority is mirrored.
    vflip, ties, conflicts, vguess, hguess = {}, [], 0, set(), set()
    for g in cols:
        groups, colour, bad = two_colour(g, vad)
        conflicts += bad
        for group in groups:
            ones = sum(colour[n] for n in group)
            if len(group) < 2:
                continue
            if 2 * ones == len(group):
                ties.append((group, colour))
                continue
            for n in group:
                vflip[n] = colour[n] == (2 * ones < len(group))
    mirrored_rows = lambda: {row_of[n] for n, f in vflip.items() if f}
    for group, colour in ties:  # as many mirrored as not: side with rows already known mirrored
        score = sum((1 if colour[n] else -1) for n in group if row_of[n] in mirrored_rows())
        for n in group:
            vflip[n] = colour[n] == (score > 0) if score else False
        if not score:
            vguess |= set(group)
    # Horizontally: left/right is arbitrary, so colour 1 is simply called mirrored.
    groups, colour, bad = two_colour(chas, {k: v for k, v in had.items() if col_of[k[0]] != col_of[k[1]]})
    conflicts += bad
    hflip = {n: bool(colour[n]) for n in max(groups, key=len)} if len(max(groups, key=len)) > 1 else {}
    # Tiles nobody could cross-check (no core of their own): mirroring runs along
    # rows (vertical) and columns (horizontal), so copy it from their mates.
    # A tile with no mate to copy from keeps its labels as they are but gets no vote.
    for flips, group_of, guess in ((vflip, row_of, vguess), (hflip, col_of, hguess)):
        known = {n: f for n, f in flips.items() if n not in guess}
        for n in chas:
            if n in known:
                continue
            mates = [known[m] for m in known if group_of[m] == group_of[n]]
            flips[n] = sum(mates) * 2 > len(mates)
            if mates:
                guess.discard(n)
            else:
                guess.add(n)

    # 4. order rows (bottom to top) and columns (left to right) by majority vote
    swap = {"U": "D", "D": "U", "L": "R", "R": "L", None: None}
    above = collections.Counter()  # (r1, r2): votes that row r2 is above row r1
    for (m, a), lab in vad.items():  # a request moving up at m: its sender is below m
        lab = swap[lab] if vflip[m] else lab
        if lab and row_of[m] != row_of[a] and m not in vguess:
            above[(row_of[a], row_of[m]) if lab == "U" else (row_of[m], row_of[a])] += 1
    for (m, a), lab in vak.items():  # an acknowledgement moving up at m: its receiver is above m
        lab = swap[lab] if vflip[m] else lab
        if lab and row_of[m] != row_of[a] and m not in vguess:
            above[(row_of[m], row_of[a]) if lab == "U" else (row_of[a], row_of[m])] += 1
    right = collections.Counter()  # (c1, c2): votes that column c2 is right of column c1
    for (m, a), lab in had.items():  # a request moving right at m: its sender is left of m
        lab = swap[lab] if hflip[m] else lab
        if lab and col_of[m] != col_of[a] and m not in hguess:
            right[(col_of[a], col_of[m]) if lab == "R" else (col_of[m], col_of[a])] += 1
    weight = lambda groups: [100 * sum(c in core_of for c in g) + len(g) for g in groups]
    row_rank, row_open = rank(len(rows), above, weight(rows))
    col_rank, col_open = rank(len(cols), right, weight(cols))
    ncols = len(col_rank)
    mine = col_rank.get(col_of[own[cpus[0]]])
    if mine is not None and mine * 2 >= ncols:  # left/right is arbitrary: put the first cpu on the left
        col_rank = {g: ncols - 1 - k for g, k in col_rank.items()}
        flip = lambda k: None if k is None else ncols - 1 - k
        col_open = {g: (flip(hi), flip(lo)) for g, (lo, hi) in col_open.items()}

    grid, pos, unplaced = {}, {}, []
    name = lambda c: f"cpu {core_of[c]}" if c in core_of else f"L3 slice {c} (no core)"

    def where(kind, rank_of, open_of, g):
        if g in rank_of:
            return f"{kind} {rank_of[g]}"
        lo, hi = open_of[g]
        if lo is None and hi is None:
            return f"{kind} unknown"
        if lo is None:
            return f"{kind} below {hi}" if kind == "row" else f"{kind} left of {hi}"
        if hi is None:
            return f"{kind} above {lo}" if kind == "row" else f"{kind} right of {lo}"
        return f"{kind} between {lo} and {hi}"

    for c in chas:
        r, k = row_of[c], col_of[c]
        if r in row_rank and k in col_rank:
            pos[c] = (row_rank[r], col_rank[k])
            if pos[c] in grid:
                raise Inconsistent(f"{name(grid[pos[c]])} and {name(c)} land on the same tile")
            grid[pos[c]] = c
        else:
            unplaced.append(f"{name(c)}: {where('row', row_rank, row_open, r)}, {where('column', col_rank, col_open, k)}")
    warnings = []
    if conflicts:
        warnings.append(f"{conflicts} pairs of tiles disagree about each other's direction")
    for u in unplaced:
        warnings.append(f"could not place {u}")
    return {
        "grid": grid, "nrows": len(row_rank), "ncols": ncols, "core_of": core_of, "own": own, "cpus": cpus,
        "chas": chas, "vflip": vflip, "hflip": hflip, "warnings": warnings, "pos": pos, "unplaced": unplaced,
    }


def favoured(meta, cpus):
    """cpu -> max GHz, for cores whose turbo limit is above the slowest core's."""
    khz = {t: int(meta["cpus"].get(t, {}).get("max_khz", 0)) for t in cpus}
    if not all(khz.values()) or len(set(khz.values())) < 2:
        return {}
    return {t: v / 1e6 for t, v in khz.items() if v > min(khz.values())}


def siblings(meta, t):
    return meta["cpus"].get(t, {}).get("siblings", str(t)).replace(",", " · ").replace("-", " · ")


def print_text(meta, socket, res):
    grid, core_of, fav = res["grid"], res["core_of"], favoured(meta, res["cpus"])
    print(f"{meta['model']}, socket {socket}: {len(res['cpus'])} cores, {len(res['chas'])} L3 slices, "
          f"{res['nrows']} rows x {res['ncols']} columns located")
    for w in res["warnings"]:
        print(f"warning: {w}")
    if not res["warnings"]:
        print("checks: no contradictions, every row and column ordered")
    print("\nLinux CPU (first hyperthread) per tile. '.' = no active core or L3 slice, 'L3' = slice without core\n")
    print("        " + " ".join(f"col{k:<2d}" for k in range(res["ncols"])))
    for r in reversed(range(res["nrows"])):
        cells = []
        for k in range(res["ncols"]):
            c = grid.get((r, k))
            cells.append("  .  " if c is None else f"{core_of[c]:^5d}" if c in core_of else " L3  ")
        print(f"row {r:<2d}  " + " ".join(cells))
    print("\ncpus      slice  row  col  mirrored  max GHz")
    for c in res["chas"]:
        t = core_of.get(c)
        name = "-" if t is None else siblings(meta, t).replace(" · ", ",")
        ghz = int(meta["cpus"].get(t, {}).get("max_khz", 0)) / 1e6 if t is not None else 0
        flips = ("V" if res["vflip"][c] else "") + ("H" if res["hflip"][c] else "")
        star = " *" if t in fav else ""
        row, col = res["pos"].get(c, ("?", "?"))
        print(f"{name:<9s} {c:5d}  {row:>3}  {col:>3}  {flips:<8s}  "
              + (f"{ghz:.1f}{star}" if ghz else "-"))
    if fav:
        print("\n* favoured core (higher turbo limit, Turbo Boost Max 3.0)")


SVG_STYLE = """
  text { font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", sans-serif; fill: #161b26; }
  .bg { fill: #f6f7f9; }
  .title { font-size: 22px; font-weight: 700; }
  .sub, .note, .lg { font-size: 13px; fill: #5d6675; }
  .axis { font-size: 12px; letter-spacing: .04em; fill: #5d6675; }
  .core { fill: #dbe8fe; stroke: #2f6fe4; stroke-width: 1.5; }
  .fav { fill: #c7dafc; stroke: #1d4fc4; stroke-width: 3; }
  .num { font-size: 30px; font-weight: 700; fill: #173a8a; text-anchor: middle; }
  .cpu { font-size: 12px; fill: #2c4f9e; text-anchor: middle; }
  .ghz { font-size: 11px; font-weight: 700; fill: #173a8a; text-anchor: end; }
  .none { fill: url(#hatch); stroke: #a3abb8; stroke-width: 1.2; stroke-dasharray: 5 4; }
  .slice { fill: #e9ecf1; stroke: #a3abb8; stroke-width: 1.2; }
  .big { font-size: 18px; font-weight: 600; text-anchor: middle; fill: #5d6675; }
  .small { font-size: 11px; text-anchor: middle; fill: #5d6675; }
  .hl { stroke: #c5cbd6; stroke-width: 2; }
  @media (prefers-color-scheme: dark) {
    text { fill: #e7eaf0; }
    .bg { fill: #0f1319; }
    .sub, .note, .lg, .axis, .big, .small { fill: #98a1b0; }
    .core { fill: #1c3558; stroke: #62a3fb; }
    .fav { fill: #234577; stroke: #9cc4ff; }
    .num, .ghz { fill: #dce9ff; }
    .cpu { fill: #a9c6f5; }
    .none, .slice { stroke: #566070; }
    .slice { fill: #1b212b; }
    .hl { stroke: #343d4b; }
  }
"""


def write_svg(path, meta, socket, res, multi):
    grid, core_of, fav = res["grid"], res["core_of"], favoured(meta, res["cpus"])
    nrows, ncols = res["nrows"], res["ncols"]
    tw, th, gap, x0, y0 = 104, 84, 10, 96, 104
    gw, gh = ncols * tw + (ncols - 1) * gap, nrows * th + (nrows - 1) * gap
    width = max(x0 + gw + 40, 800)
    legend = [("core", "Active core")]
    if fav:
        legend.append(("fav", "Favoured core (higher turbo limit)"))
    if len(res["chas"]) > len(res["cpus"]):
        legend.append(("slice", "L3 slice without a core"))
    legend.append(("none", "Nothing measurable: fused-off core, memory controller or I/O"))
    spots, lx, ly = [], x0, y0 + gh + 52
    for cls, text in legend:
        w = 36 + 7 * len(text) + 28
        if lx > x0 and lx + w > width - 20:
            lx, ly = x0, ly + 28
        spots.append((cls, text, lx, ly))
        lx += w
    height = ly + 78
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    model = esc(meta["model"].replace("Intel(R) ", "").replace("Xeon(R)", "Xeon"))
    title = f"{model} — physical core map" + (f", socket {socket}" if multi else "")
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img">',
           f"<title>{title}</title>", f"<style>{SVG_STYLE}</style>",
           '<defs><pattern id="hatch" width="9" height="9" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
           '<line class="hl" x1="0" y1="0" x2="0" y2="9"/></pattern></defs>',
           f'<rect class="bg" width="{width}" height="{height}"/>',
           f'<text class="title" x="{x0}" y="46">{title}</text>',
           f'<text class="sub" x="{x0}" y="70">{len(res["cpus"])} active cores. Large number: first Linux CPU '
           "of the core. Below it: all its hyperthreads.</text>"]

    def tile(x, y, c):
        t = core_of.get(c)
        cls = "none" if c is None else "slice" if t is None else "fav" if t in fav else "core"
        w, h = tw, th
        out.append(f'<rect class="{cls}" x="{x}" y="{y}" width="{w}" height="{h}" rx="8"/>')
        if c is None:
            return
        mid = x + w / 2
        if t is None:
            out.append(f'<text class="big" x="{mid:g}" y="{y + 40}">L3</text>')
            out.append(f'<text class="small" x="{mid:g}" y="{y + 60}">slice {c}, no core</text>')
            return
        out.append(f'<text class="num" x="{mid:g}" y="{y + 46}">{t}</text>')
        out.append(f'<text class="cpu" x="{mid:g}" y="{y + 67}">cpu {esc(siblings(meta, t))}</text>')
        if t in fav:
            out.append(f'<text class="ghz" x="{x + w - 9}" y="{y + 17}">{fav[t]:.1f} GHz</text>')

    for r in range(nrows):
        y = y0 + (nrows - 1 - r) * (th + gap)
        out.append(f'<text class="axis" x="{x0 - 16}" y="{y + th / 2 + 4:g}" text-anchor="end">ROW {r}</text>')
        for k in range(ncols):
            tile(x0 + k * (tw + gap), y, grid.get((r, k)))
    for k in range(ncols):
        out.append(f'<text class="axis" x="{x0 + k * (tw + gap) + tw / 2:g}" y="{y0 + gh + 24}" '
                   f'text-anchor="middle">COL {k}</text>')
    for cls, text, lx, ly in spots:
        out.append(f'<rect class="{cls}" x="{lx}" y="{ly}" width="26" height="18" rx="5"/>')
        out.append(f'<text class="lg" x="{lx + 36}" y="{ly + 13.5}">{text}</text>')
    missing = f" {len(res['unplaced'])} tile(s) could not be placed." if res["unplaced"] else ""
    out.append(f'<text class="note" x="{x0}" y="{height - 24}">Measured with meshprobe. Row 0 is the “down” end '
               f"in Intel’s counter labels; left/right is arbitrary.{missing}</text>")
    out.append("</svg>")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def main():
    ap = argparse.ArgumentParser(description="Turn a meshprobe CSV into a physical core grid.")
    ap.add_argument("csv", help="output of meshprobe")
    ap.add_argument("--svg", metavar="FILE", help="also draw the grid (one file per socket)")
    args = ap.parse_args()
    meta, sockets = load(args.csv)
    if not sockets:
        sys.exit("no measurements in " + args.csv)
    status = 0
    for socket in sorted(sockets):
        try:
            res = analyse(sockets[socket])
        except statistics.StatisticsError:
            sys.exit(f"{args.csv} is incomplete (was meshprobe interrupted?)")
        except Inconsistent as e:
            print(f"socket {socket}: the measurements are inconsistent ({e}).\n"
                  "Something else was probably using the CPU. Close everything and probe again,\n"
                  "possibly longer: sudo ./meshprobe -t 500 -r 5 > run.csv", file=sys.stderr)
            status = 1
            continue
        print_text(meta, socket, res)
        if args.svg:
            path = args.svg if socket == min(sockets) else args.svg.rsplit(".", 1)[0] + f"-socket{socket}.svg"
            write_svg(path, meta, socket, res, len(sockets) > 1)
            print(f"\nwrote {path}")
    sys.exit(status)


if __name__ == "__main__":
    main()
