# PDF MCP 서버 (macOS · Windows · Linux)

## 설치

    cd /path/to/UTILITIES/pdf-mcp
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

    claude mcp add pdf -s user -e PDF_ALLOWED_DIRS=/Users/<you>/Downloads -- \
      /path/to/UTILITIES/pdf-mcp/.venv/bin/python \
      /path/to/UTILITIES/pdf-mcp/pdf_mcp_server.py

Claude 앱 (claude_desktop_config.json 의 "mcpServers"):

    "pdf": {
      "command": "/path/to/UTILITIES/pdf-mcp/.venv/bin/python",
      "args": ["/path/to/UTILITIES/pdf-mcp/pdf_mcp_server.py"],
      "env": {"PDF_ALLOWED_DIRS": "/Users/<you>/Downloads"}
    }

Claude 앱은 완전히 종료(Cmd+Q) 후 재실행해야 반영됩니다.

Windows:
- 설정 파일 위치: `%APPDATA%\Claude\claude_desktop_config.json`
- JSON 안의 경로는 `\\`로 적습니다: `"C:\\Users\\me\\Downloads"`
- 허용 폴더 여러 개는 Windows에서 `;`, macOS·Linux에서 `:`로 구분합니다.

## 기능

- list_pdf: 폴더의 PDF 목록 + 페이지 수 · 첫 줄. 내용이 같은 사본은 "내용 동일",
  많이 겹치는 파일은 "유사 (n%)" 표시 (30쪽 넘는 파일은 앞 30쪽 기준).
  분석 결과는 사용자 캐시 폴더의 pdf_index.json 에 저장(파일 경로, 페이지 수, 첫 줄 60자, 해시) → 새/바뀐 파일만 다시 분석.
  위치: macOS `~/Library/Caches/pdf-mcp/`, Windows `%LOCALAPPDATA%\pdf-mcp\Cache\`,
  Linux `$XDG_CACHE_HOME/pdf-mcp/` (기본 `~/.cache/pdf-mcp/`). 환경변수 `PDF_MCP_CACHE_DIR`로 변경 가능.
  처음엔 20초 한도로 일부만 분석하고 다시 호출하면 이어서 함
- diff_pdf: 두 PDF의 텍스트를 줄 단위로 비교해 바뀐 줄만 (원본 vs 서명본, 버전 비교).
  문단 줄바꿈이 바뀌면 변경이 많아 보일 수 있음. 스캔 PDF는 비교 불가
- pdf_outline: 메타데이터 + 북마크 목차 (없으면 페이지별 첫 줄)
- read_pdf: 페이지 범위 텍스트 추출 (한 번에 최대 50쪽, 응답 최대 max_chars=30000자 —
  넘으면 페이지 단위로 멈추고 이어 읽을 start를 알려줌).
  텍스트 레이어가 없는 페이지는 자동으로 OCR (한 번에 최대 20쪽, 제목에 "(OCR · 엔진)" 표시)
- ocr_pdf: 텍스트 레이어를 무시하고 강제 OCR (한 번에 최대 20쪽).
  텍스트가 깨져 나오거나 그림 속 글자를 읽어야 할 때
- search_pdf(query, path): 파일 또는 폴더 전체 검색 → 페이지당 한 줄. 사본 파일은 건너뜀.
  4글자 이하 영문 검색어(DFT, SSN…)는 단어 단위로만 일치. 텍스트 레이어만 검색 (스캔 PDF 제외).
  폴더 첫 검색은 40초 한도 — 다시 호출하면 이어서 (읽은 텍스트는 서버가 떠 있는 동안 메모리에만 보관)
- extract_pdf_images: PDF 속 그림을 파일로 저장 + 앞의 6개를 AI에게 이미지로 보여줌
  - 기본 저장 위치: ~/Downloads/pdf_images/<PDF 파일명>/ (save_dir로 변경, 허용 범위 안만 가능).
    기본 위치가 허용 범위 밖이거나 save_dir가 파일이면 이유와 함께 save_dir 지정을 안내
  - 기존 파일은 덮어쓰지 않음: 같은 이름이 있으면 `p001_0 (2).png`처럼 새 이름으로 저장하고 결과에 표시.
    덮어쓰려면 `overwrite=true`. 저장한 파일은 다시 읽어 내용 확인
  - 여러 페이지에 반복되는 로고·배너는 한 번만 저장하고 미리보기에서 제외
  - 긴 변 100px 미만 아이콘은 건너뜀 (min_size로 조정)
  - JPEG/PNG는 원본 그대로, JPEG2000 등은 PNG로 변환해 저장
  - 벡터로 그린 도표는 PDF 안에서 이미지가 아니라서 추출되지 않음.
    PowerPoint에서 내보낸 PDF는 그라데이션·그림자 같은 장식이 이미지로 나올 수 있음
- summarize_pdf (prompt): 업무용 요약 템플릿

## 환경변수

| 이름 | 필수 | 설명 |
|---|---|---|
| `PDF_ALLOWED_DIRS` | 예 | 읽고 쓸 수 있는 폴더 (여러 개는 macOS·Linux `:`, Windows `;`). 비어 있으면 모든 호출을 거부하고 설정 방법을 안내 |
| `PDF_MCP_CACHE_DIR` | 아니오 | list_pdf 색인 위치 (기본: 위의 OS별 사용자 캐시 폴더) |
| `OCR_BACKEND`, `TESSERACT_CMD` | 아니오 | 아래 OCR 절 참고 |

## 제한

- PDF_ALLOWED_DIRS 밖의 경로는 거부합니다. 설정하지 않으면 (예전처럼 홈 폴더 전체를 여는 대신) 아무 파일도 읽지 않습니다.
- 열기 암호가 걸린 PDF는 열지 않습니다 (권한 제한만 있는 PDF는 읽음).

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

## 변경 내역

- 1.5.0 (2026-12-06)
  - `PDF_ALLOWED_DIRS`가 없거나 비어 있으면 홈 폴더 전체 대신 접근을 거부 (위 등록 명령은 이미 설정함)
  - list_pdf 색인을 서버 폴더의 `.cache/` 대신 사용자 캐시 폴더로 옮김 (폴더 권한 700, 파일 600).
    예전 `.cache/pdf_index.json`은 더 이상 쓰지 않으므로 지워도 됩니다 (첫 list_pdf 때 새 위치에서 다시 분석).
    `.gitignore`에 `.cache/`, `.venv/`, `__pycache__/` 추가
  - extract_pdf_images: `overwrite` 매개변수 추가 (기본 false = 기존 파일 보존, 새 이름으로 저장),
    save_dir가 파일이거나 만들 수 없을 때 오류 문장으로 안내
