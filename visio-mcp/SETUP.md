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
