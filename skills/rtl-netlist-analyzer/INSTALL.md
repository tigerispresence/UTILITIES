# Installing the `rtl-netlist-analyzer` skill

A Claude Code skill is a folder containing `SKILL.md`. Claude Code loads skills from:

- **personal** (all projects): `~/.claude/skills/<skill-name>/`
- **project** (shared through git): `<repo>/.claude/skills/<skill-name>/`

Requirements: Python 3.8 or newer (`python3 --version`). No pip packages, no EDA tools.

## Option A - personal install (recommended)

macOS / Linux:

```bash
SRC=/path/to/rtl-netlist-analyzer          # this folder
mkdir -p ~/.claude/skills
cp -R "$SRC" ~/.claude/skills/rtl-netlist-analyzer
# or, to keep editing in place:  ln -s "$SRC" ~/.claude/skills/rtl-netlist-analyzer
```

Windows (PowerShell):

```powershell
$src = "C:\path\to\rtl-netlist-analyzer"
New-Item -ItemType Directory -Force "$env:USERPROFILE\.claude\skills" | Out-Null
Copy-Item -Recurse $src "$env:USERPROFILE\.claude\skills\rtl-netlist-analyzer"
```
(on Windows use `python` instead of `python3` if that is how Python is installed)

## Option B - project install (team)

```bash
mkdir -p .claude/skills
cp -R /path/to/rtl-netlist-analyzer .claude/skills/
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
```

Expected: `check` reports two stale multicycle paths (SDC lines 9-10) and three outputs without
`set_output_delay`; `skew` shows launch/capture pairs with skew 3-4 and `HOLD-RISK` / `HALF-CYCLE`
flags.

Regression tests with hand-checked numbers (case analysis through RTL muxes, packed/typedef widths,
generated-clock CPPR): `python3 $D/tests/run_tests.py` -> `25 checks, 0 failed`.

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
  scripts/rtlna.py            CLI entry point
  scripts/rtlna/              vparse (Verilog), liberty, cells, design (elaboration/graph),
                              sdc (Tcl-lite + object queries), analysis, cli
  examples/                   rtl_demo.sv/.sdc, gate_demo.v/.sdc, demo.lib, cellmap.example.json
  tests/run_tests.py          regression checks on tests/cases/ (expected values in the script)
```
