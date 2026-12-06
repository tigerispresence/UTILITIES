# PPTX MCP 서버 (macOS · Windows · Linux)

## 설치

Homebrew python은 시스템 전역 pip 설치를 막으므로 프로젝트 안 가상환경을 씁니다.

    cd /path/to/UTILITIES/pptx-mcp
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

    claude mcp add pptx -s user -e PPTX_ALLOWED_DIRS=/Users/<you>/Downloads -- \
      /path/to/UTILITIES/pptx-mcp/.venv/bin/python \
      /path/to/UTILITIES/pptx-mcp/pptx_mcp_server.py

Claude 앱 (claude_desktop_config.json 의 "mcpServers"):

    "pptx": {
      "command": "/path/to/UTILITIES/pptx-mcp/.venv/bin/python",
      "args": ["/path/to/UTILITIES/pptx-mcp/pptx_mcp_server.py"],
      "env": {"PPTX_ALLOWED_DIRS": "/Users/<you>/Downloads"}
    }

Claude 앱은 완전히 종료(Cmd+Q) 후 재실행해야 반영됩니다. Claude Code는 새 세션부터 반영됩니다.

Windows:
- 설정 파일 위치: `%APPDATA%\Claude\claude_desktop_config.json`
- JSON 안의 경로는 `\\`로 적습니다: `"C:\\Users\\me\\Downloads"`
- 허용 폴더 여러 개는 Windows에서 `;`, macOS·Linux에서 `:`로 구분합니다.

## 도구

- list_pptx: 폴더의 PPTX 목록 + 슬라이드 수 · 첫 제목.
  내용이 같은 사본은 "내용 동일", 많이 겹치는 파일은 "유사 (n%)"로 표시
- pptx_outline: 슬라이드 번호와 제목 (노트 있는 슬라이드는 [노트])
- read_pptx: 슬라이드 본문 추출. slides="2,5,7" / "3-6" 으로 필요한 장만.
  응답 최대 max_chars=30000자 — 넘으면 슬라이드 단위로 멈추고 이어 읽을 slides를 알려줌.
  노트는 기본 제외 (include_notes=True 로 포함).
  그림 속 글자는 기본 제외 — 결과 끝에 그림 있는 슬라이드 번호를 알려줌 (ocr=True 로 제자리에 포함)
- ocr_pptx: 그림(스크린샷·붙여넣은 표/도표·스캔) 속 글자만 OCR (한국어·영어, OS별 엔진 자동 선택 — 아래 OCR 절)
  - 슬라이드에서 잘라낸(crop) 부분은 빼고 읽음
  - 긴 변 100px 미만 아이콘은 건너뜀, 반복 그림(로고)은 한 번만
  - 한 번에 그림 40개까지. 같은 그림은 서버가 기억해 두 번째부터 즉시
  - 도표 OCR은 글자 배치가 흐트러지거나 오인식이 있을 수 있음 → 중요한 수치는 원본 확인
- pptx_notes: 발표자 노트만
- search_pptx: 파일 또는 폴더 전체에서 문구 검색 → 슬라이드당 한 줄 (사본 파일은 건너뜀).
  4글자 이하 영문 검색어(DFT, SSN…)는 단어 단위로만 일치
- diff_pptx: 두 버전 비교 → 추가·삭제·수정된 슬라이드와 바뀐 줄만
- summarize_deck (prompt): 업무용 요약 템플릿

## 토큰 절약 요령

1. list_pptx로 사본·유사 파일 확인 → 사본은 읽지 않기
2. 버전이 여러 개면 하나만 read_pptx, 나머지는 diff_pptx
3. 어디 있는지 모르면 search_pptx → 해당 슬라이드만 read_pptx(slides=...)

실측 (2026-12-05, 실제 업무 덱 기준):
- 같은 덱의 두 버전(11장): 둘 다 읽기 25,551자 → diff_pptx 2,027자 (-92%)
- 같은 덱 전체 읽기: 13,172자 → 10,401자 (-21%, 노트 기본 제외 + 제목 중복 제거)
- 'SSN' 폴더 검색: 27개 슬라이드 3,945자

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
- 결과에 쓴 엔진이 표시됩니다: `## p.1 (OCR · vision)`, `# deck.pptx — 그림 OCR (rapidocr)`.
- 엔진이 하나도 없으면 OCR만 꺼지고, 이유와 설치 방법을 결과에 알려줍니다.
- 처음 OCR할 때 엔진 준비 시간이 걸릴 수 있습니다 (macOS Vision은 최초 1회 수십 초, RapidOCR은 모델 다운로드).
- 위첨자·작은 글씨·저해상도 스캔, 표·도표는 오인식이 있을 수 있습니다. 중요한 숫자는 원본과 대조하세요.
- 검증 상태 (2026-12-05): macOS Vision · RapidOCR은 실제 문서로 확인. Windows OCR · Tesseract는 코드만 있고
  해당 OS에서 아직 실행해 보지 않았습니다 (Windows OCR 코드는 winrt 패키지의 API 정의와 대조함).

## 보안 메모

- PPTX_ALLOWED_DIRS 밖의 경로는 서버가 거부합니다. 범위를 넓히지 마세요.
- PPTX_ALLOWED_DIRS는 필수입니다. 설정하지 않거나 비워 두면 홈 폴더를 대신 허용하지 않고,
  모든 도구가 "PPTX_ALLOWED_DIRS 환경변수가 설정되지 않아 어떤 파일도 읽지 않습니다"라는
  안내만 돌려줍니다 (여러 폴더는 macOS·Linux에서 `:`, Windows에서 `;`로 구분).
- 폴더를 훑는 list_pptx·search_pptx도 파일마다 실제 경로(심볼릭 링크를 따라간 경로)를 확인해,
  허용 폴더 밖을 가리키는 링크는 목록·검색 결과에 넣지 않습니다.
- stdio 방식이라 서버는 이 PC에서만 돌고, 파일 내용은 PC를 벗어나지 않습니다.
- DRM이 걸린 파일은 열리지 않고 그 사실을 알려주는 메시지가 나옵니다.
