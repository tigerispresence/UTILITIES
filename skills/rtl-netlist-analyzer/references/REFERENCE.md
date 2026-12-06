# rtlna reference

## 1. How the design is modelled

| input | becomes |
|---|---|
| leaf cell instance | cell with pins; kind from Liberty > `--cellmap` > Verilog module ports > name heuristics |
| kinds | `flop`, `latch`, `icg`, `macro` (RAM/PLL; clocked black box), `buf`, `inv`, `mux`, `comb`, `const`, `blackbox` |
| `always @(posedge clk ...)` / `always_ff` | one `RTL_FF` per LHS bit named `<sig>_reg[<bit>]`; pins `D` (data fan-in incl. if/case conditions), `CK`, `R` (async reset/set from the sensitivity list), `Q` |
| `always_latch` | `RTL_LATCH` (`G` = first `if` condition) |
| `assign`, `always_comb`, `always @*` | `RTL_ASSIGN` / `RTL_COMB` cells; pure wiring (`assign a = b`, concatenations) is merged into one net |
| 1-bit `assign y = s ? a : b` | `RTL_MUX` (pins `S`, `D1`, `D0`): `set_case_analysis` on `s` cuts the unselected input, so RTL clock muxes (test-clock bypass, divider bypass) resolve like library muxes. The select polarity is normalised: `!s`, `~s`, `s == 0`, `s == 1'b0`, `0 == s`, `s != 1`, `s == P` (P a parameter = 0/1) swap `D1`/`D0`. Any other condition (`a == b`, `s > 1`, `s == 1'bx`, several signals) is not a mux: it becomes `RTL_ASSIGN` and every clock reaches the output (case analysis does not pick a leg there) |
| packed types | `logic [3:0][7:0] a` = 32 bits named `a[3][7]` .. `a[0][0]` (registers `a_reg[3][7]`); typedefs from the module, a package (`pkg::t`, `import pkg::*`) or the compilation unit are resolved, including parameter-dependent ones; `t [1:0] x` adds dims outside the typedef's own; packed struct = sum of members, flattened to `[W-1:0]` like synthesis (`s_reg[14]`; a member access `s.f` references the whole struct); packed union = widest member; enum = its base type (`enum logic [2:0]` = 3 bits; no base type: bits of the largest member value); `int`/`integer` 32, `byte` 8. A type that cannot be resolved (unknown name, `parameter type`, name defined in several packages none of which is imported) gives the `-v` warning `type: cannot resolve type T of SIG` and the signal stays one node |
| memory `reg [7:0] m [0:255]` | one node `m`, written by one `RTL_MEM` register |
| gate primitives (`and`, `not`, `bufif1` ...) | cells |
| `generate for/if` | unrolled; scope prefix `label[i].` |
| hierarchy | flattened, separator `/`; port nets merge with the upper-level net name |
| SystemVerilog packages | `parameter`/`localparam` and `typedef enum` members are collected; `pkg::NAME`, `import pkg::*` names and enum-typed parameters (`.RegFile(ibex_pkg::RegFileLatch)`) evaluate in ranges, overrides and generate-if |
| header parameter with no default (`parameter int unsigned N`) | must be set by the instance (positional `#(4)` or named `#(.N(4))`) |

`SYNTHESIS` is defined by default (`--no-synthesis` to turn it off), as a synthesis tool would: it drops
simulation-only code and assertion/coverage macro bodies (e.g. lowRISC `prim_assert`), which otherwise
can be mis-parsed into extra logic. Struct/array-valued parameters and `$bits` of types are not evaluated
(warned, the signal is treated as one node); `always_comb` blocks are modelled per block, so large
decoders can show false combinational loops - clock tracing is not affected.

Bit dependencies in RTL expressions: wiring, bitwise ops, `~`, `?:` map bit *k* to bit *k* (plus the
`?:` condition to every bit); `+ - *` map bit *k* to operand bits `0..k`; anything else
(shifts by variables, comparisons, reductions, function calls) is all-bits-to-all-bits.

