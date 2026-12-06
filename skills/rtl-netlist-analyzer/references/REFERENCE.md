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
| packed types | `logic [3:0][7:0] a` = 32 bits named `a[3][7]` .. `a[0][0]` (registers `a_reg[3][7]`); typedefs from the module, a package (`pkg::t`, `import pkg::*`) or the compilation unit are resolved, including parameter-dependent ones; `t [1:0] x` adds dims outside the typedef's own; packed struct = sum of members, flattened to `[W-1:0]` like synthesis (`s_reg[14]`); packed union = widest member; enum = its base type (`enum logic [2:0]` = 3 bits; no base type: bits of the largest member value); `int`/`integer` 32, `byte` 8. `parameter type T = ...` and `#(.T(logic [5:0]))` overrides are resolved; struct fields `s.f`, `s.a.b[3:0]` map to their exact bits; casts `T'(x)`, `8'(x)`, `signed'(x)` resize; a signed operand (`signed'(x)`, `$signed(x)`, a net declared `signed`, `int`) is sign-extended when widened by a size cast or by the assignment (the upper bits come from its MSB), unsigned ones are zero-extended. In VHDL `resize`, `sxt`, `signed(...)`, `conv_signed` and `to_signed` of a `signed` value sign-extend, `ext`/`unsigned` zero-extend. Compilation-unit (`$unit`) `parameter`/`localparam`, typedefs and functions (outside any module, also from an included header) are visible to every module and to `-G`. A type that cannot be resolved (unknown name, name defined in several packages none of which is imported) gives the `-v` warning `type: cannot resolve type T of SIG` and the signal stays one node |
| unpacked array `logic [3:0] a [4]`, VHDL `array of slv` | up to `--max-array-bits` (default 16384) bits: one register per element bit (`a_reg[2][3]`), dynamic-index reads/writes connect to every element; larger: one node `m`, written by one `RTL_MEM` register (`array:` warning) |
| interfaces | `bus_if u_bus(...)` creates nets `u_bus.<signal>`; interface ports (`bus_if.master m`, `interface m`, arrays `u_arr[1]`) are bound to the connected instance, so `m.data` is `u_bus.data`; modport directions give the port directions of a top-level interface port |
| gate primitives (`and`, `not`, `bufif1` ...) | cells |
| `generate for/if/case` | unrolled / evaluated (string parameter compares, constant functions, `$bits`, enum constants); scope prefix `label[i].` |
| VHDL | translated to the same graph: process with `rising_edge(clk)` (or `clk'event and clk='1'`, `wait until`) = `always_ff`, `if <reset condition> then ... elsif rising_edge(clk)` = async reset (forms below), other processes = combinational (latch if a path keeps the value); variables are followed in statement order, a variable read before it is written in a clocked process is a register (`v_reg`); records flatten like packed structs (first field = MSB); integer `range 0 to 15` = 4 bits; enums use `ceil(log2(n))` bits; identifiers lower-case |
| `for` loops in processes / always blocks | constant bounds (generics, `'high`, `$high`, up to 1024 iterations, nested too): unrolled, so `r(i) <= r(i-1)` is an exact shift chain; a loop with `exit`/`next`/`break`, a non-constant bound or a body that writes the loop variable is not unrolled: every element it writes depends on everything it reads and on its conditions, with a `loop:` warning |
| mixed languages | a module/entity instantiated from the other language is found by case-insensitive name; ports and generics map case-insensitively; VHDL positional maps use the entity/component port order |
| hierarchy | flattened, separator `/`; port nets merge with the upper-level net name |
| SystemVerilog packages | `parameter`/`localparam` and `typedef enum` members are collected; `pkg::NAME`, `import pkg::*` names and enum-typed parameters (`.RegFile(ibex_pkg::RegFileLatch)`) evaluate in ranges, overrides and generate-if |
| header parameter / VHDL generic with no default | must be set by the instance (positional `#(4)`, named `#(.N(4))`, `generic map`) or, for the top, with `-G N=4`; otherwise warning `param: ... has no default and no override` and widths using it are not evaluated |

