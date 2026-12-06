"""create_visio_schematic 의 본체: 입력 종류 판단 → (rtlna 실행) → 버스 모델 → 페이지 나누기 → 그리기."""

from __future__ import annotations

import json
import re
from collections import deque
import tempfile
from pathlib import Path
from typing import Callable

import drawing
import rtl_input
import rtlview
import schematic as sch
from layout import Budget, LayoutTimeout
from schematic import Netlist

ENGINES = ("auto", "netlist", "rtl")
TEXT_EXTS = (".v", ".vg", ".sv", ".svh", ".vh", ".vhd", ".vhdl", ".f", ".json", ".txt")
MAX_TEXT_BYTES = 32 * 1024 * 1024
BEHAVIOR = re.compile(r"\b(always|always_ff|always_comb|always_latch|initial|function|task|generate|case|if|"
                      r"logic|package|import|interface|typedef|entity|architecture)\b")
SIMPLE_ASSIGN = re.compile(r"^\s*assign\s+[\w\\\[\]\.:']+\s*=\s*[\w\\\[\]\.']+\s*$")


def is_structural(text: str) -> bool:
    """게이트(구조적) 넷리스트로 보이면 True: 모듈 하나, always·식 assign 등이 없음."""
    s = sch.strip_comments(text)
    if len(re.findall(r"\bmodule\s+\w+", s)) != 1:
        return False
    if BEHAVIOR.search(s):
        return False
    for stmt in s.split(";"):
        st = stmt.strip()
        if st.startswith("assign") and not SIMPLE_ASSIGN.match(st):
            return False
    return True


def _read(p: Path) -> str:
    if p.stat().st_size == 0:
        raise ValueError(f"빈 파일입니다: {p.name}")
    if p.stat().st_size > MAX_TEXT_BYTES:
        raise ValueError(f"파일이 너무 큽니다 ({p.stat().st_size // (1024 * 1024)} MB): {p.name}")
    return p.read_text(encoding="utf-8", errors="replace")


def _as_int(v, name: str) -> int:
    if isinstance(v, bool):
        raise ValueError(f"{name}은(는) 정수여야 합니다 (받은 값: {v}).")
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name}은(는) 정수여야 합니다 (받은 값: {sch.short(str(v), 30)}).") from None


class Options:
    def __init__(self, **kw):
        self.title = kw.get("title", "")
        self.label_nets = bool(kw.get("label_nets", False))
        self.engine = (kw.get("engine") or "auto").strip().lower()
        self.top = (kw.get("top") or "").strip()
        self.instance = (kw.get("instance") or "").strip().strip("/")
        self.cone = (kw.get("cone") or "").strip()
        for nm in ("top", "instance", "cone"):
            v = getattr(self, nm)
            if not isinstance(v, str):
                raise ValueError(f"{nm}은(는) 문자열이어야 합니다.")
            if v.startswith("-"):
                raise ValueError(f"{nm} 값은 '-'로 시작할 수 없습니다: {sch.short(v, 40)} — 모듈·인스턴스 경로나 넷 이름을 주세요.")
        self.depth = _as_int(kw.get("depth", -1), "depth")
        self.flatten = bool(kw.get("flatten", False))
        self.max_cells = max(5, min(_as_int(kw.get("max_cells", 40), "max_cells"), 200))
        self.bit_level = bool(kw.get("bit_level", False))
        self.route_clocks = bool(kw.get("route_clocks", False))
        self.liberty = [x.strip() for x in (kw.get("liberty") or "").split(",") if x.strip()]
        self.skew = (kw.get("skew") or "").strip()
        self.skew_pairs = kw.get("skew_pairs", "3")
        self.timeout = float(kw.get("timeout", 8))
        if self.engine not in ENGINES:
            raise ValueError(f"engine은 {', '.join(ENGINES)} 중 하나입니다 (받은 값: {self.engine}).")


