---
name: rtl-netlist-analyzer
description: Structural timing analysis of Verilog, SystemVerilog and VHDL RTL (also mixed-language) and gate-level netlists - clock-tree tracing and launch/capture clock skew (with CPPR common point), register-to-register datapath depth, SDC timing-constraint path analysis (clocks, generated clocks, clock groups, false/multicycle/max-delay exceptions, I/O delays, case analysis), clock-domain-crossing / synchronizer checks, and a bus-level schematic JSON export for drawing (visio MCP). Use when the user gives .v/.sv/.vhd/.vhdl/.vg netlists, RTL, .f file lists, .lib or .sdc files and asks about clock skew, clock tree balance, timing paths, logic depth, flop counts, clock domains, which constraint covers a path, stale or missing SDC exceptions, unconstrained CDC, synchronizers, or wants a schematic / block diagram of the RTL. Pure Python, no EDA tools needed.
---

# RTL / Netlist Structural Timing Analyzer (`rtlna`)

A dependency-free Python tool that parses RTL (Verilog, SystemVerilog, VHDL, or a mix) or gate-level
Verilog (+ optional Liberty and SDC), flattens the hierarchy to a bit-level graph, and answers
structural timing questions:
**clock skew between connected registers**, **datapath depth**, and **which SDC constraint applies
to which path** (and which constraints are missing, stale or wrong).

It is *structural* analysis: latencies are in cell stages (or rough Liberty/cellmap delays), not
sign-off STA numbers. Use it to find and explain problems quickly, then confirm in PrimeTime/Tempus.

## Running

```bash
rtlna() { python3 "${CLAUDE_SKILL_DIR:-$HOME/.claude/skills/rtl-netlist-analyzer}/scripts/rtlna.py" "$@"; }
rtlna <command> [options] -- design.sv more.vhd ...
```

The shell function works in bash and zsh (do not put the command or a list of files in one variable:
zsh does not split `$VAR` into words - write the file names out, use a glob, or a bash array). In every
example below `rtlna` means this function. If `CLAUDE_SKILL_DIR` is unset and the skill lives elsewhere
(e.g. project `.claude/skills/`), use that path. Python 3.8+ only; nothing to install.

Put `--` before the file names when they come from a user or another tool: a name starting with `-`
is then read as a file, never as an option. `-o` refuses to replace an existing file unless `--force` is given.

Design inputs (same for every command):

| option | meaning |
|---|---|
| `file.v file.sv file.vhd ...` / `-f files.f` | RTL or netlist (gz ok); language by extension (`.v .sv .svh .vh .vg` Verilog, `.vhd .vhdl` VHDL); `.f` may mix both and supports `+incdir+`, `+define+`, `-f`, `-v`, `vhdl:FILE`; duplicates are read once; `$VAR` in a `.f` is expanded only with `--expand-env` |
| `--lang vhdl\|verilog`, `vhdl:FILE` | force the language of all files / of one file (odd extensions) |
| `--top MOD` | top module or entity (auto-picked otherwise; check `summary`) |
| `-G NAME=VALUE` | top-level parameter / VHDL generic, also a compilation-unit (`$unit`) parameter (needed when a generic has no default); values: `8`, `'1'`, `true`, `x"FF"`, `even` (only for a string/enum generic). A value that does not fit the declared type (`N=abc` for an integer) is refused with a `param: cannot use -G` warning and the default is kept |
| `--arch [ENT=]ARCH` | VHDL architecture (default: the last one analysed; a warning names the choice) |
| `--lib x.lib` (repeatable) | Liberty: exact pin directions, flop/latch/ICG, clock pins, timing arcs |
| `--sdc x.sdc` (repeatable) | constraints, read in order like a Tcl `source` |
| `--cellmap map.json` | override cell kinds/pins/delays (see `examples/cellmap.example.json`) |
| `--define-clock NAME=net[,net]` | define clocks by hand when there is no SDC |
| `--time-limit S` | wall-clock limit for the whole run, SDC reading and analysis included (default 8 s whatever the input size - give e.g. `--time-limit 60` for a large design; 1..300) |
| `--delay-model liberty` | use Liberty table averages instead of 1 unit per cell |
| `-D X=1`, `-I dir` | macros / include dirs |
| `--json`, `-o file [--force]` | machine-readable output / write to a new file (`--force` replaces an existing one) |
| `-v` | print parser/elaboration warnings |
| `--limit N` | cap on enumerated start/end pairs (default 200000) |

## Commands

