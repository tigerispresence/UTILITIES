"""Language front-end dispatch: Verilog/SystemVerilog and VHDL files -> one module dictionary."""
import os

from . import vparse
from .vparse import Parser, Preprocessor, read_text

VHDL_EXT = ('.vhd', '.vhdl', '.vho', '.vhd.gz', '.vhdl.gz')
VERILOG_EXT = ('.v', '.sv', '.svh', '.vh', '.vg', '.vlg', '.verilog', '.v.gz', '.sv.gz', '.vg.gz', '.gz')
MAX_SOURCE_BYTES = 128 * 1024 * 1024        # total source text per run (Verilog preprocessed + VHDL)


def language_of(path, forced=None):
    """'vhdl' | 'verilog'.  `vhdl:path` / `verilog:path` prefixes and --lang override the extension."""
    if forced in ('vhdl', 'verilog'):
        return forced
    low = path.lower()
    if low.endswith(VHDL_EXT):
        return 'vhdl'
    return 'verilog'


def split_prefix(path):
    for lang in ('vhdl', 'verilog', 'sv'):
        if path.startswith(lang + ':') and not os.path.exists(path):
            return path[len(lang) + 1:], ('verilog' if lang == 'sv' else lang)
    return path, None


def parse_design(files, defines=None, incdirs=None, warn=None, lang=None, arch=None):
    """Parse every file (Verilog preprocessed, VHDL as is) -> {module name: Module}."""
    warn = warn or (lambda m: None)
    vparse.PACKAGES.clear()
    vparse.TYPEDEFS.clear()
    vparse.FUNCDEFS.clear()
    pp = Preprocessor(defines, incdirs, warn)
    modules = {}
    vfiles = []
    total = 0
    for f in files:
        path, forced = split_prefix(f)
        if language_of(path, forced or lang) == 'vhdl':
            vfiles.append(path)
            continue
        vparse.check_deadline('parsing %s' % os.path.basename(path))
        text = pp.process_file(path)
        total += len(text)
        if total > MAX_SOURCE_BYTES:
            raise SystemExit('input too large: more than %d MB of preprocessed source' % (MAX_SOURCE_BYTES >> 20))
        for m in Parser(text, path, warn).parse():
            if m.name in modules:
                warn('module %s redefined in %s (previous %s)' % (m.name, path, modules[m.name].file))
            modules[m.name] = m
    if vfiles:
        from .vhdl import parse_vhdl_files
        budget = [total]

        def read_vhdl(p):
            vparse.check_deadline('parsing %s' % os.path.basename(p))
            t = read_text(p)
            budget[0] += len(t)
            if budget[0] > MAX_SOURCE_BYTES:
                raise SystemExit('input too large: more than %d MB of source text' % (MAX_SOURCE_BYTES >> 20))
            return t

        vm = parse_vhdl_files(vfiles, warn, arch, read=read_vhdl)
        for name, m in vm.items():
            if name in modules:
                warn('module %s redefined in %s (previous %s)' % (name, m.file, modules[name].file))
            modules[name] = m
    return modules