def make(netlist: str, opts: Options, resolve: Callable[[str], Path], allow_roots: list[Path] = ()) -> dict:
    """그릴 단위들(drawing.Unit)과 부가 정보를 만든다."""
    notes: list[str] = []
    src = netlist.strip()
    if not src:
        raise ValueError("넷리스트가 비어 있습니다. 넷리스트 텍스트나 .v/.sv/.vhd/.f/.json 파일 경로를 주세요.")
    path: Path | None = None
    if "\n" not in src and src.lower().endswith(TEXT_EXTS):
        path = resolve(src)
        if not path.is_file():
            raise ValueError(f"파일이 없습니다: {path.name}")
    elif "\n" not in src and re.search(r"\.\w{1,5}$", src) and not src.startswith(("{", "module")) and \
            ("/" in src or "\\" in src):
        ext = src.rsplit(".", 1)[-1]
        raise ValueError(f"지원하지 않는 파일 형식입니다: .{ext} (지원: {', '.join(TEXT_EXTS)})")
    elif "\n" not in src and re.fullmatch(r"(~|\.{0,2}[/\\]|[A-Za-z]:[/\\])[^\s;(){}]*", src):
        # 확장자 없는 경로처럼 보이는 한 줄 (예: /etc/hosts): 허용 폴더부터 확인하고, 안이면 형식을 알려 준다
        p = resolve(src)
        raise ValueError(f"파일 경로로 보이지만 형식을 알 수 없습니다: {p.name} (지원: {', '.join(TEXT_EXTS)})")
    libs = [resolve(x) for x in opts.liberty]
    for lp in libs:
        if not lp.is_file():
            raise ValueError(f"Liberty 파일이 없습니다: {lp.name}")
    ext = path.suffix.lower() if path else ""
    sources = [path.name] if path else ["(텍스트)"]
    kind = None
    text = ""
    if ext == ".f":
        kind = "rtl-f"
    elif ext in (".sv", ".svh", ".vh", ".vhd", ".vhdl"):
        kind = "rtl"
    else:
        text = _read(path) if path else src
        t = text.lstrip()
        if t.startswith("{"):
            try:
                doc = json.loads(t)
            except json.JSONDecodeError as exc:
                raise ValueError(f"JSON을 읽지 못했습니다: {exc}")
            kind = "rtljson" if isinstance(doc, dict) and str(doc.get("schema", "")).startswith(rtlview.SCHEMA_PREFIX) else "gate"
            if isinstance(doc, dict) and "schema" in doc and kind == "gate":
                rtlview.validate(doc)       # schema 키가 있는데 모르는 이름 → 분명한 오류
        elif opts.engine == "rtl":
            kind = "rtl" if path else "rtl-text"
        elif opts.engine == "netlist":
            kind = "gate"
        else:
            kind = "gate" if is_structural(text) else ("rtl" if path else "rtl-text")
            if kind != "gate":
                notes.append("동작 기술(always·식 assign 등)이나 여러 모듈이 있어 rtl-netlist-analyzer로 읽었습니다 "
                             "(게이트 넷리스트로 그리려면 engine=\"netlist\").")
    if opts.engine == "netlist" and kind in ("rtl", "rtl-f"):
        raise ValueError(f"engine=\"netlist\"는 구조적 Verilog·JSON만 읽습니다 ({ext} 파일은 engine=\"auto\" 또는 \"rtl\").")
    skew_on = bool(opts.skew)
    units: list[drawing.Unit] = []
    design = ""
    rtl_warns: list[str] = []
    if kind == "gate":
        nl = sch.parse(text, opts.top)
        rtlview.check_limits([nl])          # 게이트 넷리스트도 RTL과 같은 포트·핀·셀 예산 (그리기 전에)
        if opts.liberty:
            n_lib = sum(sch.apply_liberty(nl, _read(lp)) for lp in libs)
            notes.append(f"Liberty로 정한 셀 {n_lib}개")
        if not nl.cells:
            why = "\n".join(f"- {w}" for w in nl.warnings[:10])
            raise ValueError("넷리스트에서 셀(게이트)을 찾지 못했습니다. 형식 예시는 도구 설명을 보세요." + (f"\n{why}" if why else ""))
        guessed = sorted({c.label for c in nl.cells if c.func_src == "guess"})
        if guessed:
            notes.append("이름으로 미루어 그린 셀 (라이브러리마다 다를 수 있어 liberty로 확인 권장): " + ", ".join(guessed))
        for o in ("instance", "flatten"):
            if getattr(opts, o):
                notes.append(f"{o}는 RTL 입력(rtl-netlist-analyzer)에서만 씁니다 — 게이트 넷리스트에서는 무시했습니다.")
        draw = _bus(nl, opts, notes)
        if opts.cone:
            draw, nseed = rtlview.cone(draw, opts.cone, opts.depth if opts.depth >= 0 else 4)
            if not nseed:
                raise ValueError(f"cone '{opts.cone}'에 맞는 넷이 없습니다.")
            notes.append(f"cone '{opts.cone}': 시드 넷 {nseed}개, 셀 {len(draw.cells)}개")
        design = nl.name
        units.append(drawing.Unit(draw, "", nl.name))
    else:
        if kind == "rtljson":
            rtlview.validate(doc)
            if opts.flatten and not doc.get("flatten"):
                raise ValueError("이 JSON은 계층별로 내보낸 것이라 flatten을 할 수 없습니다. RTL 파일을 주거나 "
                                 "rtlna export --format schematic --flatten 으로 다시 내보내 주세요.")
            if opts.top and opts.top != doc.get("top"):
                notes.append(f"top은 RTL 입력에서만 바꿀 수 있습니다 (이 JSON의 top: {doc.get('top')}).")
        else:
            files: list[Path] = []
            incdirs: list[Path] = []
            defines: list[str] = []
            tmpdir = None
            if kind == "rtl-f":
                fl = rtl_input.read_filelist(path, resolve)
                files, incdirs, defines = fl["files"], fl["incdirs"], fl["defines"]
                rtl_warns += fl["warnings"]
                sources = [f.name for f in files]
                if not files:
                    raise ValueError(f".f 파일에 소스가 없습니다: {path.name}")
            elif kind == "rtl":
                if path.stat().st_size == 0:
                    raise ValueError(f"빈 파일입니다: {path.name}")
                if ext == ".gz":
                    raise ValueError("압축(.gz) 입력은 받지 않습니다.")
                files = [path]
            else:   # rtl-text: 임시 파일에 써서 넘긴다
                tmpdir = tempfile.TemporaryDirectory(prefix="visio-rtl-")
                lang = ".vhd" if re.search(r"\bentity\b", text, re.I) and "endmodule" not in text else ".sv"
                tp = Path(tmpdir.name) / f"input{lang}"
                tp.write_text(text, encoding="utf-8")
                files = [tp.resolve()]
            try:
                rtl_input.check_includes(files, incdirs, resolve)
                ropts = dict(top=opts.top, instance=opts.instance, flatten=opts.flatten or skew_on,
                             cone=opts.cone, depth=opts.depth)
                roots = list(allow_roots) + ([Path(tmpdir.name).resolve()] if tmpdir is not None else [])
                doc, w = rtl_input.run(files, incdirs=incdirs, defines=defines, libs=libs, timeout=opts.timeout,
                                       allow_roots=roots, **ropts)
                rtl_warns += w
            finally:
                if tmpdir is not None:
                    tmpdir.cleanup()
            rtlview.validate(doc)
        views = doc["views"]
        if kind == "rtljson":
            if opts.instance:
                views = [v for v in views if v.get("path") == opts.instance or str(v.get("path", "")).startswith(opts.instance + "/")]
                if not views:
                    raise ValueError(f"instance '{opts.instance}'에 해당하는 view가 JSON에 없습니다.")
            if opts.depth >= 0 and not opts.cone:
                root = opts.instance or doc.get("root", "")
                rd = root.count("/") + 1 if root else 0
                views = [v for v in views if (v.get("path", "").count("/") + 1 if v.get("path") else 0) - rd <= opts.depth]
        if doc.get("truncated"):
            notes.append("rtl-netlist-analyzer 출력이 셀 상한에서 잘렸습니다 (truncated) — 범위를 좁혀 주세요.")
        if not views:
            raise ValueError("그릴 view가 없습니다.")
        design = str(doc.get("top") or views[0].get("module") or "design")
        paths = {v.get("path", "") for v in views}
        vsrc = []
        for v in views:
            iv = rtlview.view_from_rtlna(v)
            if iv.src and iv.src.split(":")[0] not in vsrc:
                vsrc.append(iv.src.split(":")[0])
            if not opts.bit_level:
                m = rtlview.merge_slices(iv)
                if m:
                    notes.append(f"{iv.module}: 비트별 셀 {m}묶음을 버스 기호로 합쳤습니다")
                b = rtlview.merge_bitmaps(iv)
                if b:
                    notes.append(f"{iv.module}: 비트를 하나씩 옮기는 버퍼 {b}묶음을 버스 기호(⇄) 하나씩으로 합쳤습니다")
                rtlview.fold_buffers(iv)
            draw = rtlview.resolve(iv, iv.module)
            if not opts.bit_level and not skew_on:
                d = rtlview.merge_duplicates(draw)
                if d:
                    notes.append(f"{iv.module}: 입력과 연산이 똑같은 조합 셀 {d}개는 하나로 그렸습니다 (같은 식을 여러 번 "
                                 "elaboration한 것)")
            if kind == "rtljson" and opts.cone:
                draw, nseed = rtlview.cone(draw, opts.cone, opts.depth if opts.depth >= 0 else 4)
                if not nseed:
                    continue
            if libs and not opts.bit_level:
                pass   # rtlna가 --lib로 셀 종류를 이미 정했다
            parent = None
            if iv.path:
                cand = iv.path.rsplit("/", 1)[0] if "/" in iv.path else ""
                parent = cand if cand in paths else None
            units.append(drawing.Unit(draw, iv.path, iv.module, parent))
        if vsrc and kind != "rtl-text":
            sources = vsrc
        if not units:
            raise ValueError(f"cone '{opts.cone}'에 맞는 넷이 없습니다.")
    rtlview.check_limits([u.nl for u in units])     # 문서 전체 예산 (view 여러 개의 합)
    if not any(u.nl.cells or u.nl.inputs or u.nl.outputs for u in units):
        why = "\n".join(f"- {w}" for w in rtl_warns[:8])
        raise ValueError("입력에서 그릴 것(셀·포트)을 찾지 못했습니다. 모듈 선언과 본문을 확인해 주세요." + (f"\n{why}" if why else ""))
    return {"units": units, "design": opts.title or design, "sources": sources, "notes": notes,
            "rtl_warnings": rtl_warns, "kind": kind}