| command | answers |
|---|---|
| `summary` | did it parse right? top, cells by kind, registers, clocks, **cell types guessed by name** |
| `resets` | every reset net: `async` (R / clear / preset pin) or `sync` (first `if` of a clocked block on one reset-named signal), active level, flop count, clocks, what drives it (port / register = reset synchronizer / logic) |
| `hier` | instance tree |
| `clocks [--sinks] [--clock C]` | per clock: source, master, sinks, ICGs, muxes, inverted sinks, min/max stages and latency, tree skew, stage histogram; `--sinks` lists every register with its full clock path |
| `skew [--from G] [--to G] [--clock C] [--same-clock] [--flag F] [--verbose-paths]` | for every register pair **connected by a data path**: launch/capture latency, skew = capture - launch, CPPR common point, divergent branch cells, data levels, flags; `--json` also gives `clock_root_path` (root → common point) |
| `paths [--from G] [--to G] [--through NET\|CELL/PIN] [--verbose-paths]` | deepest data paths with launch/capture clocks, clock relation and the SDC exception applied |
| `pairs [--from G] [--to G] [--relation R] [--unconstrained]` | every structural start/end pair (constraint path analysis table) |
| `cdc` | crossings between unrelated/async clocks: synchronizer chain, comb logic before sync, convergence, divergence, which constraint covers it |
| `check [--severity WARN]` | SDC consistency + coverage: errors, stale exceptions, missing I/O delays, unconstrained CDC, clock-pair matrix; without `--sdc` it still reports clock/CDC findings and lists the ports that need I/O delays (INFO) |
| `cone --of NAME [--dir in\|out]` | fan-in startpoints / fan-out endpoints of a net, pin, port or register; a bus or register name without a bit select means all its bits |
| `export --format dot --clock C` / `export --format json` | clock tree as Graphviz, or the flat bit-level netlist |
| `export --format schematic [--instance P] [--flatten] [--depth N] [--cone NET]` | bus-level schematic JSON (typed cells: DFF/MUX/ADD/EQ/...; nets with widths; clock/reset flags; file:line) for drawing - schema in `references/SCHEMATIC.md` |
| `report [-n 25]` | everything above as one Markdown report |

`G` is a glob on names (`'u_core/*_reg*'`). Row count is `-n N` (0 = all). `--clock C` takes a clock name
as listed by `clocks` (matched case-insensitively; an unknown name is an error that lists the clocks).
Register names follow synthesis style: RTL `reg [7:0] q` becomes `q_reg[7]`..`q_reg[0]` with pins
`D`, `CK`, `Q`, `R`; a packed 2-D `logic [3:0][7:0] a` gives `a_reg[3][7]`..`a_reg[0][0]`; a packed
struct/typedef is flattened to one vector (`pkt_q_reg[14]`..`pkt_q_reg[0]`); generate scopes are
`label[i].`; hierarchy separator is `/`. A `type: cannot resolve` warning (`-v`) means that signal is
one node - add the package file that defines the type.

## Languages

- **Verilog / SystemVerilog**: modules, packages, typedefs (struct/union/enum), interfaces + modports
  (also interface ports and arrays of interfaces), `parameter type`, casts, `$bits/$clog2/$size`,
  unpacked arrays (expanded up to `--max-array-bits`, larger ones are one memory node), generate
  for/if/case, constant functions, `always_ff/_comb/_latch`, `unique/priority`, `inside`.
- **VHDL** (93/2008 synthesizable subset): entity/architecture, generics, std_logic(_vector),
  unsigned/signed, integer ranges (width from the range), enums, records, arrays, constants, packages
  (`use work.pkg.all`, any library name maps to the files given), functions, when/else, with/select,
  processes with `rising_edge`/`falling_edge`/`clk'event`, async/sync reset, variables, component and
  `entity work.x` instances (named/positional/`open`), for/if-generate, numeric_std operators,
  `ieee.math_real` in constants (`ceil`, `floor`, `round`, `trunc`, `log2`, `realmax`, `realmin`, `real()`),
  `maximum`/`minimum`.
  Identifiers are lower-cased; SDC names are matched case-insensitively for VHDL designs.
- **Mixed**: a VHDL unit may instantiate a Verilog module and vice versa (names matched
  case-insensitively); put all files on the command line or in one `.f`.
- Anything not modelled gives a named `-v` warning (`type:`, `param:`, `iface:`, `vhdl:`, `array:` ...) -
  never trust a result while such warnings concern the signals you are looking at.

## Workflow

