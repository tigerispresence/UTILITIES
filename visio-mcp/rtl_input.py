"""RTL 입력 (.v/.sv/.vhd/.vhdl, .f 파일 목록) → rtl-netlist-analyzer `export --format schematic` 실행.

안전 규칙
- 모든 입력 파일·.f 안의 파일·중첩 -f·+incdir+·`include 대상은 실제 경로(realpath)로 풀어 허용 폴더
  (VISIO_ALLOWED_DIRS) 안인지 이 쪽에서 먼저 확인한다. .f는 직접 읽어서 파일을 하나씩 넘긴다 (rtlna에 -f를 넘기지 않음).
- .f 안의 환경 변수($VAR)는 풀지 않고 거부한다. .gz 입력은 받지 않는다.
- rtlna는 `python3 -I`(이 서버의 파이썬), 목록 인자(셸 없음), 시간 제한, 최소 환경 변수, --no-cache로 실행한다.
  사용자 경로는 모두 절대 경로이고 `--` 뒤에 둔다 (옵션으로 읽히지 않게). 출력(-o)은 이 쪽이 만든 임시 파일.
- rtlna 1.2.0+의 --allow-root(허용 폴더마다 + 출력 임시 폴더)로 rtlna 자신도 읽기·쓰기를 묶는다. --expand-env는 주지 않는다.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

RTL_EXTS = (".v", ".sv", ".svh", ".vh", ".vhd", ".vhdl", ".vg")
VHDL_EXTS = (".vhd", ".vhdl")
MAX_FILELIST_DEPTH = 8
MAX_FILES = 2000
MAX_SRC_BYTES = 64 * 1024 * 1024        # 넘겨줄 소스 전체 크기 상한
MAX_JSON_BYTES = 200 * 1024 * 1024
DEFAULT_TIMEOUT = 8.0     # rtlna 자식 상한 (초). 호출 하나 전체 예산 안에서 더 줄인다
INCLUDE_RX = re.compile(r'`include\s*["<]([^">\n]+)[">]')     # rtlna와 같은 꼴 (`include"x" 도)
CHILD_MEM_BYTES = 500 * 1024 * 1024     # rtlna 프로세스 그룹(자식 + 손자) 상주 메모리 합 상한 — 감시가 넘으면 그룹째 끝낸다
CHILD_VM_BYTES = 1024 * 1024 * 1024     # 지원하는 OS의 RLIMIT_AS/RLIMIT_DATA (가상 메모리라 상주 상한보다 넉넉히)
GUARD = Path(__file__).resolve().with_name("rtlna_guard.py")   # 부모(서버)가 죽으면 rtlna 그룹을 끝내는 감시
_LIVE: set[int] = set()                   # 실행 중인 rtlna 프로세스 그룹 (서버가 끝날 때 함께 끝낸다)


def _safe(tok: str, n: int = 80) -> str:
    """오류 메시지에 넣을 토큰: 출력 가능한 글자만, 길이 제한 (바이너리 .f 내용을 그대로 내보내지 않는다)."""
    t = "".join(ch if ch.isprintable() else "?" for ch in str(tok))
    return t if len(t) <= n else t[:n] + "…"


def _kill_all() -> None:
    for pg in list(_LIVE):
        try:
            os.killpg(pg, signal.SIGKILL)
        except (OSError, AttributeError):
            pass
        _LIVE.discard(pg)


atexit.register(_kill_all)


def _install_signal_handlers() -> None:
    """SIGTERM·SIGHUP으로 서버가 끝나도 rtlna 자식이 남지 않게 한다 (기존 처리기는 이어서 부른다)."""
    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)):
        if sig is None:
            continue
        try:
            prev = signal.getsignal(sig)

            def handler(signum, frame, _prev=prev):
                _kill_all()
                if callable(_prev):
                    _prev(signum, frame)
                else:
                    raise SystemExit(128 + signum)
            signal.signal(sig, handler)
        except (ValueError, OSError):   # 주 스레드가 아니면 등록할 수 없다
            pass


def _limit_child() -> None:   # pragma: no cover - 자식 프로세스 안에서 실행
    """rtlna 자식: 메모리 상한 (지원하는 OS에서만)."""
    import resource
    for name in ("RLIMIT_AS", "RLIMIT_DATA"):
        lim = getattr(resource, name, None)
        if lim is None:
            continue
        try:
            soft, hard = resource.getrlimit(lim)
            cap = CHILD_VM_BYTES if hard == resource.RLIM_INFINITY else min(CHILD_VM_BYTES, hard)
            resource.setrlimit(lim, (cap, hard))
        except (ValueError, OSError):
            pass


class RtlError(ValueError):
    pass


def rtlna_dir() -> Path:
    raw = os.environ.get("RTLNA_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".claude" / "skills" / "rtl-netlist-analyzer"


def rtlna_script() -> Path:
    d = rtlna_dir()
    for cand in (d / "scripts" / "rtlna.py", d / "rtlna.py"):
        if cand.is_file():
            return cand.resolve()
    raise RtlError(f"rtl-netlist-analyzer를 찾지 못했습니다: {d}\n"
                   "RTL(.v/.sv/.vhd/.f)을 그리려면 이 스킬이 필요합니다. 설치하거나 환경 변수 RTLNA_DIR에 "
                   "스킬 폴더(scripts/rtlna.py가 있는 곳)를 지정해 주세요. 게이트 넷리스트는 engine=\"netlist\"로 그릴 수 있습니다.")


def _check_src(p: Path) -> None:
    if p.suffix.lower() == ".gz":
        raise RtlError(f"압축(.gz) 입력은 받지 않습니다 (크기를 미리 알 수 없음): {p.name} — 풀어서 주세요.")
    if not p.is_file():
        raise RtlError(f"파일이 없습니다: {p.name}")


def read_filelist(path: Path, resolve: Callable[[str], Path], depth: int = 0, seen: set | None = None,
                  acc: dict | None = None) -> dict:
    """시뮬레이터 형식 .f를 직접 읽는다. 항목마다 resolve(허용 폴더 확인)를 거친다.
    돌려줌: {"files": [...], "incdirs": [...], "defines": [...], "warnings": [...]}"""
    acc = acc if acc is not None else {"files": [], "incdirs": [], "defines": [], "warnings": []}
    seen = seen if seen is not None else set()
    if depth > MAX_FILELIST_DEPTH:
        raise RtlError(f".f 중첩이 너무 깊습니다 ({MAX_FILELIST_DEPTH}단계 초과): {path.name}")
    key = str(path)
    if key in seen:
        return acc
    seen.add(key)
    if path.stat().st_size > 4 * 1024 * 1024:
        raise RtlError(f".f 파일이 너무 큽니다: {path.name}")
    raw = path.read_bytes()
    if b"\x00" in raw[:65536]:
        raise RtlError(f".f 파일이 텍스트가 아닙니다 (바이너리): {_safe(path.name)}")
    text = raw.decode("utf-8", errors="replace")
    from schematic import strip_comments
    text = strip_comments(text)
    toks = text.split()
    base = path.parent

    memo = acc.setdefault("_rel", {})

    def rel(t: str) -> Path:
        k = (str(base), t)
        if k in memo:                  # 같은 항목이 여러 번 (예: 같은 파일 10만 줄) → 한 번만 확인
            return memo[k]
        memo[k] = _rel(t)
        return memo[k]

    def _rel(t: str) -> Path:
        if "$" in t or "`" in t:
            raise RtlError(f".f 안의 환경 변수·치환은 풀지 않습니다 (안전): {_safe(t)} — 실제 경로로 적어 주세요.")
        p = Path(t).expanduser()
        try:
            return resolve(str(p if p.is_absolute() else base / p))
        except ValueError as exc:
            allowed = str(exc).splitlines()[-1]
            raise RtlError(f"허용되지 않은 경로입니다 (.f 항목): {_safe(t)}\n{_safe(allowed, 300)}")

    i = 0
    while i < len(toks):
        t = toks[i]
        if len(acc["files"]) > MAX_FILES:
            raise RtlError(f".f의 파일이 너무 많습니다 ({MAX_FILES}개 초과).")
        if t.startswith("+incdir+"):
            for d in t[len("+incdir+"):].split("+"):
                if d:
                    acc["incdirs"].append(rel(d))
        elif t.startswith("+define+"):
            for d in t[len("+define+"):].split("+"):
                if d:
                    if "$" in d:
                        raise RtlError(f".f 안의 환경 변수는 풀지 않습니다: {_safe(d)}")
                    acc["defines"].append(d)
        elif t in ("-f", "-F"):
            i += 1
            if i >= len(toks):
                break
            sub = rel(toks[i])
            if not sub.is_file():
                raise RtlError(f".f 안의 -f 파일이 없습니다: {_safe(toks[i])}")
            read_filelist(sub, resolve, depth + 1, seen, acc)
        elif t == "-I" or t == "-incdir":
            i += 1
            if i < len(toks):
                acc["incdirs"].append(rel(toks[i]))
        elif t.startswith("-I") and len(t) > 2:
            acc["incdirs"].append(rel(t[2:]))
        elif t == "-D":
            i += 1
            if i < len(toks):
                acc["defines"].append(toks[i])
        elif t.startswith("-D") and len(t) > 2:
            acc["defines"].append(t[2:])
        elif t == "-v":
            i += 1
            if i < len(toks):
                f = rel(toks[i])
                _check_src(f)
                if f not in acc.setdefault("_seen_files", set()):
                    acc["_seen_files"].add(f)
                    acc["files"].append(f)
        elif t == "-y" or t.startswith("+libext+"):
            if t == "-y":
                i += 1
            if len(acc["warnings"]) < 50:
                acc["warnings"].append(f".f의 라이브러리 폴더 지정(-y/+libext+)은 쓰지 않았습니다: {_safe(t)}")
        elif t.startswith(("-", "+")):
            if len(acc["warnings"]) < 50:
                acc["warnings"].append(f".f의 모르는 옵션은 건너뛰었습니다: {_safe(t)}")
        elif (str(base), t) in memo and memo[(str(base), t)] in acc.get("_seen_files", ()):
            pass                       # 이미 넣은 파일
        else:
            f = rel(t)
            _check_src(f)
            if f.suffix.lower() not in RTL_EXTS:
                raise RtlError(f".f 안의 파일 형식을 모릅니다: {_safe(f.name)} (지원: {', '.join(RTL_EXTS)})")
            if f not in acc.setdefault("_seen_files", set()):     # 같은 파일 여러 번 → 한 번만
                acc["_seen_files"].add(f)
                acc["files"].append(f)
        i += 1
    return acc


def check_includes(files: list[Path], incdirs: list[Path], resolve: Callable[[str], Path]) -> None:
    """`include 가 허용 폴더 밖 파일을 읽지 않는지 미리 확인한다 (rtlna가 찾을 수 있는 자리 모두)."""
    todo = list(files)
    done: set[str] = set()
    while todo:
        f = todo.pop()
        if str(f) in done or f.suffix.lower() in VHDL_EXTS:
            continue
        done.add(str(f))
        if len(done) > MAX_FILES:
            raise RtlError("include 파일이 너무 많습니다.")
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for name in INCLUDE_RX.findall(text):
            name = name.strip()
            cands = [Path(name)] if Path(name).is_absolute() else [f.parent / name] + [d / name for d in incdirs]
            for c in cands:
                if os.path.lexists(c):
                    try:
                        real = resolve(str(c))
                    except ValueError as exc:
                        raise RtlError(f"{f.name}의 `include \"{name}\"이(가) 허용 폴더 밖을 가리킵니다 — 거부합니다.\n{exc}")
                    if real.is_file():
                        todo.append(real)