def _bus(nl: Netlist, opts: Options, notes: list[str]) -> Netlist:
    """게이트 넷리스트 → 그릴 넷리스트. bit_level이면 예전처럼 비트마다, 아니면 버스로 묶는다."""
    if opts.bit_level:
        return nl
    iv = rtlview.view_from_netlist(nl)
    m = rtlview.merge_slices(iv)
    if not m:       # 묶을 비트별 셀이 없으면 리퍼만 늘어난다 → 게이트 넷리스트 그대로 (비트마다)
        return nl
    notes.append(f"비트별 셀 {m}묶음을 버스 기호로 합쳤습니다 (예전처럼 비트마다 그리려면 bit_level=true)")
    rtlview.fold_buffers(iv)
    out = rtlview.resolve(iv, nl.name)
    out.warnings = list(nl.warnings) + [w for w in out.warnings if w not in nl.warnings]
    return out


def draw_document(job: dict, opts: Options, budget: Budget):
    return drawing.build_document(job["units"], design=job["design"], sources=job["sources"],
                                  max_cells=opts.max_cells, label_nets=opts.label_nets,
                                  route_clocks=opts.route_clocks, budget=budget, cut=bool(opts.cone))


# ---------------------------------------------------------------- 스큐 강조

def _lookup(nl: Netlist) -> dict[str, str]:
    """스큐 결과의 셀 이름(비트 이름 포함) → 그림의 셀 이름."""
    m: dict[str, str] = {}
    for c in nl.cells:
        m[c.name] = c.name
        for x in str(c.params.get("merged", "")).split(","):
            if x.strip():
                m[x.strip()] = c.name
    return m