Startpoints: register outputs (flop, latch, macro) and primary inputs.
Endpoints: register data pins (`D`, `SI`, `SE`, `E`...), ICG enable pins, async pins
(`--include-async`), primary outputs.

## 2. Clocks

Sources, in order of precedence:

1. SDC `create_clock` / `create_generated_clock` (ports, pins, hierarchical pins, nets).
2. `--define-clock NAME=net[,net]`.
3. Auto-detect: trace back from every register clock pin through buffers, inverters, ICG clock pins,
   mux data inputs (not selects) and generic logic to source nets. Primary inputs / macro outputs
   become clocks; non-clock-named inputs whose sinks are all reached by a clock-named input are
   dropped as gating/select signals; register outputs that clock otherwise-unclocked sinks become
   generated clocks (dividers).

Propagation goes through every combinational cell and ICG `CK -> GCLK`, not through flops.
A generated clock's latency includes its master's path up to the divider (`prefix`), so skew and the
CPPR common point are computed across master/generated clocks. The prefix ends with the cell that drives
the generated clock's source pin (e.g. `b1` for `create_generated_clock ... [get_pins b1/Y]`), so
`clock_root_path`, `cppr_common_latency`, the branch lists, `clocks --sinks` paths and the DOT export are
the same whichever of the two clocks launches. `export --format dot --clock GEN` draws that source path
dashed, from the master root to the generated clock's root.

`clocks` columns: `sinks` (registers), `ICG`, `mux` (mux cells in the tree), `inv` (sinks capturing on
the falling edge after inversion/negedge), `minStg/maxStg` (cells from root), `minLat/maxLat`,
`skew` = maxLat - minLat over the whole clock (tree skew, not only connected pairs).

## 3. Skew record fields (`skew --json`)

| field | meaning |
|---|---|
| launch / capture | start register / end register pin |
| launch_latency / capture_latency | clock arrival in delay-model units |
| skew | capture - launch (positive: helps setup, hurts hold) |
| launch_stages / capture_stages | clock cells from root |
| common_point / cppr_common_latency | last shared clock net and its latency (CPPR credit point) |
| clock_root_path | clock cells from the root to the common point (shared by launch and capture) |
| launch_branch / capture_branch | cells after the common point - the skew contributors |
| launch_edge / capture_edge | `rise`/`fall` after inversions and negedge flops |
| data_levels / data_delay | longest data path between the two registers |
| flags | `HOLD-RISK`, `SETUP-SKEW`, `HALF-CYCLE`, `ICG-DIFF`, `CDC` |
| exceptions | SDC exceptions matching the pair, with SDC line |

## 4. SDC support

Commands modelled: `create_clock`, `create_generated_clock` (`-source -divide_by -multiply_by -invert
-edges -master_clock -add`), `set_clock_groups` (async / logically / physically exclusive),
`set_false_path`, `set_multicycle_path` (`-setup -hold -start -end`), `set_max_delay`, `set_min_delay`
(`-from -to -through` and rise/fall variants), `set_input_delay`, `set_output_delay`,
`set_case_analysis`, `set_disable_timing` (recorded), `set_clock_uncertainty`/`set_clock_latency`
(recorded). Others are accepted and counted.

Queries: `get_ports get_pins get_cells get_nets get_clocks get_generated_clocks all_inputs all_outputs
all_clocks all_registers (-clock -edge_triggered -level_sensitive -clock_pins -data_pins
-output_pins -async_pins) remove_from_collection add_to_collection filter_collection
get_object_name sizeof_collection`, options `-hierarchical -nocase -regexp -of_objects -filter`
(attributes: `ref_name name full_name direction is_sequential is_combinational
is_integrated_clock_gating_cell is_hierarchical is_clock_pin is_async_pin is_data_pin`; operators
`== != =~ !~ && || !`). Tcl: `set`, `$var`, `[cmd]`, `expr` (arithmetic), braces/quotes,
line continuation. `foreach/if/proc/source` are reported, not executed.

