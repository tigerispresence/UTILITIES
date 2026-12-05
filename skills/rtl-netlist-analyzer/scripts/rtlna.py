#!/usr/bin/env python3
"""rtlna - RTL / gate-level netlist structural timing analyzer (entry point).

Usage: python3 rtlna.py <command> [options] <verilog files...>
Run with -h for help.  Pure Python 3.8+, no dependencies.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rtlna.cli import main  # noqa: E402

if __name__ == '__main__':
    main()