def map_highlight(hl: dict, nl: Netlist) -> dict:
    lk = _lookup(nl)
    names = {c.name for c in nl.cells}

    def one(n: str) -> str:
        if n in lk:
            return lk[n]
        b = re.sub(r"\[\d+\]$", "", n)          # RTL: cnt_reg[3] → cnt_reg
        if b in names:
            return b
        return n
    out = dict(hl)
    for k in ("trunk", "launch", "capture"):
        out[k] = [one(x) for x in hl.get(k, [])]
    for k in ("launch_reg", "capture_reg"):
        out[k] = one(hl.get(k, ""))
    return out


def skew_subset(nl: Netlist, hl: dict, max_cells: int) -> Netlist:
    """셀이 max_cells보다 많으면 강조할 경로(클록 가지·두 레지스터·데이터 경로)의 셀만 남긴다."""
    if len(nl.cells) <= max_cells:
        return nl
    idx = {c.name: i for i, c in enumerate(nl.cells)}
    keep = {idx[n] for k in ("trunk", "launch", "capture") for n in hl.get(k, []) if n in idx}
    for k in ("launch_reg", "capture_reg"):
        if hl.get(k) in idx:
            keep.add(idx[hl[k]])
    drv, lds = rtlview._graph(nl)
    lr, cr = hl.get("launch_reg"), hl.get("capture_reg")
    if lr in idx and cr in idx:
        prev = {idx[lr]: None}
        q = deque([idx[lr]])
        while q:
            i = q.popleft()
            if i == idx[cr]:
                break
            c = nl.cells[i]
            if i != idx[lr] and c.kind in ("dff", "latch", "reg", "rlatch"):
                continue
            for o in c.outs:
                for j in lds.get(c.pins.get(o, ""), []):
                    if j not in prev:
                        prev[j] = i
                        q.append(j)
        j = idx[cr] if idx[cr] in prev else None
        while j is not None:
            keep.add(j)
            j = prev[j]
    sub = rtlview.subnetlist(nl, keep, None, nl.name)
    rtlview.merge_offpage_bits(sub)
    return sub


