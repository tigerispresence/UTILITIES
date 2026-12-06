# Excel MCP 서버 (macOS · Windows · Linux)

## 설치

    cd /path/to/UTILITIES/excel-mcp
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

    claude mcp add excel -s user -e EXCEL_ALLOWED_DIRS=/Users/<you>/Downloads -- \
      /path/to/UTILITIES/excel-mcp/.venv/bin/python \
      /path/to/UTILITIES/excel-mcp/excel_mcp_server.py

Claude 앱 (claude_desktop_config.json 의 "mcpServers"):

    "excel": {
      "command": "/path/to/UTILITIES/excel-mcp/.venv/bin/python",
      "args": ["/path/to/UTILITIES/excel-mcp/excel_mcp_server.py"],
      "env": {"EXCEL_ALLOWED_DIRS": "/Users/<you>/Downloads"}
    }

Claude 앱은 완전히 종료(Cmd+Q) 후 재실행해야 반영됩니다.

Windows:
- 설정 파일 위치: `%APPDATA%\Claude\claude_desktop_config.json`
- JSON 안의 경로는 `\\`로 적습니다: `"C:\\Users\\me\\Downloads"`
- 허용 폴더 여러 개는 Windows에서 `;`, macOS·Linux에서 `:`로 구분합니다.

## 도구

지원 형식: .xlsx · .xlsm · .xls(값만) · .csv · .tsv (한국어 Excel이 저장한 cp949 CSV 포함)

- list_excel: 폴더의 스프레드시트 목록 + 시트별 행×열. 내용이 같은 사본은 "내용 동일",
  많이 겹치는 파일은 "유사 (n%)" 표시. 20초 동안 분석한 만큼 보여주고 다시 부르면 이어서
- excel_outline: 구조만 — 시트별 값 범위, 추정 머리글 행, 숨김 시트, 수식 수(계산값 없는 수식 경고),
  표(Table)·필터·틀 고정·병합 셀, 그림 수, 차트(종류·제목·계열 범위), 이름 정의
- read_sheet: 값을 탭 구분 표로 (각 줄 앞에 실제 행 번호, 빈 행·열 제외).
  range="B2:F100" / "A:C" / "5:20", 응답 한도(max_chars=30000, max_rows=300)에서 멈추면 start_row로 이어 읽기.
  formulas=True면 수식 셀을 =SUM(...)으로
- sheet_stats: 행을 읽지 않고 열마다 요약 — 채움 수, 값 종류, 숫자 최소·최대·평균·합계, 날짜 범위,
  자주 나오는 값. 머리글 행은 자동 추정(맨 위 제목 줄 건너뜀), header_row=로 지정 가능
- query_sheet: 조건에 맞는 행·열만. where="부서=DFT; 금액>=1000", "상태~진행", "날짜>=2026-01-01",
  columns="이름,금액". 연산자 = != > < >= <= ~(포함) !~(포함 안 함). 열은 머리글 이름(일부만 써도 됨) 또는 문자
- search_excel: 파일 또는 폴더 전체에서 문구 검색 → 일치하는 행마다 한 줄 (사본 파일은 건너뜀).
  4글자 이하 영문 검색어는 단어 단위로만 일치
- diff_excel: 두 버전 비교 → 시트 추가·삭제, 행 추가·삭제, 바뀐 셀("이전" → "이후"). 행이 끼워져도 맞춰서 비교
- ocr_excel: 시트에 붙여 넣은 그림(스크린샷·스캔) 속 글자 OCR (xlsx만)
- summarize_workbook (prompt): 업무용 요약 템플릿

## 토큰 절약 요령

1. excel_outline으로 구조를 보고, 큰 시트는 read_sheet 대신 sheet_stats → query_sheet
2. 버전이 여러 개면 list_excel의 "유사" 표시를 보고 diff_excel
3. 어디 있는지 모르면 search_excel → 그 행 근처만 read_sheet(range=...)

실측 (2026-12-05, 실제 업무 파일 기준):
- 8열·62행 포트폴리오 시트 버전 비교: diff_excel 1,495자로 바뀐 7행만
- 2,290행 단어장(.xls): sheet_stats 749자로 열 4개 요약

## 제한

- EXCEL_ALLOWED_DIRS 밖의 경로는 거부합니다. 파일 크기 100MB까지.
- EXCEL_ALLOWED_DIRS를 설정하지 않았거나 비워 두면 어떤 파일도 읽지 않고, 설정 방법을 안내하는 메시지만 돌려줍니다
  (예전에는 홈 폴더 전체를 허용했습니다). 여러 폴더는 macOS·Linux에서 `:`, Windows에서 `;`로 구분합니다.
- 폴더를 훑는 도구(list_excel, search_excel)는 항목마다 실제 경로(심볼릭 링크 해석)를 확인해,
  허용 폴더 밖을 가리키는 링크는 목록·검색에서 뺍니다.
- CSV·TSV 칸은 파일에 적힌 글자 그대로 보여줍니다 (007, 01012345678, 19자리 번호 유지).
  숫자 조건(query_sheet)과 합계·최소·최대(sheet_stats)는 계산할 때만 숫자로 바꿉니다.
- 암호·DRM(사내 보안)이 걸린 파일은 열지 못하고 그 사실을 알려줍니다.
- 수식 결과는 파일에 저장된 계산값을 보여줍니다. 다른 프로그램이 만들고 Excel에서 한 번도 저장하지 않은
  파일은 계산값이 없을 수 있습니다 (excel_outline이 경고, formulas=True로 수식은 볼 수 있음).
- 숫자는 표시 형식 없이 원래 값으로 나옵니다 (15% → 0.15, 통화 기호 없음).
- .xls는 값만 읽습니다 (수식·차트·그림 없음). 30MB 넘는 xlsx는 표·병합·그림 정보 없이 값만 봅니다.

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