Exception precedence in the `exceptions` column follows STA: false path > max/min delay > multicycle.
An exception whose object list resolves to nothing is **dropped** (as PrimeTime would reject it) and
reported as an ERROR.

## 5. Check findings (`check`)

| category | severity | meaning / typical fix |
|---|---|---|
| `sdc-parse` | ERROR | object not found, command ignored, missing `-period`, bad syntax |
| `cdc-unconstrained` | ERROR (WARN w/o SDC) | data paths between unrelated clocks with no clock group or exception: add `set_clock_groups -asynchronous` or `set_max_delay -datapath_only` + verify synchronizers |
| `exception` | WARN | `matches no structural path` = stale/ineffective; invalid start/end point; setup MCP N without `-hold N-1` |
| `exception` | INFO | coverage count and clock pairs per exception; redundant with clock groups |
| `clock` | ERROR/WARN | clock source resolves to nothing; clock reaches no register; generated clock without reachable master / no structural path from master |
| `clock-mux` | WARN | registers reached by several clocks without exclusive clock groups or case analysis |
| `clock-as-data` | WARN | a clock net reaches a register data pin |
| `unclocked` | WARN | registers whose clock pin no defined clock reaches |
| `io` | WARN/ERROR | inputs reaching registers without `set_input_delay`; outputs without `set_output_delay`; I/O delay on unknown clock |
| `loop` | WARN | combinational loops (broken arbitrarily for depth) |
| `case` | ERROR | `set_case_analysis` on missing objects |

The **clock-pair matrix** (`check`, `report`) has one row per launch→capture clock pair:
`pairs` structural start/end pairs, then how many are covered by `false`, `max/min`, `mcp`, or nothing
(`no-exc`), and the deepest data path. `<input>`/`<output>` = ports without I/O delay clock.

## 6. CDC statuses (`cdc`)

`SYNC-2FF`/`SYNC-3FF` (capture flop drives only a same-clock flop whose pin has no other fan-in),
`NO-SYNC`, `COMB-LOGIC-BEFORE-SYNC` (logic between domains → glitch risk), `CONVERGENCE(n sources)`
(several source bits combined → incoherent sampling), `ASYNC->ICG-ENABLE`, `ASYNC->MACRO`,
`ASYNC-RESET-CROSSING`. `Divergence` lists source registers feeding several crossing captures
(reconvergence risk; use gray code / handshake / MCP-formulation).

## 7. Cell map JSON (`--cellmap`)

```json
{
  "cells":  { "<cell or glob>": {"kind": "flop|latch|icg|macro|buf|inv|mux|comb|const|blackbox",
                                 "inputs": [], "outputs": [], "clock_pins": [], "async_pins": [],
                                 "select_pins": [], "neg_edge": false, "inverting": false} },
  "delays": { "default": 1.0, "<cell or glob>": 0.05 }
}
```
Delays from the cell map always apply (they take precedence over `--delay-model liberty`).

## 8. Name heuristics (used only without Liberty/cellmap)

Flops `DFF*`, `SDF*`, `DF*`, `FD*`; latches `LAT*`, `TLAT*`, `DL[HNX]*`, `LH*`; ICG `CKLN*`, `ICG*`,
`CLKGATE*`, `TLATNCA*`, `DLCLKP*`; clock buffers/inverters `CKB*`, `CLKBUF*`, `CKN*`, `CLKINV*`;
mux `MUX*`, `MX*`; adders `FA*`, `HA*`, `ADDF*`; tie `TIE*`. Output pins: `Z ZN Y Q QN CO S`(adders)
`X O GCLK ECK ...`; clock pins `CK CP CLK C` (`...N` = negative edge); async `R RN S SN CD SDN CLR PRE...`.
Sky130-style `lib__cell` prefixes are stripped. Always check `summary` → "classified by NAME HEURISTIC".