SKEW_MAX_PAGES = 30     # 스큐 강조 페이지 상한 (쌍 하나 = 페이지 하나)


def draw_skew(job: dict, opts: Options, recs: list[dict], budget: Budget):
    """스큐 쌍마다 한 페이지 (클록 경로를 색칠하므로 클록 선은 깃발이 아니라 이어서 그린다)."""
    if len(job["units"]) != 1:
        raise ValueError("skew 강조는 평평한(flatten) 회로 하나에서만 그립니다. RTL이면 flatten=true로, "
                         "JSON이면 rtlna export --format schematic --flatten 결과를 주세요.")
    nl = job["units"][0].nl
    pages, report = [], {"pages": [], "warnings": [], "expected": {}, "cells": len(nl.cells), "kinds": {},
                         "undriven": [], "undriven_out": [], "bbox": [], "cdc": 0, "cdc_nets": [], "domains": [],
                         "oversize": [], "splits": 0, "boundary": 0, "multi_drv": []}
    used: set[str] = set()
    seen: set[tuple] = set()
    uniq = []
    for rec in recs:                      # 같은 launch→capture 쌍은 한 번만
        key = (str(rec.get("launch")), str(rec.get("capture")))
        if key not in seen:
            seen.add(key)
            uniq.append(rec)
    if len(uniq) < len(recs):
        report["warnings"].append(f"같은 launch→capture 쌍 {len(recs) - len(uniq)}개는 한 번만 그렸습니다")
    if len(uniq) > SKEW_MAX_PAGES:
        report["warnings"].append(f"스큐 쌍 {len(uniq)}개 중 앞의 {SKEW_MAX_PAGES}개만 그렸습니다 (skew_pairs로 고르세요)")
        uniq = uniq[:SKEW_MAX_PAGES]
    if len(uniq) > drawing.MAX_PAGES:
        raise ValueError(f"페이지가 {drawing.MAX_PAGES}장을 넘습니다.")
    recs = uniq
    n = len(recs)
    for k, rec in enumerate(recs, 1):
        budget.check()
        hl = map_highlight(sch.skew_highlight(rec), nl)
        sub = skew_subset(nl, hl, opts.max_cells)
        sub.name = job["design"]
        name = drawing._uniq(f"skew {k}: {rec.get('launch')} → {rec.get('capture')}", used)
        page, info = sch.build_page(sub, name, opts.label_nets, hl, True, budget, {"cut": sub is not nl})
        if (page.width > drawing.PAGE_MAX[0] or page.height > drawing.PAGE_MAX[1]) and sub is nl:
            # 페이지가 크면 강조 경로(클록 가지·두 레지스터·데이터 경로)의 셀만 남겨 다시 그린다
            sub2 = skew_subset(nl, hl, 0)
            if sub2.cells and len(sub2.cells) < len(nl.cells):
                sub2.name = job["design"]
                sub = sub2
                page, info = sch.build_page(sub, name, opts.label_nets, hl, True, budget, {"cut": True})
                report["splits"] += 1
        report["boundary"] += len(info.get("boundary", []))
        report["multi_drv"] += [f"{name}: {x}" for x in info.get("multi_drv", [])]
        drawing.add_frame(page, info, sub, job["design"], job["units"][0].module, "", job["sources"], k, n, None, None)
        pages.append(page)
        report["expected"][name] = info["expected"]
        report["warnings"] += [w for w in info["warnings"] if w not in report["warnings"]]
        report["cells"] = len(nl.cells)          # 설계의 셀 수 (페이지마다 다시 그린 기호 수가 아니라)
        report["undriven"] += [f"{name}: {x}" for x in info.get("undriven_nets", [])]
        report["undriven_out"] += [f"{name}: {x}" for x in info.get("undriven_out", [])]
        report["bbox"] += [b for b in info.get("bbox", []) if b not in report["bbox"]]
        over = page.width > drawing.PAGE_MAX[0] or page.height > drawing.PAGE_MAX[1]
        if over:
            report["oversize"].append(name)
        report["pages"].append({"name": name, "no": k, "cells": info["cells"], "module": job["units"][0].module,
                                "path": "", "size": (page.width, page.height), "wires": info["wires"], "flags": 0,
                                "offpage": info["offpage"], "feedback": info["feedback"], "about": "스큐 경로",
                                "oversize": over})
    # 강조 페이지는 경로 셀만 그릴 수 있다 → 입력 전체에서 구동 없는 넷도 센다 (그림 밖이라도 '모두 일치'라고 하지 않게)
    drawn = {x.split(": ", 1)[-1] for x in report["undriven"] + report["undriven_out"]}
    for nn in rtlview.undriven_nets(nl):
        if nn not in drawn:
            (report["undriven_out"] if nn in nl.outputs else report["undriven"]).append(f"(그리지 않은 부분): {nn}")
    for c in nl.cells:
        report["kinds"][c.label.upper()] = report["kinds"].get(c.label.upper(), 0) + 1
    report["page_names"] = [p.name for p in pages]
    return pages, report


__all__ = ["Options", "make", "draw_document", "draw_skew", "is_structural", "LayoutTimeout"]