def _rss(pid: int) -> int | None:
    """프로세스 상주 메모리(바이트). Linux: /proc, macOS: libproc. 모르면 None."""
    try:
        with open(f"/proc/{pid}/statm", "rb") as fh:
            return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        pass
    if sys.platform == "darwin":
        global _LIBPROC
        try:
            import ctypes
            if _LIBPROC is None:
                _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib")
            # rusage_info_v2: uuid(16 B), user, system, pkg_idle, interrupt, pageins, wired, resident, phys_footprint …
            # phys_footprint는 압축된 메모리도 센다 (메모리가 모자랄 때 macOS가 압축하면 resident만으로는 작게 보인다)
            ru = (ctypes.c_uint64 * 40)()
            if _LIBPROC.proc_pid_rusage(ctypes.c_int(pid), ctypes.c_int(2), ru) == 0:
                return max(int(ru[8]), int(ru[9]))
            buf = (ctypes.c_uint64 * 12)()          # struct proc_taskinfo: virtual, resident, …
            n = _LIBPROC.proc_pidinfo(ctypes.c_int(pid), ctypes.c_int(4), ctypes.c_uint64(0), buf,
                                      ctypes.c_int(ctypes.sizeof(buf)))
            return int(buf[1]) if n >= 16 else None
        except (OSError, AttributeError, ValueError):
            return None
    return None