1. **Sanity first**: `summary` (add `-v` if warnings > 0). Fix before trusting anything else:
   - a `RESULTS MAY BE WRONG` line (summary) or `warning: results may be wrong: ...` (stderr, every
     command) names what could not be resolved (unresolved widths/types, parameter problems, undefined
     modules, loops connected conservatively, undriven nets). Tell the user, run `-v`, and fix the input
     (missing package/header file, `-G`, missing source file) before quoting counts;
   - `undriven_nets` > 0: internal nets read but never driven - usually a missing source file or an
     unsupported construct; `-v` lists them (`undriven:`);
   - `blackbox: module/entity X not found`: the instance is kept as a black box; pin directions come from
     a VHDL component declaration or are guessed from the connections (`unknown` when they cannot be).
     A box with a clock pin (named like `clk`/`*_clk*`/`ck`/`clock`, or on a net that clocks registers) is a
     **clocked** box: its outputs are launched by that clock and its inputs are captured by it (no data arc
     from the clock, outputs never become clocks). A box without one is combinational: every input reaches
     every output (through one hub node). `cdc` tags crossings `INTO-BLACKBOX(X: unknown)`,
     `THROUGH-BLACKBOX(X: unknown)` or `FROM-BLACKBOX(X: unknown)` - a black box may be the synchronizer, so
     say the verdict is unknown and give the source file for exact results;
   - `package: P not found`: a VHDL `use lib.P.all` with no file for P; its constants, types and functions
     are unknown (widths may be guesses) - give the package file;
   - wrong `top` → `--top`; heuristic cell types listed → give `--lib` or `--cellmap`;
   - `gate classes` shows what each comb cell was recognised as (AOI21, OAI22, FA, HA, MUX2, NAND2+1INV ...);
     TSMC (`...BWP...`), ARM, sky130 and generic names are understood; Liberty `function` wins when given;
     a class ending in `?` (TSMC `IOA`, `MAOI22`, `MOAI22`, `IAOI`...) is a name-convention guess - confirm with `--lib`
     before trusting the clock edge through it (REFERENCE §8a);
   - `unclocked_registers` > 0 or unexpected clocks → check SDC clock sources / `--define-clock`;
   - `param: ... has no default` → give `-G NAME=VALUE`; `vhdl: entity X has architectures` → check
     the chosen one or pass `--arch`;
   - to answer "how many flops / which clock domains": `clocks` (sinks per clock) and `summary`;
     a `range: cannot evaluate` or `param:` warning on a signal means its width (and the count) is not
     reliable - give the generic with `-G`;
   - to answer "which resets / async or sync / active level": `resets` (one row per reset net with its
     flop count; the `from` column names the ports/registers that drive an internal reset; a flop can have
     both an async and a sync reset - one row each; a reset tied to a constant is `async (tied inactive)` /
     `sync (tied inactive)` and is not counted as a reset);
     `cone --of <reset> --dir out` lists the registers it reaches. A `vhdl: asynchronous reset
     condition not recognised` warning names a process whose reset was guessed.
2. **Clock skew analysis**
   1. `clocks` - look at max_skew, min/max stages, ICG/mux counts, inverted sinks per clock.
   2. `skew -n 30 --verbose-paths` - pairs sorted by |skew|. Read the flags:
      - `HOLD-RISK` capture clock later than launch and data path ≤ `--hold-levels` (default 2) levels;
      - `SETUP-SKEW` capture earlier than launch by a large amount;
      - `HALF-CYCLE` launch/capture on opposite edges (inverter / negedge flop);
      - `ICG-DIFF` gated on one branch only; `CDC` unrelated clocks (skew not meaningful).
   3. The **common point** is where launch and capture clock paths diverge (CPPR point); the branch
      lists are the cells that create the skew - that is what to rebalance.
   4. `export --format dot --clock CLK -o tree.dot` to draw the tree.
3. **Timing-constraint path analysis**
   1. `check` - start with ERROR rows, then WARN. Typical findings and meaning are in
      `references/REFERENCE.md` (§ Check findings).
   2. The **clock-pair matrix** shows, for each launch→capture clock pair, how many paths exist and how
      many are covered by false path / max-min delay / multicycle / nothing. `unrelated` pairs with
      `no-exc > 0` are real CDC holes (STA will time them as synchronous).
   3. `paths --to <reg>` or `pairs --from X --to Y` to show exactly which exception applies to a path
      (`exceptions` column, with SDC line numbers). `pairs --unconstrained --relation unrelated` lists
      the CDC paths needing constraints.
   4. `cdc` to judge whether each crossing is properly synchronized before proposing a false path.
      Asynchronous input ports are checked when the SDC gives them `set_input_delay` on a clock of
      their own (a virtual clock is fine); without that, input ports are not CDC sources (`cdc` says so).
