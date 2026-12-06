---
name: rtl-netlist-analyzer
description: Structural timing analysis of Verilog/SystemVerilog RTL and gate-level netlists - clock-tree tracing and launch/capture clock skew (with CPPR common point), register-to-register datapath depth, SDC timing-constraint path analysis (clocks, generated clocks, clock groups, false/multicycle/max-delay exceptions, I/O delays, case analysis), and clock-domain-crossing / synchronizer checks. Use when the user gives .v/.sv/.vg netlists, RTL, .lib or .sdc files and asks about clock skew, clock tree balance, timing paths, logic depth, which constraint covers a path, stale or missing SDC exceptions, unconstrained CDC, or synchronizers. Pure Python, no EDA tools needed.
---

# RTL / Netlist Structural Timing Analyzer (`rtlna`)

A dependency-free Python tool that parses RTL or gate-level Verilog (+ optional Liberty and SDC),
flattens the hierarchy to a bit-level graph, and answers structural timing questions:
**clock skew between connected registers**, **datapath depth**, and **which SDC constraint applies
to which path** (and which constraints are missing, stale or wrong).

It is *structural* analysis: latencies are in cell stages (or rough Liberty/cellmap delays), not
sign-off STA numbers. Use it to find and explain problems quickly, then confirm in PrimeTime/Tempus.

## Running

```bash
RTLNA="python3 ${CLAUDE_SKILL_DIR:-$HOME/.claude/skills/rtl-netlist-analyzer}/scripts/rtlna.py"
$RTLNA <command> [design inputs] [command options]
```

If `CLAUDE_SKILL_DIR` is unset and the skill lives elsewhere (e.g. project `.claude/skills/`), use
that path. Python 3.8+ only; nothing to install.

Design inputs (same for every command):

| option | meaning |
|---|---|
| `file.v file.sv ...` / `-f files.f` | RTL or netlist (gz ok); `.f` supports `+incdir+`, `+define+`, `-f`, `-v` |
| `--top MOD` | top module (auto-picked otherwise; check `summary`) |
| `--lib x.lib` (repeatable) | Liberty: exact pin directions, flop/latch/ICG, clock pins, timing arcs |
| `--sdc x.sdc` (repeatable) | constraints, read in order like a Tcl `source` |
| `--cellmap map.json` | override cell kinds/pins/delays (see `examples/cellmap.example.json`) |
| `--define-clock NAME=net[,net]` | define clocks by hand when there is no SDC |
| `--delay-model liberty` | use Liberty table averages instead of 1 unit per cell |
| `-D X=1`, `-I dir` | macros / include dirs |
| `--json`, `-o file` | machine-readable output / write to file |
| `-v` | print parser/elaboration warnings |
| `--limit N` | cap on enumerated start/end pairs (default 200000) |

## Commands

| command | answers |
|---|---|
| `summary` | did it parse right? top, cells by kind, registers, clocks, **cell types guessed by name** |
| `hier` | instance tree |
| `clocks [--sinks] [--clock C]` | per clock: source, master, sinks, ICGs, muxes, inverted sinks, min/max stages and latency, tree skew, stage histogram; `--sinks` lists every register with its full clock path |
| `skew [--from G] [--to G] [--clock C] [--same-clock] [--flag F] [--verbose-paths]` | for every register pair **connected by a data path**: launch/capture latency, skew = capture - launch, CPPR common point, divergent branch cells, data levels, flags; `--json` also gives `clock_root_path` (root → common point) |
| `paths [--from G] [--to G] [--through NET\|CELL/PIN] [--verbose-paths]` | deepest data paths with launch/capture clocks, clock relation and the SDC exception applied |
| `pairs [--from G] [--to G] [--relation R] [--unconstrained]` | every structural start/end pair (constraint path analysis table) |
| `cdc` | crossings between unrelated/async clocks: synchronizer chain, comb logic before sync, convergence, divergence, which constraint covers it |
| `check [--severity WARN]` | SDC consistency + coverage: errors, stale exceptions, missing I/O delays, unconstrained CDC, clock-pair matrix |
| `cone --of NAME [--dir in\|out]` | fan-in startpoints / fan-out endpoints of a net, pin, port or register |
| `export --format dot --clock C` / `export --format json` | clock tree as Graphviz, or the flat netlist |
| `report [-n 25]` | everything above as one Markdown report |

`G` is a glob on names (`'u_core/*_reg*'`). Row count is `-n N` (0 = all).
Register names follow synthesis style: RTL `reg [7:0] q` becomes `q_reg[7]`..`q_reg[0]` with pins
`D`, `CK`, `Q`, `R`; a packed 2-D `logic [3:0][7:0] a` gives `a_reg[3][7]`..`a_reg[0][0]`; a packed
struct/typedef is flattened to one vector (`pkt_q_reg[14]`..`pkt_q_reg[0]`); generate scopes are
`label[i].`; hierarchy separator is `/`. A `type: cannot resolve` warning (`-v`) means that signal is
one node - add the package file that defines the type.

## Workflow

1. **Sanity first**: `summary` (add `-v` if warnings > 0). Fix before trusting anything else:
   - wrong `top` → `--top`; heuristic cell types listed → give `--lib` or `--cellmap`;
   - `gate classes` shows what each comb cell was recognised as (AOI21, OAI22, FA, HA, MUX2, NAND2+1INV ...);
     TSMC (`...BWP...`), ARM, sky130 and generic names are understood; Liberty `function` wins when given;
     a class ending in `?` (TSMC `IOA`, `MAOI22`, `MOAI22`, `IAOI`...) is a name-convention guess - confirm with `--lib`
     before trusting the clock edge through it (REFERENCE §8a);
   - `unclocked_registers` > 0 or unexpected clocks → check SDC clock sources / `--define-clock`.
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
4. **Report**: `report -o timing_report.md` for a shareable document. When summarizing for the user,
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
- RTL: interfaces, `defparam`, generate-`case` and instance arrays are approximated (warned with `-v`);
  latches inferred from plain `always @(*)` are treated as combinational.
- Huge netlists (≫1M cells) are slow in pure Python: use `--from/--to` filters and `--limit`.

More detail - option reference, JSON fields, check catalogue, cellmap format: `references/REFERENCE.md`.
Examples to try: `examples/` (`gate_demo.v` + `demo.lib` + `gate_demo.sdc`, `rtl_demo.sv` + `rtl_demo.sdc`).

## Highlighting skew paths in a Visio diagram

With the visio MCP server installed, write the pairs to JSON and pass them to `create_visio_schematic`:

    rtlna skew design.v --same-clock -n 0 --json > skew.json
    create_visio_schematic(netlist=<subcircuit .v/.json>, save_path=out.vsdx, skew="skew.json",
                           skew_pairs="_442_->_421_/D, _416_->_415_")   # or "3" = the 3 largest |skew|

Each pair becomes one page: shared clock path purple, launch branch red, capture branch blue, data path
green, an orange marker at the common point (CPPR), tinted launch/capture registers and a legend.
Use `-n 0` so zero-skew pairs are in the file too (the default keeps the top 50 rows).