`SYNTHESIS` is defined by default (`--no-synthesis` to turn it off), as a synthesis tool would: it drops
simulation-only code and assertion/coverage macro bodies (e.g. lowRISC `prim_assert`), which otherwise
can be mis-parsed into extra logic. Labelled concurrent assertions (`name: assert property (...) else
begin ... end`), attributes `(* ... *)`, macro calls whose arguments span several lines, macro default
arguments and `` `ifdef `` inside macro bodies are handled. Struct/array-valued parameters are not
evaluated (warned); `always_comb` blocks are modelled per block, so large decoders can show false
combinational loops - clock tracing is not affected. Unsupported constructs (program/class/config,
`defparam`, VHDL file/access types) are skipped with a named warning.

Bit dependencies in RTL expressions: wiring, bitwise ops, `~`, `?:` map bit *k* to bit *k* (plus the
`?:` condition to every bit); `+ - *` map bit *k* to operand bits `0..k`; anything else
(shifts by variables, comparisons, reductions, function calls) is all-bits-to-all-bits.

Startpoints: register outputs (flop, latch, macro) and primary inputs.
Endpoints: register data pins (`D`, `SI`, `SE`, `E`...), ICG enable pins, async pins
(`--include-async`), primary outputs.

### Reset forms (`resets`, `R` pins, schematic `DFFR`)

An asynchronous reset is a condition tested before the clock edge in the same process / always block:

| form | recognised as |
|---|---|
| VHDL `if rst = '1'` / `if rst_n = '0'` | reset `rst` active high / `rst_n` active low |
| VHDL constant on the left: `if '0' = rst_n`, `if C_ON = rst`, `if to_stdulogic(G) = rst` | same as above (either operand order; the constant may be a generic or constant, also through a conversion function) |
| VHDL `if rst_n /= '1'`, `if not rst_n`, `if (not rst_n) = '1'`, boolean `if rst` | active low / active low / active low / active high |
| VHDL `if rst = RST_ACTIVE` (generic polarity) | the level is evaluated from the generic (`-G RST_ACTIVE='1'` changes it) |
| VHDL `if rst = '1' or rst_n = '0'` | two resets, both on `R` |
| Verilog `always @(posedge clk or negedge rst_n) if (!rst_n)` / `if (rst_n == 1'b0)` / `if (1'b0 == rst_n)` | `rst_n` active low (level from the `if`, else from the edge keyword) |

Any other VHDL reset condition gives the warning `vhdl: FILE:LINE: asynchronous reset condition not
recognised (...)`; all its signals are then treated as resets. In `resets`, `active` is `high`/`low` when
the `if` condition was evaluated, `low?`/`high?` when it comes from the edge keyword (Verilog) or a
library pin name (`RN`, `CDN`, `SN` ... low), `mixed (...)` when registers use the net with both levels.

A **synchronous** reset is reported when the first `if` of a clocked block tests one 1-bit signal whose
name looks like a reset (`rst`, `reset`, `srst`, `clr`, `clear`, `init`, with `_n`/`_b`/`_ni` suffixes);
it is data logic in the timing graph (on `D`), so it is only listed by `resets`, never on `R`. In a block
with an async reset the first `if` of the clocked branch is checked the same way
(`if (arst) ... else if (srst) ...`, VHDL `elsif rising_edge(clk) then if srst = '1'`), so a flop can be listed
under both. A reset net tied to a constant (e.g. a reset style chosen by a generic) is listed as
`async (tied inactive)` / `sync (tied inactive)` (`ACTIVE` when tied to its active level) and is not counted in
"N of M registers have an async reset".

SystemVerilog procedural blocks: variables declared inside `begin ... end` (also `automatic`, with an
initialiser, in a labelled block) keep their declared width; a read after a blocking `=` in the same block
sees the new value (also in `always_ff`), so `t = d; q <= t;` gives `q_reg/D = d`. A blocking target that
nothing outside the block reads gets no register; one that is read elsewhere stays a register.
Narrower values and unsized literals (`'b0`, `0`) are zero-extended to the target of a continuous assignment.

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

Names in VHDL-derived designs are lower case; when the design contains VHDL, a pattern that matches
nothing is retried case-insensitively, so `get_ports CLK` finds `clk`.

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
| `sdc` | INFO | without `--sdc`: clocks were auto-detected; I/O delays and exceptions are not checked |
| `io` (no SDC) | INFO | one row per port that reaches / is driven from registers (it will need `set_input_delay` / `set_output_delay`) |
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

