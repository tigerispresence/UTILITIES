# Word(docx) MCP 서버 (macOS · Windows · Linux)

## 설치

    cd /path/to/UTILITIES/docx-mcp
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

    claude mcp add docx -s user -e DOCX_ALLOWED_DIRS=/Users/<you>/Downloads -- \
      /path/to/UTILITIES/docx-mcp/.venv/bin/python \
      /path/to/UTILITIES/docx-mcp/docx_mcp_server.py

Claude 앱 (claude_desktop_config.json 의 "mcpServers"):

    "docx": {
      "command": "/path/to/UTILITIES/docx-mcp/.venv/bin/python",
      "args": ["/path/to/UTILITIES/docx-mcp/docx_mcp_server.py"],
      "env": {"DOCX_ALLOWED_DIRS": "/Users/<you>/Downloads"}
    }

Claude 앱은 완전히 종료(Cmd+Q) 후 재실행해야 반영됩니다.

Windows:
- 설정 파일 위치: `%APPDATA%\Claude\claude_desktop_config.json`
- JSON 안의 경로는 `\\`로 적습니다: `"C:\\Users\\me\\Downloads"`
- 허용 폴더 여러 개는 Windows에서 `;`, macOS·Linux에서 `:`로 구분합니다.

## 도구

지원 형식: .docx · .docm · .dotx · .dotm. 옛 바이너리 .doc는 읽지 못합니다 → Word·LibreOffice에서 .docx로 저장.
docx 내부 XML을 직접 읽어서 Word 없이 동작합니다 (설치하는 패키지는 mcp·pillow·OCR 엔진뿐).

- list_docx: 폴더의 Word 문서 목록 + 제목·쪽수·글자 수·첫 제목·표/댓글/변경 내용 수.
  내용이 같은 사본은 "내용 동일", 많이 겹치는 파일은 "유사 (n%)" 표시. 20초 동안 분석한 만큼 보여주고 다시 부르면 이어서
- docx_outline: 구조만 — 문서 정보(제목·작성자·수정일·쪽수), 제목(Heading) 목차와 절마다 블록 번호·쪽·분량,
  표 목록(행×열·첫 행), 그림·댓글·변경 내용·각주 수, 머리글/바닥글
- read_docx: 본문을 마크다운으로 — 제목 `#`(문서의 자동 번호 1.1. 포함), 목록 번호·글머리표, 표 `| |`(병합 셀 〃),
  그림 `[그림n: 대체 텍스트]`, 글상자, 수식, 각주 `[^n]`(끝에 내용), 댓글 `[댓글n]`(끝에 작성자·내용·대상 글)
  - section="3.2" / 제목 글(일부) → 그 절만, blocks="120-180" → 블록 범위만
  - tracked="final"(변경 반영본, 기본) · "original"(변경 전) · "markup"(`{+삽입+}` `[-삭제-]`)
  - 숨긴 글자는 뺍니다. 응답 최대 max_chars=30000자, 넘으면 이어 읽을 blocks를 알려줌
- search_docx: 파일 또는 폴더 전체에서 본문·표·각주·댓글·머리글 검색 → 블록 번호와 속한 절 제목 (사본은 건너뜀).
  4글자 이하 영문 검색어는 단어 단위로만 일치
- docx_review: 검토 내용만 — 댓글(작성자·날짜·대상 글·답글·해결 여부), 변경 내용(Track Changes: 삽입·삭제·이동, 작성자별 건수)
- diff_docx: 두 버전 비교 → 문단·표 행 단위로 추가·삭제·변경, 바뀐 문단은 단어 단위 `[-이전-]{+이후+}`, 절 제목별로 묶음
- ocr_docx: 문서에 붙여 넣은 그림(스크린샷·스캔) 속 글자 OCR (blocks=로 범위 지정 가능)
- summarize_document (prompt): 목차 → 필요한 절 → 검토 내용 순서로 요약하는 템플릿

## 토큰 절약 요령

1. docx_outline으로 목차를 보고 read_docx(section=...)로 필요한 절만
2. 검토 의견만 필요하면 docx_review (본문을 읽지 않음)
3. 버전이 여러 개면 list_docx의 "유사" 표시를 보고 diff_docx
4. 어디 있는지 모르면 search_docx → 알려준 블록 근처만 read_docx(blocks=...)

## 제한

- DOCX_ALLOWED_DIRS 밖의 경로는 거부합니다. 파일 크기 100MB까지.
- DOCX_ALLOWED_DIRS를 설정하지 않거나 비워 두면 모든 도구가 "DOCX_ALLOWED_DIRS 환경변수가 설정되지 않아 파일을 열 수 없습니다"라고
  답하고 아무 파일도 열지 않습니다 (홈 폴더 전체를 여는 일이 없도록). 여러 폴더는 OS 경로 구분자(macOS·Linux `:`, Windows `;`)로 잇습니다.
- 폴더 안의 링크(심볼릭 링크)가 허용 범위 밖 파일을 가리키면 list_docx·search_docx는 그 파일을 열지 않고 건너뛴 개수만 알려줍니다.
- 암호·DRM(사내 보안)이 걸린 파일은 열지 못하고 그 사실을 알려줍니다.
- 쪽 번호(p.N)는 Word가 마지막으로 저장할 때 기록한 쪽 나눔으로 셉니다. 그 기록이 없는 문서(다른 프로그램이 만든 파일)는
  쪽 대신 블록 번호만 보여줍니다.
- 자동 번호는 문서의 번호 정의로 다시 계산합니다. 복잡한 번호(목록 사이 이어 매기기, 필드로 만든 번호)는 Word 화면과 다를 수 있습니다.
- 표 안의 표는 4단계까지 펼치고 더 깊으면 글자만 이어 붙입니다. 차트·SmartArt는 `[차트]`·`[SmartArt]` 표시만.
- 필드 결과(목차·상호 참조·날짜 필드)는 문서에 저장된 마지막 결과 글자를 보여줍니다.
- 검증: Apache POI 테스트 문서 137개(손상·퍼징·암호 파일 포함 — 정상 120개 읽음, 나머지는 이유를 알려주고 거부, 오류 0)와
  직접 만든 한국어 문서(제목 번호·목록·병합 표·댓글·변경 내용·숨긴 글자·그림 OCR·머리글), 실제 업무 문서 65개(오류 0).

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