_LIBPROC = None


def _group_pids(pgid: int) -> list[int]:
    """프로세스 그룹의 모든 프로세스 (rtlna와 그 자식·손자). Linux: /proc, macOS: libproc. 모르면 [pgid]."""
    pids: list[int] = []
    if os.path.isdir("/proc/self"):
        try:
            for d in os.listdir("/proc"):
                if not d.isdigit():
                    continue
                try:
                    with open(f"/proc/{d}/stat", "rb") as fh:
                        st = fh.read().decode("ascii", "replace")
                    if int(st.rsplit(")", 1)[1].split()[2]) == pgid:
                        pids.append(int(d))
                except (OSError, ValueError, IndexError):
                    continue
        except OSError:
            pass
    elif sys.platform == "darwin":
        global _LIBPROC
        try:
            import ctypes
            if _LIBPROC is None:
                _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib")
            buf = (ctypes.c_int * 2048)()
            n = _LIBPROC.proc_listpids(ctypes.c_uint32(2), ctypes.c_uint32(pgid), buf, ctypes.c_int(ctypes.sizeof(buf)))
            pids = [buf[i] for i in range(max(0, n) // ctypes.sizeof(ctypes.c_int)) if buf[i] > 0]
        except (OSError, AttributeError, ValueError):
            pids = []
    return pids or [pgid]


def _group_rss(pgid: int) -> int | None:
    """그룹 전체 상주 메모리 합 (바이트). 하나도 못 재면 None."""
    total, known = 0, False
    for pid in _group_pids(pgid):
        r = _rss(pid)
        if r is not None:
            total += r
            known = True
    return total if known else None


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.communicate(timeout=5)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass


OPTION_VALUE_RX = re.compile(r"^[A-Za-z_$\\][\w$./\[\]:*?\\-]{0,255}$")


def check_option_value(name: str, value: str) -> None:
    """top·instance·cone 값: 식별자·계층 경로·글롭만 (옵션처럼 '-'로 시작하거나 공백·제어 문자가 있으면 거부)."""
    if value and not OPTION_VALUE_RX.match(value):
        raise RtlError(f"{name} 값이 올바르지 않습니다: {_safe(value)} — 모듈·인스턴스 경로(u_core/u_alu)나 넷 이름(글롭 *, ? 가능)을 "
                       "주세요 ('-'로 시작하거나 공백이 있으면 안 됩니다).")


def run(files: list[Path], *, incdirs: list[Path] = (), defines: list[str] = (), libs: list[Path] = (),
        top: str = "", instance: str = "", flatten: bool = False, cone: str = "", depth: int = -1,
        max_cells: int = 8000, timeout: float = DEFAULT_TIMEOUT,
        allow_roots: list[Path] = ()) -> tuple[dict, list[str]]:
    """rtlna export --format schematic 을 실행해 JSON(dict)과 경고 줄들을 돌려준다.
    allow_roots: rtlna가 읽고 쓸 수 있는 폴더 (VISIO_ALLOWED_DIRS 항목들). 출력용 임시 폴더는 자동으로 더한다.
    rtlna 1.2.0 이상의 --allow-root로 .f 항목·`include·-o까지 그 안으로 묶는다 (이 쪽의 실제 경로 검사와 이중으로)."""
    script = rtlna_script()
    for nm, v in (("top", top), ("instance", instance), ("cone", cone)):
        check_option_value(nm, v)
    total = 0
    for f in list(files) + list(libs):
        if not f.is_absolute():
            raise RtlError(f"내부 오류: 절대 경로가 아닌 입력 {f}")
        total += f.stat().st_size
    if total > MAX_SRC_BYTES:
        raise RtlError(f"입력 소스가 너무 큽니다 ({total // (1024 * 1024)} MB > {MAX_SRC_BYTES // (1024 * 1024)} MB).")
    with tempfile.TemporaryDirectory(prefix="visio-rtlna-") as tmp:
        out = Path(tmp).resolve() / "schematic.json"
        roots = [Path(tmp).resolve()] + [Path(r).resolve() for r in allow_roots]
        if len(roots) == 1:
            raise RtlError("내부 오류: rtlna에 줄 허용 폴더(allow_roots)가 없습니다.")
        posix = os.name == "posix"
        # posix: 감시(rtlna_guard.py)를 거쳐 같은 프로세스에서 rtlna를 실행 — 서버가 SIGKILL로 죽어도 표준 입력 파이프가
        # 닫히거나 부모 번호가 바뀌면 그룹째 끝난다
        argv = [sys.executable, "-I"] + ([str(GUARD)] if posix and GUARD.is_file() else []) + \
            [str(script), "export", "--format", "schematic", "--no-cache"]
        for r in dict.fromkeys(str(r) for r in roots):
            argv += ["--allow-root", r]
        argv += ["-o", str(out), "--max-cells", str(max(1, int(max_cells)))]
        # rtlna 1.4.0의 기본 시간 제한은 8초 고정. 이 쪽 종료 시한보다 조금 짧게 넘겨 rtlna가 스스로 멈추고 이유를 적게 한다
        # (항상 이 쪽 시한 이하: 1..300초)
        argv.append(f"--time-limit={max(1, min(300, int(float(timeout) - 0.5)))}")
        # 옵션 값은 `--옵션=값` 한 덩어리로 (값이 '-'로 시작해도 다른 옵션으로 읽히지 않게; 앞에서 이미 거부)
        if top:
            argv.append(f"--top={top}")
        if instance:
            argv.append(f"--instance={instance}")
        if flatten:
            argv.append("--flatten")
        if cone:
            argv.append(f"--cone={cone}")
        if depth is not None and depth >= 0:
            argv += ["--depth", str(int(depth))]
        for d in incdirs:
            argv.append(f"-I{d}")
        for d in defines:
            argv.append(f"-D{d}")
        for lp in libs:
            argv.append(f"--lib={lp}")
        argv += ["--"] + [str(f) for f in files]
        env = {"PATH": os.defpath, "HOME": tmp, "TMPDIR": tmp, "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONIOENCODING": "utf-8", "LANG": "C.UTF-8"}
        if sys.platform == "win32":
            for k in ("SYSTEMROOT", "WINDIR"):
                if os.environ.get(k):
                    env[k] = os.environ[k]
            env["USERPROFILE"] = tmp
        err_path = Path(tmp) / "stderr.txt"
        over_mem = False
        with open(err_path, "wb") as err_f:
            guarded = posix and GUARD.is_file()
            kw = dict(cwd=tmp, env=env, stdin=subprocess.PIPE if guarded else subprocess.DEVNULL,
                      stdout=subprocess.DEVNULL, stderr=err_f, shell=False)
            if posix:
                kw.update(start_new_session=True, preexec_fn=_limit_child)   # 프로세스 그룹 + 메모리 상한(지원 OS)
            proc = subprocess.Popen(argv, **kw)
            if posix:
                _LIVE.add(proc.pid)
            # 시간·메모리 감시: rlimit을 못 쓰는 OS(macOS)도 있으니 상주 메모리를 직접 재서 넘으면 그룹째 끝낸다
            deadline = time.monotonic() + float(timeout)
            try:
                while True:
                    try:
                        proc.wait(timeout=0.05)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    rss = _group_rss(proc.pid) if posix else _rss(proc.pid)
                    if rss is not None and rss > CHILD_MEM_BYTES:
                        over_mem = True
                        _kill_group(proc)
                        break
                    if time.monotonic() > deadline:
                        _kill_group(proc)
                        raise RtlError(f"rtl-netlist-analyzer가 {float(timeout):.0f}초 안에 끝나지 않아 멈췄습니다. "
                                       "top·instance·cone·depth로 범위를 좁혀 주세요.")
            except BaseException:
                _kill_group(proc)
                raise
            finally:
                _LIVE.discard(proc.pid)
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
        with open(err_path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 200_000))
            err = fh.read().decode("utf-8", "replace")
        if over_mem or "MemoryError" in err:
            raise RtlError(f"rtl-netlist-analyzer가 메모리 상한({CHILD_MEM_BYTES // (1024 * 1024)} MB)을 넘어 멈췄습니다. "
                           "top·instance·cone·depth로 범위를 좁혀 주세요.")
        if proc.returncode is not None and proc.returncode < 0:
            raise RtlError(f"rtl-netlist-analyzer가 신호 {-proc.returncode}(으)로 중단되었습니다 (밖에서 끝냈거나 OS가 멈춤). "
                           "다시 시도하거나 범위를 좁혀 주세요.")
        if proc.returncode != 0 or not out.is_file():
            if "invalid choice: 'schematic'" in err or "argument --format" in err or \
                    ("unrecognized arguments" in err and ("--no-cache" in err or "--allow-root" in err)):
                raise RtlError("설치된 rtl-netlist-analyzer가 옛 버전입니다 (schematic 내보내기와 --allow-root가 있는 "
                               "1.2.0 이상 필요). 스킬을 새 버전으로 바꾸거나 RTLNA_DIR로 새 버전을 지정해 주세요.")
            if "stopped: time limit" in err:
                raise RtlError(f"rtl-netlist-analyzer가 {float(timeout):.0f}초 안에 끝나지 않아 멈췄습니다. "
                               "top·instance·cone·depth로 범위를 좁혀 주세요.")
            tail = "\n".join(x for x in err.strip().splitlines()[-8:])
            raise RtlError(f"RTL을 읽지 못했습니다 (rtl-netlist-analyzer 종료 코드 {proc.returncode}):\n{tail}")
        if out.stat().st_size > MAX_JSON_BYTES:
            raise RtlError("rtl-netlist-analyzer 출력이 너무 큽니다. instance·cone·depth로 범위를 좁혀 주세요.")
        try:
            doc = json.loads(out.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RtlError(f"rtl-netlist-analyzer 출력 JSON을 읽지 못했습니다: {exc}")
    warns = [ln.strip() for ln in err.splitlines()
             if ln.strip() and not ln.startswith(("written:", "schematic:"))][:30]
    return doc, warns
