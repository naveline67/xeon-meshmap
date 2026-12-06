# xeon-meshmap

Find out where each core physically sits on an Intel Xeon **Sapphire Rapids** die.

Linux numbers cores logically. On the silicon they are tiles in a 2-D mesh, and nothing in `lscpu`, CPUID or sysfs says which tile is which. This tool measures it.

![Core map of a Xeon w7-2595X](results/w7-2595X/map.svg)

Useful when you want to pin work to cores that are (or are not) physical neighbours, study thermals or core-to-core latency, or simply see what your CPU looks like inside.

> **Status: early.** Tested on one machine so far, a single-socket Xeon w7-2595X. See [Limits](#limits). Results from other Sapphire Rapids CPUs are very welcome, see [Share your result](#share-your-result).

## Requirements

- An Intel Sapphire Rapids CPU (family 6, model 143): 4th Gen Xeon Scalable, Xeon W-2400/W-3400 and the W-2500/W-3500 refresh, Xeon Max.
- Linux on bare metal. The counters do not exist inside a virtual machine.
- Root, to read the uncore performance counters.
- `gcc`, `make` and Python 3 (standard library only).
- An **idle machine**. Background load is the main cause of failed runs.

## Quick start

```sh
git clone https://github.com/naveline67/xeon-meshmap
cd xeon-meshmap
make
sudo ./meshprobe > run.csv
python3 meshmap.py run.csv --svg map.svg
```

The probe takes about 3 seconds per core (80 seconds for 26 cores). It loads one core at a time and reads counters through the kernel's perf interface. It loads no kernel module and changes no setting.

## What you get

```
Intel(R) Xeon(R) w7-2595X, socket 0: 26 cores, 26 L3 slices, 6 rows x 7 columns located
checks: no contradictions, every row and column ordered

Linux CPU (first hyperthread) per tile. '.' = no active core or L3 slice, 'L3' = slice without core

        col0  col1  col2  col3  col4  col5  col6
row 5     .     .     .    12     .    24    25
row 4     .    10    11     .    23     .     .
row 3     6     7     8     9    20    21    22
row 2     3     4     .     5    17    18    19
row 1     .     .     2    15    16     .     .
row 0     0     .     1     .    13     .    14
```

followed by a table with, for every tile, its hyperthreads, L3 slice number, position and maximum turbo frequency. `--svg` draws the same grid.

How to read it:

- **Numbers** are Linux CPU numbers, the first hyperthread of each core.
- **`.`** is a tile where nothing could be measured. It can be a fused-off core, a memory controller or an I/O block. The tool cannot tell these apart; the [w7-2595X notes](results/w7-2595X/README.md) show how they were worked out by hand for one CPU.
- **`L3`** is an L3 cache slice with no active core. Some models have more slices than cores.
- **Favoured cores**, the ones with a higher turbo limit (Turbo Boost Max 3.0), are starred in the table and outlined in the SVG.
- **Orientation is relative.** Row 0 is the "down" end as Intel's counters label it, and left/right is arbitrary (the first CPU is put in the left half). The map may be flipped or mirrored compared with a die photo.

## How it works

A Sapphire Rapids die is a grid of tiles. A core tile holds one core and one slice of the shared L3 cache with its controller, called a CHA. Tiles talk over a mesh, and **the mesh always routes a packet vertically first, in the sender's column, then horizontally, in the receiver's row.**

Every tile has counters for how busy each mesh ring is at that tile, split by direction. So:

1. `meshprobe` pins a thread to one core and makes it sweep a buffer that is too big for L2 but fits in L3. The core now exchanges requests with every L3 slice on the die, since addresses are spread over all slices.
2. Its requests leave on the vertical ring. Only tiles **in its column** see them.
3. The acknowledgements come back along the horizontal ring of the core's row. Only tiles **in its row** see them.
4. The horizontal leg of its requests passes every other tile from the side its column is on, which orders the columns. Vertical traffic orders the rows the same way.
5. The tile where the requests enter the mesh is the core's own tile.

Repeating this for every core gives the whole grid. `meshmap.py` does the bookkeeping.

One complication: the direction labels (up/down, left/right) are relative to each tile, and some tiles are mirrored on the die. Two tiles that each claim the other's traffic "moves up" cannot both be right, so the script finds mirrored tiles from such pairs before trusting any label.

### Counters used

Intel's published Sapphire Rapids event list leaves the mesh ring events out. The Ice Lake-SP encodings still count on Sapphire Rapids, and those are what the probe uses on every `uncore_cha_N` unit:

| Name in the CSV | Event | Umask | Meaning |
|---|---|---|---|
| `VAD_UP`, `VAD_DN` | 0xB0 | 0x03, 0x0C | vertical AD ring in use (requests) |
| `VAK_UP`, `VAK_DN` | 0xB1 | 0x03, 0x0C | vertical AK ring in use (acknowledgements) |
| `VBL_UP`, `VBL_DN` | 0xB2 | 0x03, 0x0C | vertical BL ring in use (data) |
| `HAD_L`, `HAD_R` | 0xB6 | 0x03, 0x0C | horizontal AD ring in use |
| `HAK_L`, `HAK_R` | 0xB7 | 0x03, 0x0C | horizontal AK ring in use |
| `HBL_L`, `HBL_R` | 0xB8 | 0x03, 0x0C | horizontal BL ring in use |
| `TXV_AD_AG0`, `TXV_AD_AG1` | 0x92 | 0x01, 0x10 | AD packets entering the vertical ring here, from the core / from the CHA |
| `TXH_AD`, `TXH_BL` | 0xA1 | 0x11, 0x44 | AD / BL packets entering the horizontal ring here |

The analysis uses the AD and AK rings and `TXV_AD_AG0`. The others are recorded for further study.

## Options

```
sudo ./meshprobe [options] [cpu ...] > run.csv
  cpu ...   Linux CPUs to probe (default: one hyperthread of every core)
  -t ms     measuring time per counter group (default 200)
  -r n      repetitions; the analysis takes the median (default 3)
  -m MiB    workload buffer size (default: a third of L3, 6 to 16)
  -w        write to the buffer instead of reading it
  -f        run even if the CPU is not Sapphire Rapids
```

## Troubleshooting

- **"the measurements are inconsistent"**: something else was using the CPU. Close browsers, builds and VMs, then run again, if needed with `-t 500 -r 5`.
- **"could not place ..."**: the tile's position cannot be derived from the traffic that was seen. This happens to L3 slices without a core that sit alone at the edge of a row or column. Everything that is shown in the grid is still measured.
- **"no uncore_cha_* counters"**: you are in a VM, or the kernel lacks the `intel_uncore` driver.
- **"Permission denied"**: run the probe with `sudo`. The analysis script needs no privileges.

## Limits

- **Sapphire Rapids only** for now. The probe refuses other CPUs unless you pass `-f`.
- **Tested on one CPU**, a w7-2595X, which uses the medium-core-count die. Dies with more cores, built from four silicon tiles, are untested.
- **Multi-socket** systems are handled in the code, one socket at a time, but untested.
- **CPUs with more L3 slices than cores** were only simulated, by ignoring some cores of the test machine. In that simulation every placed tile was correct, and one edge slice could not be placed.
- The tool locates what it can observe: tiles with an active L3 slice. It cannot say what the empty positions are.

## Share your result

Maps from other models are the best way to improve this. On an idle machine:

```sh
sudo ./meshprobe > run.csv
python3 meshmap.py run.csv --svg map.svg
```

Then open a pull request adding `results/<cpu-model>/run.csv` and `map.svg`, or attach both to an issue. Please include the text output if the script printed warnings.

`run.csv` contains the CPU model name, the list of CPUs with their hyperthread siblings and maximum frequency, two capability register values, and the counter readings. It contains no serial number, hostname or user name.

## Background

- John McCalpin, [Mapping Core and L3 Slice Numbering to Die Location in Intel Xeon Scalable Processors](https://repositories.lib.utexas.edu/bitstream/handle/2152/86168/TR-2021-01b_SKX_CLX_Die_Layout.pdf) (TACC TR-2021-01b), for Skylake and Cascade Lake.
- Cho et al., [Know Your Neighbor: Physically Locating Xeon Processor Cores on the Core Tile Grid](https://ieeexplore.ieee.org/document/9774708/), DATE 2022.
- Intel's [perfmon](https://github.com/intel/perfmon) event files, the source of the Ice Lake encodings.
- Angstronomics, [Monolithic Sapphire Rapids](https://www.angstronomics.com/p/monolithic-sapphire-rapids), on the layout of the medium-core-count die.

## License

MIT, see [LICENSE](LICENSE).
