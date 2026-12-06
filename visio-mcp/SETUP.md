# Visio MCP 서버 (macOS · Windows · Linux)

## 설치

    cd <visio-mcp 폴더>
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt

Python 3.11 이상이 필요합니다 (3.10 이하는 pip 설치 단계에서 실패).

- macOS: 위 명령 (Intel Mac의 Homebrew python은 `/usr/local/bin/python3`)
- Windows (PowerShell):

      py -3.12 -m venv .venv
      .venv\Scripts\pip install -r requirements.txt

  서버 실행 파일은 `.venv\Scripts\python.exe`
- Linux: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
  (Debian/Ubuntu는 먼저 `sudo apt install python3-venv`). Linux용 Claude 앱은 없으므로 Claude Code로 등록합니다.

## 등록

Claude Code:

    claude mcp add visio -s user -e VISIO_ALLOWED_DIRS=<허용 폴더> -e RTLNA_DIR=<rtl-netlist-analyzer 폴더> -- \
      <visio-mcp 폴더>/.venv/bin/python <visio-mcp 폴더>/visio_mcp_server.py

Claude 앱 (claude_desktop_config.json 의 "mcpServers"):

    "visio": {
      "command": "<visio-mcp 폴더>/.venv/bin/python",
      "args": ["<visio-mcp 폴더>/visio_mcp_server.py"],
      "env": {"VISIO_ALLOWED_DIRS": "<허용 폴더>", "RTLNA_DIR": "<rtl-netlist-analyzer 폴더>"}
    }

Claude 앱은 완전히 종료(Cmd+Q) 후 재실행해야 반영됩니다.

Windows:
- 설정 파일 위치: `%APPDATA%\Claude\claude_desktop_config.json`
- JSON 안의 경로는 `\\`로 적습니다: `"C:\\Users\\me\\Downloads"`
- 허용 폴더 여러 개는 Windows에서 `;`, macOS·Linux에서 `:`로 구분합니다.

환경 변수:
- VISIO_ALLOWED_DIRS: 읽고 쓸 수 있는 폴더 (꼭 지정하세요. 없거나 비어 있으면 모든 도구가 아무 파일도 읽거나 쓰지 않고
  설정 방법을 안내합니다). 상대 경로로 준 저장 위치는 첫 번째 허용 폴더 기준입니다.
- VISIO_TIME_BUDGET_S: create_visio_schematic 한 번의 시간 예산 (기본 9초, 2~300). 넘으면 멈추고 범위를 좁히라고 알려 줍니다.
- RTLNA_DIR: rtl-netlist-analyzer 스킬 폴더 (RTL 회로도용, 기본 `~/.claude/skills/rtl-netlist-analyzer`;
  `export --format schematic`과 `--allow-root`를 지원하는 1.2.0 이상이어야 함)
- VISIO_VIEWER_HTML: visio-viewer index.html 위치 (기본 ../visio-viewer/index.html)

## 도구

지원 형식: .vsdx · .vsdm. 옛 바이너리 .vsd는 읽지 못합니다 → Visio에서 .vsdx로 저장
(Visio가 없으면 LibreOffice Draw로 열어 .vsdx로 내보내기). vsdx 내부 XML을 직접 읽어서 Visio 없이 동작합니다.

- list_visio: 폴더의 Visio 파일 목록 + 페이지 이름·도형 수·연결 수, 사본("내용 동일")·"유사 (n%)" 표시
- visio_outline: 구조만 — 페이지별 도형·연결·그림 수, 컨테이너/스윔레인 이름, 많이 쓴 도형 종류, 배경 페이지 표시
- read_visio: 다이어그램을 구조로 —
  - 도형: `[id] 글자 (도형 종류)`, 위→아래·왼→오른쪽 순서. 글자·데이터 없는 장식 도형은 제외
  - 도형 데이터(Shape Data): 마스터 기본값 + 도형별 값. 값을 넣지 않은 칸은 제외
  - 컨테이너/스윔레인: 소속 도형을 그 아래에 들여 써서 (Visio의 소속 정보, 없으면 위치로 판단)
  - 연결: `A[id] → B[id] : 선 라벨` (→ 끝 화살표, ← 시작, ↔ 양쪽, — 없음)
  - 그룹 도형은 들여쓰기. 배경 페이지는 기본 제외 (include_background=True)
  - pages="1,3" / "2-4" / 페이지 이름. 응답 최대 max_chars=30000자, 넘으면 이어 읽을 pages를 알려줌
