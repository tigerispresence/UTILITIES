"""rtlna 자식 프로세스 감시 (서버가 rtl-netlist-analyzer를 이 파일을 거쳐 실행한다).

서버가 SIGKILL 등으로 갑자기 죽으면 신호 처리기가 돌지 않아 rtlna가 고아로 남을 수 있다. 이 감시는
1) 표준 입력 파이프: 서버는 쓰지 않고 열어 두기만 한다. 서버가 죽으면 파이프가 닫혀 EOF가 온다.
2) 부모 번호: getppid()가 바뀌면(부모가 죽어 다른 프로세스에 입양됨) 부모가 없는 것이다.
둘 중 하나라도 일어나면 자기 프로세스 그룹(rtlna와 그 자식들) 전체를 끝낸다.

사용: python3 -I rtlna_guard.py <rtlna.py> <인자…>  (rtlna는 같은 프로세스에서 runpy로 실행)
"""

import os
import runpy
import signal
import sys
import threading
import time


def _die() -> None:
    try:
        os.killpg(os.getpgrp(), signal.SIGKILL)
    except OSError:
        pass
    os._exit(137)


def _watch_stdin() -> None:
    try:
        while True:
            data = os.read(0, 4096)
            if not data:          # EOF: 서버 쪽 파이프가 닫혔다
                _die()
    except OSError:
        _die()


def _watch_parent(ppid: int) -> None:
    while True:
        time.sleep(0.2)
        if os.getppid() != ppid:
            _die()


def main() -> None:
    if len(sys.argv) < 2:
        sys.stderr.write("usage: rtlna_guard.py <rtlna.py> [args...]\n")
        sys.exit(2)
    ppid = os.getppid()
    if ppid == 1:                 # 시작하자마자 부모가 없다
        _die()
    for target in (_watch_stdin,):
        threading.Thread(target=target, daemon=True).start()
    threading.Thread(target=_watch_parent, args=(ppid,), daemon=True).start()
    script = sys.argv[1]
    sys.argv = [script] + sys.argv[2:]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