TSMC-style names (`...BWP...` suffix) are normalised first: the drive/library suffix is dropped
(`AOI21D1BWP30P140LVT` → `AOI21`), so `CKND2BWP` is a clock inverter and `CKND2D2BWP` a clock NAND2.
`DCAP* FILL* TAPCELL* BOUNDARY* ANTENNA*` are physical-only cells (ignored).

## 8a. Gate classes and per-pin polarity

Every combinational cell gets a gate class, shown in `summary` → `gate classes`:
`INV BUF NANDn NORn ANDn ORn XORn XNORn AOIxyz OAIxyz AOxyz OAxyz MUX2 MUX2I MAJ3 MAJ3I FA HA`,
plus `+kINV` when k inputs are inverted inside the cell (TSMC `IND2` → `NAND2+1INV`).

- With Liberty, the class comes from evaluating the `function` attributes (truth table, so it does not
  depend on the vendor's cell name or on how the expression is written), and adders are recognised from
  their two outputs (sum = XOR3/XOR2, carry = MAJ3/AND2).
- Per-pin polarity (unateness) for clock tracing: Liberty `timing_sense` if present, otherwise computed
  from the function. A clock through the non-inverted pin of `IND2`, or through `AOI`/`OAI`/`NAND`, gets
  the right edge; non-unate cells (XOR, mux select) in a clock path are reported by `check` as WARN.
- Without Liberty, a boolean function is built from the cell name (`scripts/rtlna/namefunc.py`) and
  classified exactly as above, so per-pin polarity is exact for these families:

  | name (TSMC / sky130) | function used | class shown |
  |---|---|---|
  | `ND2 NR3 AN4 OR2 XOR2 XNR2`, `CKND2D* CKNR2 CKAN2 CKOR2` | plain gates | `NAND2 NOR3 ...` |
  | `AOI21..AOI2222 OAI.. AO.. OA..`, sky130 `a21oi o311ai a2111o` | AND/OR groups by pin letter (A1 A2 \| B1 B2 \| C) | `AOI22`, `OA211` |
  | `IND2 IND3 IND4`, `INR2..4`, `IIND3 IIND4`, `IINR..` | first 1 (I) or 2 (II) pins by letter inverted: `IND2 = !(!A1 & B1)` | `NAND2+1INV` |
  | `IAO21 IAO22` | `!((!A1 & !A2) \| B)` (= nor(nor(A),B)) | `OA21+1INV` |
  | `AOAI211`, `OAOI211` | `!(C & (B \| A1&A2))`, `!(C \| (B & (A1\|A2)))` | `AOAI211`, `OAOI211` |
  | `MAOI222` | `!maj(A,B,C)` | `MAJ3I` |
  | sky130 `a2bb2oi o2bb2ai a21boi o21bai nand2b nor4bb and3b` | pins ending `_N` inverted | `AOI22+2INV` ... |
  | `IOA21/22`, `IAOI21 IOAI21 IIAOI.. IIOAI..`, `MAOI22`, `MOAI22` | convention differs between libraries - shown with `?` (e.g. `AOI22+2INV?`) | verify with `--lib` |

  `MAOI22` is taken as `!((A1&A2) | !(B1|B2))` and `MOAI22` as `!((A1|A2) & !(B1&B2))`; some libraries
  define them differently, so treat a `?` class as a hint and give the `.lib` when polarity matters.

## 9. Performance

~160k cells / 10k flops parse + elaborate in ≈9 s and ≈650 MB on a laptop. `paths` is linear in the
design; `skew`, `pairs`, `cdc`, `check` and `report` enumerate start/end pairs by endpoint cone - on
large designs restrict with `--to`/`--from` and keep `--limit`. Parsed Liberty is cached in
`~/.cache/rtlna/` (`--no-cache` to bypass).