- search_visio: 파일 또는 폴더 전체에서 도형 글자·도형 데이터·연결선 라벨 검색 (사본은 건너뜀)
- diff_visio: 두 버전 비교 → 도형 추가·삭제·글자/데이터 변경, 연결 추가·삭제 (페이지는 이름으로 짝지음)
- ocr_visio: 다이어그램에 붙여 넣은 그림(스크린샷·스캔) 속 글자 OCR
- summarize_diagram (prompt): 흐름·담당별 역할 요약 템플릿
- 만들기: create_visio_schematic · pptx_to_visio · preview_visio · view_visio (아래 절)

## 만들기 도구 (회로도 · PPTX → Visio)

- create_visio_schematic: RTL(Verilog·SystemVerilog·VHDL) 또는 게이트 넷리스트 → 읽기 쉬운 회로도 .vsdx
  - 입력 (텍스트 또는 파일 경로):
    - RTL `.v .sv .vhd .vhdl`, 파일 목록 `.f` → rtl-netlist-analyzer(rtlna)로 elaboration 해서 버스 단위로 그립니다.
      rtlna 위치: 환경 변수 RTLNA_DIR (기본 `~/.claude/skills/rtl-netlist-analyzer`). 없으면 한국어로 안내합니다.
    - rtlna `export --format schematic` 결과 JSON (`"schema": "rtlna-schematic/1"`). 모르는 버전·필드·셀 종류는 거부.
    - 예전 형식: 구조적 Verilog(`and U1 (y, a, b);`, `DFFRX1 F1 (.D(d), .CK(clk), .Q(q));`) 또는 넷리스트 JSON
      (`{"inputs": [...], "outputs": [...], "cells": [{"name", "type", "pins": {핀: 넷}}]}`).
    - engine="auto"(기본): 모듈 하나짜리 구조적 넷리스트면 게이트 넷리스트로, always·식 assign·여러 모듈이 있으면 rtlna로.
      engine="netlist"는 예전 방식만, engine="rtl"은 항상 rtlna.
  - 기호 (RTL): 레지스터(폭 [7:0], 클록 삼각형, 리셋 R), n:1 MUX 사다리꼴(선택 S는 아래 좁은 쪽), 연산 동그라미
    (+ - × < ==), 게이트·리덕션은 IEEE 모양, CONCAT·자르기는 검은 막대(버스 리퍼, 가지마다 비트 범위, 가지 24개 넘으면 접음),
    상수는 값이 적힌 회색 꼬리표(도형 데이터 '값'), 하위 모듈은 포트가 달린 파란 상자(핀 이름 길이에 맞춘 폭),
    정의가 없는 모듈(블랙박스)은 주황 점선 상자 '? 모듈'(핀 방향은 이름으로 추측, 핀 이름 뒤 '?'),
    for 문 비트 뒤집기·재배열은 '⇄' 상자 하나. 도형 데이터에 셀 이름·종류·폭·소스 파일:줄(파일 이름만)을 넣습니다.
  - 기호 (게이트 넷리스트): AND·OR·NAND·NOR·XOR·XNOR·NOT·BUF, D 플립플롭(스캔·리셋·셋)·래치·MUX,
    AOI·OAI 등 복합 셀은 게이트 나무, 가산기(Σ FA/HA), ICG, 3상태, 지연, 타이 셀. 그 밖은 핀 이름이 붙은 상자.
    liberty="a.lib,b.lib"를 주면 셀 함수·핀 방향을 Liberty에서 읽습니다 (이름 추측보다 우선).
  - 버스: 여러 비트 신호는 굵은 선 하나 + "/8". 비트별 레지스터·MUX(q_reg[0..7])는 기호 하나로 합칩니다.
    bit_level=true면 예전처럼 비트마다 그립니다.
  - 배치: 왼쪽(입력) → 오른쪽(출력) 단계별 열, 레지스터는 자기 열, 열 사이 순서를 바꿔 선 교차를 줄이고
    한 넷은 가능한 한 곧게. 되먹임은 위·아래로 돌립니다. 기호끼리는 겹치지 않게 놓습니다 (선 교차·꺾임은 남을 수 있음).
    클록·리셋은 선 대신 이름 깃발로 붙입니다 — route_clocks=true면 선으로. 클록 도메인마다 색이 달라
    깃발·레지스터 테두리·(선으로 그릴 때) 클록 선과 범례에 같은 색을 쓰고, 도메인을 넘는 데이터 선(CDC)은 자주색 굵은 선.
  - 나누기: 하위 모듈마다 자기 페이지 (상자 클릭 → 하위 페이지, 위쪽 "▲ 상위" → 부모). 한 모듈의 셀은 클록 도메인·출력
    콘 순서로 늘어놓고, 페이지마다 22×17 in 상한 안에 들어가는 만큼(max_cells, 기본 40, 5~200개까지) 채웁니다 — 넘을 때만
    나눕니다. 셀 5개 이하 페이지는 같은 도메인의 페이지(이웃이 아니어도, 신호를 많이 나누는 페이지 먼저)와 합치거나 이웃과
    반씩 다시 나눕니다. 22×17 in을 넘는 페이지는 셀 하나가 그보다 클 때만 남고 결과 표에 '⚠ 큼'으로 표시합니다.
    입력과 연산이 똑같은 조합 셀(같은 식을 여러 번 elaboration한 것)은 하나로 그리고 결과에 그 수를 적습니다.
    페이지 이름은 'p번호 (도메인) 싱크 이름…' (단어 중간에서 자르지 않고 '외 N'), 제목은 '[p번호/전체]' — Visio 페이지 순서와
    같습니다. 페이지 사이 신호는 노란 꼬리표 하나에 문서 전체에서 하나뿐인 이름: RTL 이름, 없으면 그 넷을 만든 레지스터·포트
    이름 + 연산(예 data_rdata_i[15:0]→zext32, operator_i==ALU_AND), 같은 이름이 겹치면 ' #2'. 상대 페이지 번호(정렬, p3–p5처럼
    묶음, 클릭하면 이동). 같은 버스의 조각이 같은 페이지로 가면 꼬리표 하나 + 리퍼로 합치고, SPLIT→CONCAT으로 비트를 그대로 다시
    묶으면 버스 한 줄로 그립니다. 입력 포트를 바로 자르는 SPLIT의 비트는 꼬리표 대신 쓰는 페이지마다 포트와 리퍼를 다시 그립니다.
    출력 포트는 구동하는 곳이 없어도 모두 그립니다 (빨간 '?' 표시, 자체 확인이 입력의 포트 목록과 비교).
    페이지마다 범례·제목 칸(설계·모듈/인스턴스·소스·페이지 x / y), 3장보다 많으면 맨 앞에 목차 페이지 (180줄마다 한 장).
  - 범위 좁히기: top(최상위 모듈), instance("u_core/u_alu" 아래만), cone(넷 이름 글롭의 입력·출력 쪽 셀만),
    depth(계층 단계, cone과 함께면 셀 단계), flatten=true(계층을 펼쳐 한 모듈로).
  - label_nets=true면 넷 이름을 구동 핀 옆에 한 번 적습니다 (기본은 버스 폭만, 이름은 도형 데이터에).
  - skew=<rtlna skew --json 결과>: 쌍마다 페이지 하나 — 공통 클록 경로 보라, launch 가지 빨강, capture 가지 파랑,
    데이터 경로 초록, 갈림점에 주황 동그라미. skew_pairs="3"(|skew| 큰 순서) 또는 "launch->capture, ..." (이름이 맞는 쌍).
    게이트 넷리스트와 RTL 모두 됩니다 (RTL은 펼쳐서, 클록은 선으로 그림).
  - 저장 뒤 파일을 다시 읽어 페이지마다 연결이 그린 넷리스트와 같은지 스스로 확인하고, 페이지 목록(담은 것·셀·선·깃발·
    다른 페이지 연결 수·크기)을 알려 줍니다. 입력에 구동하는 곳이 없는 넷·출력이나 블랙박스가 있으면 '모두 일치' 대신
    '그림이 불완전합니다 — …개'로 알리고 그림에 빨간 '?' 점선(블랙박스는 주황)으로 표시합니다.
    cone·depth·스큐 경로처럼 일부만 그리면 경계에서 잘린 넷은 회색 점선 입력·'범위 밖' 꼬리표로 표시합니다.
  - 안전: 입력 파일, .f 안의 파일·중첩 -f·+incdir+·`include 대상까지 실제 경로로 풀어 VISIO_ALLOWED_DIRS 안인지 확인합니다.
    .f 안의 $VAR·역따옴표는 풀지 않고 거부, 바이너리 .f·.gz 입력은 거부. top·instance·cone 값이 '-'로 시작하면 거부.
    rtlna는 셸 없이 `python -I`, 최소 환경 변수, --no-cache, 허용 폴더마다 --allow-root로 실행하고, 사용자 경로는
    `--` 뒤 절대 경로로, 출력(-o)은 서버가 만든 임시 파일로 받습니다. rtlna는 감시 파일(rtlna_guard.py)을 거쳐 자기 프로세스
    그룹에서 돌고, 8초(또는 남은 예산)를 넘거나 그룹 전체(자식·손자) 메모리 합이 500 MB를 넘으면 그룹째 끝냅니다 (Linux는
    RLIMIT_AS도 겁니다). 서버가 SIGKILL로 죽어도 감시가 표준 입력 EOF·부모 번호 변화를 보고 rtlna 그룹을 끝냅니다.
    상한: view 하나 포트 1500, 문서 전체 포트 4000, 셀 하나 핀 512, 셀 8000, 핀+포트 합 24000 (RTL·게이트 넷리스트 모두),
    페이지 300장(목차 포함), skew_pairs 이름 200개·skew JSON 20 MB. 저장·자체 확인 안에서도 시간 예산을 봅니다.
    1 MB 이하 입력은 10초 안에 그리거나 한국어로 멈춘 이유를 알려 줍니다.
  - 저장은 같은 폴더의 새 임시 파일(이름 예측 불가, O_EXCL)에 쓰고, 그 임시 파일을 다시 읽어 자체 확인한 뒤에만 최종 이름으로
    냅니다 (확인이 실패하면 예전 파일은 그대로). overwrite=false면 os.link(이미 있으면 실패)로 내보내 호출 도중 생긴 파일도
    바꾸지 않고, 같은 경로에 대한 동시 호출은 차례로 처리합니다. 실패하면 임시 파일을 지웁니다. 이름·답의 제어 문자는 '?'로.
    pptx_to_visio도 300장까지만 옮깁니다 (넘으면 경고).
- pptx_to_visio: PowerPoint 슬라이드에 그린 도형 → .vsdx (슬라이드 하나 = 페이지 하나)
  - 위치·크기·회전·뒤집기·채움·선(굵기·점선·화살표)·글자, 기본 도형 약 40종과 자유형(custGeom) 경로, 그림, 그룹(풀어서)
  - 도형에 붙은 연결선은 Visio에서도 같은 자리에 붙입니다. 표·차트·SmartArt는 건너뛰고 경고로 알려줍니다.
- preview_visio: 페이지를 PNG로 간이 렌더링 (만든 결과를 눈으로 확인용, Visio 화면과 완전히 같지는 않음)
- view_visio: .vsdx를 visio-viewer(브라우저 뷰어)로 연다. 파일을 끼워 넣은 <이름>.html을 같은 폴더에 만들고 기본 브라우저로 띄움
  - 같은 이름 html이 이미 있고 이 서버가 만든 것(`<meta name="generator" content="visio-mcp">` 표시)이 아니면 덮어쓰지 않고 <이름>.visio-view.html에 씀 (결과에 실제 파일 경로가 나옴). 열 수 없는 vsdx면 html을 만들지 않음
  - 뷰어 페이지는 열 때 Google Fonts(fonts.googleapis.com)에서 글꼴을 불러옴 (vsdx 내용은 보내지 않음)
  - create_visio_schematic · pptx_to_visio는 저장 뒤 자동으로 이렇게 연다 (끄려면 open_viewer=false)
  - 뷰어 위치: 이 폴더 옆 ../visio-viewer/index.html. 다른 곳이면 환경 변수 VISIO_VIEWER_HTML=<index.html 경로>
- 저장은 VISIO_ALLOWED_DIRS 안에만, .vsdx로만. 같은 이름 파일은 overwrite=true일 때만 덮어씁니다.

### 회로도 그림(이미지)을 Visio로

그림에서 바로 Visio를 만들지 않고 넷리스트를 거칩니다:

1. Claude가 그림을 보고 넷리스트(Verilog)를 씁니다 — 게이트·선을 잘못 읽을 수 있으니 사용자가 확인
2. (선택) 시뮬레이션·진리표로 동작 확인
3. create_visio_schematic → preview_visio로 모양 확인 → Visio에서 열기

예: Wikimedia Commons의 전가산기 그림 → 진리표 8/8 확인 → 회로도 생성,
6-NAND 상승 에지 D 플립플롭 그림 → 클럭 순서 시뮬레이션 확인 → 되먹임 3개 포함 회로도 생성.

### 만들기 도구 제한

- Visio 프로그램에서 열어 본 확인은 아직 못 했습니다 (개발 PC에 Visio 없음). Visio가 저장한 빈 문서
  (vsdx 패키지의 media.vsdx)를 틀로 쓰고 Visio의 동적 연결선 마스터를 쓰지만, 처음 몇 개는 Visio에서 열어 확인해 주세요.
  Visio가 없으면 [visio-viewer](../visio-viewer/)로 볼 수 있습니다.
- Visio가 파일을 열면서 연결선 경로를 다시 정리할 수 있습니다 (연결 관계는 그대로).
- engine="netlist"(예전 파서)는 구조적 넷리스트만: `assign y = x;` 외의 식, always 블록은 그리지 않고 경고합니다.
  RTL은 engine="auto"/"rtl"로 rtlna가 읽습니다. 핀 이름 없이 순서로 연결한 셀은 P1, P2…로 그립니다.
- 셀이 아주 많은 회로(수천 개)는 페이지가 많아집니다 — instance·cone·depth로 좁혀 보는 것을 권장합니다.
  한 번에 다루는 셀은 8000개, 포트는 view당 1500개, 셀 하나의 핀은 512개, 핀 전체 60000개, 페이지는 300장,
  스큐 강조 쌍은 30개(같은 쌍은 한 번), 버스 폭은 65536비트까지입니다.
- 페이지 나누기는 그려 본 크기로 정하므로 아주 넓은 셀 하나(핀 수백 개)는 22×17 in을 넘을 수 있습니다 (결과에 표시).
- PPTX: 회전된 그룹은 회전 없이 풀고, 그라데이션은 첫 색으로, 곡선 연결선은 직각 꺾은선으로 옮깁니다.

## 토큰 절약 요령

1. 그림으로 보는 대신 read_visio — 흐름(연결)을 그대로 따라갈 수 있고 훨씬 적게 듭니다
2. 페이지가 많으면 visio_outline → 필요한 페이지만 read_visio(pages=...)
3. 버전이 여러 개면 diff_visio

## 제한

- VISIO_ALLOWED_DIRS 밖의 경로는 거부합니다. 파일 크기 100MB까지.
- 위치·색·서식은 읽지 않습니다 (도형 순서는 위치로 정렬만).
- 글자 없는 도형끼리의 연결은 도형 종류 이름(예: 프로세스[3])으로 표시됩니다.
- 도형 글자를 바꾸면 diff_visio에서 그 도형에 걸린 연결도 바뀐 것으로 함께 나옵니다.
- EMF/WMF 같은 벡터 그림은 OCR하지 못합니다.
- 검증: 공개 샘플 21개(vsdx 라이브러리 테스트 파일)와 직접 만든 한국어 스윔레인 순서도로 확인.
  실제 업무 Visio 파일로는 아직 확인하지 못했습니다.

## OCR (OS별 자동 선택)

같은 폴더의 `ocr_backends.py`가 실행 중인 OS를 보고, 설치되어 동작하는 첫 엔진을 고릅니다.

| OS | 시도 순서 |
|---|---|
| macOS | Vision → RapidOCR → Tesseract |
| Windows | Windows OCR → RapidOCR → Tesseract |
| Linux | RapidOCR → Tesseract |

- `requirements.txt`가 OS에 맞는 엔진만 설치합니다 (macOS: Vision / Windows: Windows OCR + RapidOCR / Linux: RapidOCR).
- Windows OCR은 한국어 OCR 언어 팩이 있어야 씁니다 (없으면 RapidOCR로 넘어감). 관리자 PowerShell:
  `Add-WindowsCapability -Online -Name "Language.OCR~~~ko-KR~0.0.1.0"`
- RapidOCR은 처음 OCR할 때 한국어 모델을 내려받습니다 (인터넷 한 번 필요). 작은 한글을 위해 이미지를 키워 읽으므로
  Vision보다 느립니다 (페이지당 1~3초).
- Linux의 RapidOCR(onnxruntime)은 glibc 2.28 이상이 필요합니다 (Ubuntu 20.04+, Debian 10+, RHEL 8+).
- Windows ARM64(Snapdragon 노트북 등)는 RapidOCR이 설치되지 않아 Windows OCR만 씁니다 (언어 팩 필요).
- Tesseract(선택): Tesseract와 한국어 데이터 설치 (예: `apt install tesseract-ocr tesseract-ocr-kor`) 후 `pip install pytesseract`.
  실행 파일이 PATH에 없으면 `TESSERACT_CMD`에 경로 지정.
- 엔진 강제: 환경변수 `OCR_BACKEND=vision|windows|rapidocr|tesseract` (Claude Code 등록 시 `-e OCR_BACKEND=...`).
- 결과에 쓴 엔진이 표시됩니다: `# 파일 — 그림 OCR (vision)`.
- 엔진이 하나도 없으면 OCR만 꺼지고, 이유와 설치 방법을 결과에 알려줍니다.
- 처음 OCR할 때 엔진 준비 시간이 걸릴 수 있습니다 (macOS Vision은 최초 1회 수십 초, RapidOCR은 모델 다운로드).
- 위첨자·작은 글씨·저해상도 스캔, 표·도표는 오인식이 있을 수 있습니다. 중요한 숫자는 원본과 대조하세요.
- 검증 상태 (2026-12-05): macOS Vision · RapidOCR은 실제 문서로 확인. Windows OCR · Tesseract는 코드만 있고
  해당 OS에서 아직 실행해 보지 않았습니다 (Windows OCR 코드는 winrt 패키지의 API 정의와 대조함).
