# rtlna reference

## 1. How the design is modelled

| input | becomes |
|---|---|
| leaf cell instance | cell with pins; kind from Liberty > `--cellmap` > Verilog module ports > name heuristics |
| kinds | `flop`, `latch`, `icg`, `macro` (RAM/PLL; clocked black box), `buf`, `inv`, `mux`, `comb`, `const`, `blackbox` |
| `always @(posedge clk ...)` / `always_ff` | one `RTL_FF` per LHS bit named `<sig>_reg[<bit>]`; pins `D` (data fan-in incl. if/case conditions), `CK`, `R` (async reset/set from the sensitivity list), `Q` |
| `always_latch` | `RTL_LATCH` (`G` = first `if` condition) |
| `assign`, `always_comb`, `always @*` | `RTL_ASSIGN` / `RTL_COMB` cells; pure wiring (`assign a = b`, concatenations) is merged into one net |
| memory `reg [7:0] m [0:255]` | one node `m`, written by one `RTL_MEM` register |
| gate primitives (`and`, `not`, `bufif1` ...) | cells |
| `generate for/if` | unrolled; scope prefix `label[i].` |
| hierarchy | flattened, separator `/`; port nets merge with the upper-level net name |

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
CPPR common point are computed across master/generated clocks.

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

## 9. Performance

~160k cells / 10k flops parse + elaborate in ≈9 s and ≈650 MB on a laptop. `paths` is linear in the
design; `skew`, `pairs`, `cdc`, `check` and `report` enumerate start/end pairs by endpoint cone - on
large designs restrict with `--to`/`--from` and keep `--limit`. Parsed Liberty is cached in
`~/.cache/rtlna/` (`--no-cache` to bypass).
