# Schematic export (`export --format schematic`) - JSON schema `rtlna-schematic/1`

A bus-level, drawable view of the elaborated design, meant for drawing tools (the visio MCP) and for
reading by a model. Multi-bit registers, muxes and operators stay **one cell with a width**; nothing is
exploded per bit. Example: `examples/vhdl_demo.schematic.json` (from `examples/vhdl_demo.vhd`).

```bash
rtlna export design.sv --format schematic -o design.sch.json            # one view per instance
rtlna export design.sv --format schematic --flatten -o flat.json         # one flat view
rtlna export design.sv --format schematic --instance u_core/u_alu        # only that subtree
rtlna export design.sv --format schematic --depth 1                      # top + 1 level; deeper = boxes
rtlna export design.sv --format schematic --cone 'cnt*' --depth 3        # fan-in/out of matching nets
```

| option | effect |
|---|---|
| `--top MOD` | top module (as for every command) |
| `--instance PATH` | root of the export: that instance (path as in `hier`, `/`-separated) and everything below it |
| `--no-flatten` (default) | one *view* per instance (module body), instances drawn as `INST` boxes |
| `--flatten` | one view: instances dissolved, their cells named `u_a/u_b/<cell>`, child port nets merged with the parent nets they connect to |
| `--depth N` | without `--cone`: instance levels below the root that get their own view (deeper instances stay `INST` boxes); with `--flatten`, deeper instances stay boxes too |
| `--cone GLOB` | keep only cells within `--depth` (default 4) cell levels of the nets whose name matches `GLOB` (fan-in and fan-out); a register next to a seed net is crossed, further registers end the cone |
| `--max-cells N` | cell limit (default 20000); `truncated: true` when hit |

The cell count, net count and view count go to stderr; check `-v` warnings (a `schematic:` warning
names a block that was drawn approximately).

## Top level

```json
{ "schema": "rtlna-schematic/1", "top": "vhdl_demo", "root": "", "flatten": false, "depth": null,
  "truncated": false, "views": [ ... ], "stats": {"views": 3, "cells": 12, "nets": 23},
  "cone": {"pattern": "cnt*", "depth": 3, "seed_nets": 2} }
```

`root` is the `--instance` path (`""` = top). `cone` is present only with `--cone`.

## View (one per instance; the top / root is path `""` / the root path)

| field | meaning |
|---|---|
| `path` | instance path (`""` for the top, `u_core/u_alu`, generate scopes `g_lane[1].u_st`) |
| `module` | module / entity name; `lang` `verilog` or `vhdl`; `src` = `file:line` of its declaration |
| `ports` | `{name, dir in/out/inout, width, net, bits?}` in declaration order; interface ports: `{name, dir: "inout", interface: true, width, nets: [...]}` |
| `nets` | `{name, width}` plus flags `clock` (part of a clock tree), `reset` (drives an async reset/set), `temp` (an unnamed operator result, names start with `$`), `external` (signal of an interface / scope declared outside this view) |
| `cells` | see below; ids `c1, c2 ...` are unique per view |

Net names are local to the view (no instance prefix; generate scopes keep `label[i].`). In `--flatten`
mode names are full paths. Bit numbering of every net is `[width-1:0]`, MSB first, regardless of the
HDL range direction (`to`/`downto`, `[0:7]`).

## Cell

```json
{"id": "c4", "name": "cnt_reg", "type": "DFFR", "width": 8, "src": "vhdl_demo.vhd:42",
 "pins": [{"name": "D", "dir": "in", "net": "$mux3", "width": 8},
          {"name": "CK", "dir": "in", "net": "clk_a", "width": 1},
          {"name": "R", "dir": "in", "net": "rst_n", "width": 1},
          {"name": "Q", "dir": "out", "net": "cnt", "width": 8}],
 "params": {"reset_value": "{8{1'b0}}"}}
```

A **pin** is `{name, dir, width}` (`dir` is `in`, `out`, `inout`, or `unknown` on a black box whose pin
direction could not be guessed) plus exactly one of:
- `net` (+ optional `bits: [hi, lo]` when it uses a slice of the net),
- `const` (literal text as written in the source, e.g. `"8'h00"`, `"S_IDLE"`, `"{8{1'b0}}"`; a parameter,
  VHDL generic or constant used in an expression appears by its **name** (`"width_g"`, lower-case for
  VHDL), not its value - look the value up in `summary`/`-G`; a generate-loop index (VHDL `for ... generate`,
  SV `genvar`) is replaced by its value in each copy (`"0"`, `"1"`); an expression of constants is evaluated
  (`"1'd1"`); VHDL `'1'` appears as `"1'b1"`),
- `interface: true, nets: [...]` (interface bundle on an `INST`),
- `unconnected: true`.