4. **Schematic / block diagram** (for the visio MCP or to explain structure):
   1. `hier` to pick the block; then
      `export --format schematic --instance <path> --depth 1 -o blk.sch.json` (one level), or
      `--cone '<net glob>' --depth 3` around a signal, or `--flatten` for a small block.
   2. Read the stderr counts; keep a drawing under a few hundred cells (narrow with `--instance`/`--cone`).
      The export checks itself (one driver per net bit, every net declared); a `schematic: multiple
      drivers` warning means extra drivers were moved to `<net>$drvN` nets (input not fully resolved),
      and a broken export is refused with an error and nothing written.
   3. Hand the JSON file path to the visio MCP schematic tool (it must read schema `rtlna-schematic/1`;
      older visio-mcp builds show 0 cells - update the visio MCP). Field meanings: `references/SCHEMATIC.md`.
5. **Report**: `report -o timing_report.md` for a shareable document. When summarizing for the user,
   quote concrete register/cell names, the numbers, and SDC line numbers; propose specific SDC fixes
   (e.g. `set_clock_groups -asynchronous -group CLKA -group CLKB`, matching `-hold` MCP).

## Interpreting numbers (be explicit with the user)

- Default delay model: **1 unit per cell**, so latency = number of clock-tree cells; data `levels` =
  cells on the longest path. With `--delay-model liberty`, delays are averaged Liberty table values
  (load/slew ignored) - good for ranking, not for slack.
- RTL is modelled as pseudo-cells: each `assign`/`always_comb` result is one level, logic inside an
  `always_ff` adds one level, `+ - *` give carry-chain bit dependencies, bitwise/`?:` are bit-exact.
  RTL depth is therefore *relative*; gate-level depth is real cell count.
- Path `relation`: `same`, `sync` (derived from the same master), `async-declared`/`exclusive-declared`
  (set_clock_groups), `unrelated` (different masters, no groups), `unclocked`/`io`.

## Limitations (mention when relevant)

- No wire/load delay, no slew, no OCV/derates; clock uncertainty and latency SDC are recorded only.
- `set_case_analysis` cuts arcs from constant nets and selects one leg of library muxes and of RTL
  `assign y = s ? a : b` (also `!s`, `~s`, `s == 0/1`); it does not do full constant propagation through
  arbitrary logic, so other conditions keep both clocks on the register.
- Tcl control flow (`foreach`, `if`, `proc`) in SDC is not executed - use a `write_sdc` output.
- RTL: `defparam`, instance arrays, classes/assertions/UVM (skipped) and VHDL non-synthesizable code
  (files, access types, `wait for`) are not modelled (warned with `-v`); latches inferred from plain
  `always @(*)` are treated as combinational in the timing graph (the schematic draws them as `LATCH`).
- `for` loops in always blocks / processes with constant bounds (up to 1024 iterations, and a total
  unrolling budget per run) are unrolled; other loops (and a whole nest whose inner loop is too big) are
  connected conservatively with a `loop:` warning.
- SDC `-regexp` patterns with nested quantifiers, back-references or look-around are refused; very large
  SDC object lists stop at a work budget with an `sdc-parse` error (see REFERENCE § Limits).
- Huge netlists (≫1M cells) are slow in pure Python: use `--from/--to` filters and `--limit`.

More detail - option reference, JSON fields, check catalogue, cellmap format: `references/REFERENCE.md`.
Schematic JSON schema: `references/SCHEMATIC.md`.
Examples to try: `examples/` (`gate_demo.v` + `demo.lib` + `gate_demo.sdc`, `rtl_demo.sv` + `rtl_demo.sdc`,
`vhdl_demo.vhd` with `vhdl_demo.expected.txt` and `vhdl_demo.schematic.json`).

## Visio diagrams

Schematic of the RTL: `export --format schematic ... -o x.sch.json`, then give `x.sch.json` to the visio
MCP's schematic tool (see the hand-off notes at the end of `references/SCHEMATIC.md`).

### Highlighting skew paths

With the visio MCP server installed, write the pairs to JSON and pass them to `create_visio_schematic`:

    rtlna skew design.v --same-clock -n 0 --json > skew.json
    create_visio_schematic(netlist=<subcircuit .v/.json>, save_path=out.vsdx, skew="skew.json",
                           skew_pairs="_442_->_421_/D, _416_->_415_")   # or "3" = the 3 largest |skew|

Each pair becomes one page: shared clock path purple, launch branch red, capture branch blue, data path
green, an orange marker at the common point (CPPR), tinted launch/capture registers and a legend.
Use `-n 0` so zero-skew pairs are in the file too (the default keeps the top 50 rows).
