# Visio MCP 서버 (macOS · Windows · Linux)

## 설치

    cd /path/to/UTILITIES/visio-mcp
    /opt/homebrew/bin/python3 -m venv .venv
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

    claude mcp add visio -s user -e VISIO_ALLOWED_DIRS=/Users/<you>/Downloads -- \
      /path/to/UTILITIES/visio-mcp/.venv/bin/python \
      /path/to/UTILITIES/visio-mcp/visio_mcp_server.py

Claude 앱 (claude_desktop_config.json 의 "mcpServers"):

    "visio": {
      "command": "/path/to/UTILITIES/visio-mcp/.venv/bin/python",
      "args": ["/path/to/UTILITIES/visio-mcp/visio_mcp_server.py"],
      "env": {"VISIO_ALLOWED_DIRS": "/Users/<you>/Downloads"}
    }

Claude 앱은 완전히 종료(Cmd+Q) 후 재실행해야 반영됩니다.

Windows:
- 설정 파일 위치: `%APPDATA%\Claude\claude_desktop_config.json`
- JSON 안의 경로는 `\\`로 적습니다: `"C:\\Users\\me\\Downloads"`
- 허용 폴더 여러 개는 Windows에서 `;`, macOS·Linux에서 `:`로 구분합니다.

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

- create_visio_schematic: 논리 회로 넷리스트 → 회로도 .vsdx
  - 입력: 구조적 Verilog(`and U1 (y, a, b);`, `DFFRX1 F1 (.D(d), .CK(clk), .Q(q));`) 또는 JSON
    (`{"inputs": [...], "outputs": [...], "cells": [{"name", "type", "inputs", "output"} 또는 {"name", "type", "pins": {핀: 넷}}]}`).
    텍스트를 바로 넣거나 .v/.json 파일 경로를 줍니다.
  - 기호: AND·OR·NAND·NOR·XOR·XNOR·NOT·BUF 게이트 모양, D 플립플롭(클럭 삼각형, 스캔 SI/SE, 리셋·셋)·래치·2:1 MUX,
    표준 셀은 논리 함수대로 게이트 나무로 그립니다 (반전 입력은 게이트 입구의 동그라미):
    AOI·OAI·AO·OA(21…2222), IND·INR·IIND (`IND2 = !(!A1 & B1)`), IAO·IOA, AOAI211·OAOI211, MAOI22·MOAI22,
    sky130 a2bb2oi·a21boi·nand2b (핀 이름이 _N이면 반전).
    전용 기호: 가산기(Σ FA/HA, 4:2 압축기), 클록 게이트 ICG(인에이블(+TE) → 래치 → AND, CKLH형은 OR),
    3상태 버퍼·인버터(BUFT·INVT·ebufn: 위쪽 인에이블, 낮은 쪽 활성이면 동그라미), 지연 셀(DEL·dlygate: DLY 삼각형),
    타이 셀(TIE 1/0), 다수결 MAOI222(MAJ 상자), MUX3·MUX4(상자, 선택 핀은 아래쪽).
    그 밖의 셀은 핀 이름이 붙은 상자. 입출력 포트는 화살표 모양, 구동 없는 넷은 점선 포트로 표시하고 경고합니다.
  - 셀 이름: 표준 게이트 이름(and2, NAND2X1), TSMC(ND2D1BWP…, CKND2BWP=클록 인버터, CKND2D2BWP=클록 NAND,
    AOI21D1BWP, FA1D1BWP, CKLNQD1BWP), sky130(sky130_fd_sc_hd__a21oi_1, __dlclkp_1)을 알아봅니다.
    DCAP·FILL·TAPCELL 같은 물리 전용 셀은 그리지 않습니다.
  - liberty="a.lib,b.lib"를 주면 셀 함수·핀 방향·플립플롭/래치/ICG 여부를 Liberty에서 읽습니다 (이름 추측보다 우선).
    IOA·IAOI·IOAI·MAOI22·MOAI22는 라이브러리마다 정의가 달라, Liberty 없이 그리면 결과에 "이름으로 미루어 그린 셀"로 알려 줍니다.
  - label_nets=true면 넷 이름을 넷마다 한 번, 가장 긴 가로 구간 바로 위에 붙입니다 (선과 겹치지 않음).
  - skew=<rtlna skew --json 결과 경로>를 주면 스큐 쌍마다 페이지를 하나씩 만들어 강조합니다:
    공통 클록 경로(뿌리 → 갈림점) 보라, launch 클록 가지 빨강, capture 클록 가지 파랑, 데이터 경로 초록,
    갈림점(CPPR 공통점)에 주황 동그라미와 넷 이름, launch·capture 레지스터는 옅은 빨강·파랑 바탕, 위쪽에 범례(쌍·skew·flags).
    skew_pairs="3"(|skew| 큰 순서로 3쌍, 기본) 또는 "_442_->_421_/D, u1/q_reg"(이름이 맞는 쌍만).
    예: rtlna skew design.v --same-clock -n 0 --json > skew.json → create_visio_schematic(..., skew="skew.json")
  - 배치·배선: 입력 → 출력 순서로 왼→오른쪽 열, 직각 배선, 갈림점에 점, 되먹임(플립플롭·래치 루프)은 위·아래로 우회.
    선은 모두 게이트 핀(연결점)에 붙어 있어 Visio에서 게이트를 옮기면 선이 따라옵니다.
  - 도형 데이터: 게이트 = 셀·이름·핀(핀=넷), 선 = 넷 이름. read_visio로 다시 읽으면 넷리스트가 그대로 나옵니다.
  - 저장 후 파일을 다시 읽어 연결이 넷리스트와 같은지 스스로 확인하고 결과를 알려줍니다.
- pptx_to_visio: PowerPoint 슬라이드에 그린 도형 → .vsdx (슬라이드 하나 = 페이지 하나)
  - 위치·크기·회전·뒤집기·채움·선(굵기·점선·화살표)·글자, 기본 도형 약 40종과 자유형(custGeom) 경로, 그림, 그룹(풀어서)
  - 도형에 붙은 연결선은 Visio에서도 같은 자리에 붙입니다. 표·차트·SmartArt는 건너뛰고 경고로 알려줍니다.
- preview_visio: 페이지를 PNG로 렌더링 (visio-viewer와 같은 규칙 — 마스터·스타일 상속, 호·타원호, 점선, 화살표, 글자 줄바꿈·정렬, 배경 페이지, 그림). Visio 화면과 완전히 같지는 않음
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
- Verilog는 구조적 넷리스트만: `assign y = x;` 외의 식, always 블록, 묶음 연결 `{a,b}`는 그리지 않고 경고합니다.
  핀 이름 없이 순서로 연결한 셀은 P1, P2…로 그립니다.
- 큰 회로(수십 개 이상)는 페이지가 커지고 선이 많아집니다 — 모듈별로 나눠 그리는 것을 권장합니다.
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