A pin that needs bits from several nets gets a helper `CONCAT` (inputs) or `SPLIT` (outputs) cell and a
`$pinN` net, so every pin names a single net. Each net bit has at most one driver (an `out` pin or an
input port). The export checks this itself before writing: when an unresolved input would give a net bit
two drivers, the extra drivers are moved to new nets `<net>$drvN` (stderr `schematic: multiple drivers`);
a file that still breaks the rules is refused (`schematic export refused`, nothing written). A net read
but never driven is reported on stderr (`... read but has no driver`).

| type | pins | params / meaning |
|---|---|---|
| `DFF` `DFFR` `DFFE` `DFFRE` | `D`, `CK`, `R` (async reset/set, R types), `E` (enable, E types), `Q`; `RV` when the reset value is a signal | `edge: "neg"` falling edge; `reset_value` |
| `LATCH` | `D`, `G`, `Q` | |
| `MUX` | `S`, `D0`, `D1` (2:1, `S`=1 selects `D1`) or `D0..Dn-1` + `cases` labels (case/select; last may be `default`); `Y` | `inputs`; `op: "index"` = dynamic bit/element select `A[S]` |
| `ADD` `SUB` `MUL` | `A`, `B`, `Y` | `op` (`neg` for unary minus) |
| `CMP` `EQ` | `A`, `B`, `Y` (1 bit) | `op` (`<`, `>=`, `==`, `!=` ...) |
| `AND` `OR` `XOR` `XNOR` | `A`, `B`, `Y` | `op` (`&&`/`||` are 1-bit) |
| `NOT` `BUF` | `A`, `Y` | `BUF` = plain connection `assign y = a` |
| `REDUCE` | `A`, `Y` (1 bit) | `op` `&`, `|`, `^`, `~&` ... |
| `SHIFT` | `A`, `B`, `Y` | `op` |
| `CONCAT` / `SPLIT` | `I0..` (MSB first) -> `Y` / `A` -> `O0..` | `repeat` for `{N{x}}` |
| `CONST` | `A` (const) or `Y` only | constant driver; `value` = the literal or the evaluated number (always present, e.g. `"4'h5"`, `"'0"`, `"8'd17"`; never expression text). When it cannot be evaluated: `value: "'x"`, `value_unknown: true` and the source text in `expression` |
| `LOGIC` | `A`, `B`/`I0..`, `S`, `D`, `Y` | generic box: `op` = `function` (+ `function` name; the result width comes from the other operand or the target, `width_unknown: true` when neither gives it), `inside`, `expression` (unparsed), `index_write` (`mem[S] <= D`, `A` = old value) |
| `INST` | one pin per port (connection in the parent's nets) | `module`; `instance_path`; `drawn` (true when the instance has its own view in this file) |
| `CELL` `ICG` | library / leaf cell pins | `cell`, `kind`, `function`; `blackbox: true` for an instance of a module/entity that was not given (pins from its VHDL component or guessed from the connections) |

Widening: a value narrower than its target is zero-extended (`CONCAT` with a `const` 0 part) or, when it
is signed (`signed'(x)`, `$signed(x)`, a net declared `signed`), sign-extended (`CONCAT` repeating the MSB
slice `bits: [n, n]`).

How RTL maps to cells: an `always_ff` / clocked process becomes one register cell per assigned
variable (all its bits), fed by a MUX tree built from the if/elsif/case structure; "keep the old value"
branches become the enable (`E`) or feed the register output back into the MUX; a first `if` on an
async reset signal becomes `R` + `reset_value`. Combinational blocks become the same MUX trees driving
the net; a path that keeps the old value makes it a `LATCH`. Blocking assignments and VHDL variables
are followed in order (a variable read before it is written in a clocked process is a register).

Bus folding: per-bit cells made by a loop or generate over constant indices (`y[i] = s ? a[i] : b[i]`,
`assign r[i] = a[W-1-i]`) are merged into one bus-wide cell of the same type; the merged cell has
`params.folded` = number of bit cells merged.

## Limits

- `for` loops with constant bounds inside procedural blocks are unrolled (one copy of the body per
  iteration); other loops are drawn as one generic iteration (`schematic:` warning; the loop variable
  appears as a net driven by a `LOGIC` cell with `op: "loop_index"`). Generate loops are unrolled normally.
- Partially assigned vectors are composed bit-exactly; writes with a run-time index become
  `LOGIC index_write`.
- `src` is the file and line of the statement's block (for assigns: the assign line).
- Big designs: use `--instance`, `--depth` or `--cone`; the full ibex core is ~4k cells / 4.8k nets.

## Handing it to the visio MCP

Write the JSON to a file and pass that path to the visio MCP's schematic tool (one page per view, or one
page for `--flatten`). Recommended: `--instance` + `--depth 1` for a block diagram of one level, `--cone`
for a debug view around a signal, `--flatten` only for small blocks. Pins carry `dir`, so inputs can be
placed left and outputs right; `clock`/`reset` net flags can be coloured; `src` gives a hover/tooltip.
