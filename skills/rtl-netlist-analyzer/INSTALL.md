# Installing the `rtl-netlist-analyzer` skill

A Claude Code skill is a folder containing `SKILL.md`. Claude Code loads skills from:

- **personal** (all projects): `~/.claude/skills/<skill-name>/`
- **project** (shared through git): `<repo>/.claude/skills/<skill-name>/`

Requirements: Python 3.8 or newer (`python3 --version`). No pip packages, no EDA tools.

## Option A - personal install (recommended)

macOS / Linux:

Copy only the publishable parts (never `qa/`: build/QA scratch and third-party test designs):

```bash
SRC=/path/to/rtl-netlist-analyzer          # this folder
DST=~/.claude/skills/rtl-netlist-analyzer
mkdir -p "$DST"
cp -R "$SRC/SKILL.md" "$SRC/INSTALL.md" "$SRC/references" "$SRC/scripts" "$SRC/examples" "$SRC/tests" "$DST/"
find "$DST" -name __pycache__ -type d -prune -exec rm -rf {} +
```

Windows (PowerShell):

```powershell
$src = "C:\path\to\rtl-netlist-analyzer"
$dst = "$env:USERPROFILE\.claude\skills\rtl-netlist-analyzer"
New-Item -ItemType Directory -Force $dst | Out-Null
foreach ($p in "SKILL.md","INSTALL.md","references","scripts","examples","tests") { Copy-Item -Recurse "$src\$p" $dst }
```
(on Windows use `python` instead of `python3` if that is how Python is installed)

## Option B - project install (team)

```bash
SRC=/path/to/rtl-netlist-analyzer
mkdir -p .claude/skills/rtl-netlist-analyzer
cp -R "$SRC/SKILL.md" "$SRC/INSTALL.md" "$SRC/references" "$SRC/scripts" "$SRC/examples" "$SRC/tests" \
      .claude/skills/rtl-netlist-analyzer/
git add .claude/skills/rtl-netlist-analyzer && git commit -m "Add rtl-netlist-analyzer skill"
```

## Option C - ask Claude Code to install it

Paste into Claude Code:

> Install the skill described in `/path/to/rtl-netlist-analyzer/INSTALL.md` as a personal skill,
> then run its verification step.

## Verify

```bash
D=~/.claude/skills/rtl-netlist-analyzer
python3 $D/scripts/rtlna.py --version
python3 $D/scripts/rtlna.py check  $D/examples/gate_demo.v --lib $D/examples/demo.lib --sdc $D/examples/gate_demo.sdc
python3 $D/scripts/rtlna.py skew   $D/examples/gate_demo.v --lib $D/examples/demo.lib -n 5
python3 $D/scripts/rtlna.py report $D/examples/rtl_demo.sv --sdc $D/examples/rtl_demo.sdc -n 10
python3 $D/scripts/rtlna.py clocks $D/examples/vhdl_demo.vhd --sinks
python3 $D/scripts/rtlna.py export $D/examples/vhdl_demo.vhd --format schematic -o /tmp/vhdl_demo.sch.json --force
python3 $D/scripts/rtlna.py resets $D/examples/vhdl_demo.vhd
```

Expected: `check` reports two stale multicycle paths (SDC lines 9-10) and three outputs without
`set_output_delay`; `skew` shows launch/capture pairs with skew 3-4 and `HOLD-RISK` / `HALF-CYCLE`
flags; the VHDL example gives 16 sinks on `clk_a` and 2 on `clk_b` (compare with
`examples/vhdl_demo.expected.txt`) and a schematic with 3 views / 12 cells; `resets` lists `rst_n`
(async, active low).

Regression tests with hand-checked numbers (case analysis through RTL muxes, packed/typedef widths,
generated-clock CPPR, SystemVerilog interfaces/types, VHDL features, a VHDL/Verilog equivalent pair,
mixed-language designs, SDC on VHDL, schematic export, reset forms and the `resets` report, loop
unrolling, sign extension, SDC `expr`, CLI errors, input budgets, black boxes, `$unit` parameters,
`-G` type checks, export self-check, hostile SDC): `python3 $D/tests/run_tests.py` ->
`205 checks, 0 failed`. `python3 $D/tests/schematic_check.py FILE.json` checks any schematic export.

Then start a new Claude Code session (skills are discovered at start-up) and ask e.g.
*"Analyze clock skew of netlist top.v with lib x.lib and sdc top.sdc"* - or type
`/rtl-netlist-analyzer`.

## Update / uninstall

- update: replace the folder (or `git pull` if you symlinked a repo)
- uninstall: `rm -rf ~/.claude/skills/rtl-netlist-analyzer`
- clear the Liberty parse cache: `rm -rf ~/.cache/rtlna`

## Contents

```
rtl-netlist-analyzer/
  SKILL.md                    skill entry point (what Claude reads)
  INSTALL.md                  this file
  references/REFERENCE.md     modelling details, field/finding catalogue, cellmap format
  references/SCHEMATIC.md     schematic JSON schema (export --format schematic)
  scripts/rtlna.py            CLI entry point
  scripts/rtlna/              vparse (Verilog), vhdl (VHDL front end), frontend (language dispatch),
                              liberty, cells, design (elaboration/graph), schematic,
                              sdc (Tcl-lite + object queries), analysis, cli
  examples/                   rtl_demo.sv/.sdc, gate_demo.v/.sdc, demo.lib, cellmap.example.json,
                              vhdl_demo.vhd (+ .expected.txt, .schematic.json)
  tests/run_tests.py          regression checks on tests/cases/ (expected values in the script)
  tests/schematic_check.py    structural checker for schematic JSON
```
