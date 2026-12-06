# Xeon w7-2595X

26 cores, 52 threads, one socket. Sapphire Rapids medium-core-count die: 34 core positions, 26 active on this model.

| File | What it is |
|---|---|
| [`run.csv`](run.csv) | raw `meshprobe` output, idle machine, default settings |
| [`map.svg`](map.svg) | drawn by `meshmap.py run.csv --svg map.svg` |
| [`map-annotated.svg`](map-annotated.svg) | the same grid with the empty positions labelled by hand, see below |

## Measured by the tool

```
        col0  col1  col2  col3  col4  col5  col6
row 5     .     .     .    12     .    24    25
row 4     .    10    11     .    23     .     .
row 3     6     7     8     9    20    21    22
row 2     3     4     .     5    17    18    19
row 1     .     .     2    15    16     .     .
row 0     0     .     1     .    13     .    14
```

- Linux CPU *n* and *n*+26 are the two hyperthreads of core *n*, and L3 slice *n* is in the same tile as core *n*.
- Two separate runs three days apart gave the same grid with no contradictions.
- The three tiles of row 5 are mirrored vertically: their up/down labels are swapped.
- Favoured cores: 0 and 12 (5.1 GHz), 6 and 7 (5.0 GHz); the rest 4.9 GHz. These limits depend on firmware settings.

## Worked out by hand

![Annotated map](map-annotated.svg)

**Memory controllers in use, measured.** With a 1 GiB workload (`-m 1024`), which is served from DRAM instead of L3, data enters the mesh in col 0 and col 6 and flows up from below row 2 but not through row 0. Requests to memory travel along row 1 toward both ends. So the two memory controllers in use sit at the ends of row 1.

**Fused-off cores, inferred.** The capability registers recorded in `run.csv` (`capid`) read `0x7f757f75` and `0x00000003`: a 34-bit mask of L3 slices with 26 bits set, matching 34 core positions with 26 active. Slice numbers follow the set bits in order, and walking the grid in that order puts the eight cleared bits (1, 3, 7, 15, 17, 19, 23, 31) on these gaps: row 0 col 1, 3, 5; row 1 col 1, 5; row 2 col 2; row 4 col 3, 5. On this die the bits appear to run row by row within the left and right halves. That numbering is an observation on one CPU, not a documented rule.

**Unused memory controllers and I/O, inferred.** The remaining gaps have no bit in the mask, so they are not core positions. The ends of row 4 mirror the memory controllers of row 1 and are probably the two unused ones (this platform has four memory channels, the die supports eight). The four gaps of row 5 are probably I/O: published die analyses describe an I/O edge row that holds three cores on this die.