`SYNC-2FF`/`SYNC-3FF` (capture flop drives only a same-clock flop whose D pin has no other fan-in except
primary inputs, constants or other non-crossing registers of the same clock - the flop's own synchronous
reset / enable), a single crossing bit entering the capture flop together with such signals only is not
`COMB-LOGIC-BEFORE-SYNC`;
`NO-SYNC`, `COMB-LOGIC-BEFORE-SYNC` (logic between domains → glitch risk), `CONVERGENCE(n sources)`
(several source bits combined → incoherent sampling), `ASYNC->ICG-ENABLE`, `ASYNC->MACRO`,
`ASYNC-RESET-CROSSING`; with black boxes (undefined modules): `INTO-BLACKBOX(X: unknown)` (the capture is a
clocked black box), `THROUGH-BLACKBOX(X: unknown)` (the path crosses a combinational black box; replaces the
sync verdict), `FROM-BLACKBOX(X: unknown)` (the source is a clocked black box) - the synchronizer may be inside
the box, so the verdict is unknown. Sources are registers and input ports; an input port is a source only when the SDC
gives it `set_input_delay` on a clock (a virtual clock is fine) unrelated to the capture clock - without
an SDC, `cdc` says input ports are not checked. `Divergence` lists source registers feeding several crossing captures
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

## 9. Schematic export

`export --format schematic` writes the bus-level JSON described in `references/SCHEMATIC.md`.

## 10. Performance and limits

~160k cells / 10k flops parse + elaborate in ≈9 s and ≈650 MB on a laptop. `paths` is linear in the
design; `skew`, `pairs`, `cdc`, `check` and `report` enumerate start/end pairs by endpoint cone - on
large designs restrict with `--to`/`--from` and keep `--limit`. Parsed Liberty is cached in
`~/.cache/rtlna/` (`--no-cache` to bypass).

Guards against hostile input (each stops with a message, never a traceback):

| budget | limit |
|---|---|
| wall clock for the whole run (parse, elaborate, SDC reading, analysis, schematic) | `--time-limit` 1..300 s, default 8 s for the whole run however many / large the inputs (Liberty and cell map included; raise it for large designs) |
| options | `--max-array-bits` ≤ 1048576, `--limit` ≤ 5000000, `--max-cells` ≤ 1000000 (larger values are an error) |
| source text | 128 MB per run (Verilog after preprocessing + VHDL); one file 64 MB; an HDL/SDC `.gz` expands to at most 4x its size (4 MB minimum) and all `.gz` together to 16 MB per run; a Liberty `.gz` at most 12x (8 MB minimum); Liberty is tokenised as a stream (bounded memory) and read under the time limit |
| includes | nesting 32, 64 MB of included text (an include counts at least 1 KB), 20000 include directives |
| file lists | nesting 32, 100000 entries; duplicate files are read once; `$VAR` is not expanded unless `--expand-env` |
| constants | constant functions: 20000 statements per call and 1M per run in total; values ≤ 65536 bits, exponents ≤ 4096, shifts ≤ 65536; SDC `expr` uses its own evaluator (no `eval`), results ≤ 4096 bits, Tcl strings ≤ 1 MB |
| vectors | one declared vector ≤ 32768 bits (wider: one node, `range:` warning, counted in `results may be wrong`); arrays `--max-array-bits` |
| graph | a fan-in of more than 65536 input x output bits goes through one hub node (adds one level); a black box or library cell without timing arcs whose inputs x outputs exceed 1024 bits goes through one hub node per cell (memory grows with the sum of the bits); design budgets of 150000 cells, 2M pin connections, 30000 instances and 1.5M net bits, all raised with the input size |
| nesting | expressions nested more than 200 brackets are connected conservatively (`expr:` warning); VHDL expressions 100 |
| generate / loops | generate loops ≤ 65536 iterations; process loops unrolled up to 1024 iterations each, 262144 iterations and 4M tokens per run in total; a nest whose inner loop is not unrolled stays one loop (connected conservatively) |
| SDC | one list value ≤ 200000 elements (`list`, `concat`, substitution); `[...]`/`$x(...)` nesting ≤ 200; a work budget of max(1M, 10 x (cells + net bits)) object visits per SDC run; glob patterns are matched in linear time; `-regexp` patterns ≤ 256 characters, no quantified group that contains a quantifier or `|` (`(a+)+`, `(a|b)?`, `(a*){2,5}`), no back-references (also named) / look-around, at most 3 variable quantifiers (`*` `+` `?` `{m,n}` `{m,}`), names over 512 characters are not tried (each refusal is an `sdc-parse` error) |
| roots | `--allow-root` / `RTLNA_ALLOWED_DIRS` must name at least one directory; under a root the Liberty cache is off; a missing file and a file outside the roots give the same `not allowed` message |
| output | `-o` never replaces an existing file without `--force`, refuses a FIFO/socket/device (except `/dev/null`, `/dev/stdout`) also with `--force`, and names a missing directory; it writes a temporary file (no symlink following) in the target directory and renames it |
