# PDF MCP 서버 (macOS)

## 설치

    cd /path/to/UTILITIES/pdf-mcp
    /opt/homebrew/bin/python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt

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

## 기능

- list_pdf: 폴더의 PDF 목록 + 페이지 수 · 첫 줄. 내용이 같은 사본은 "내용 동일",
  많이 겹치는 파일은 "유사 (n%)" 표시 (30쪽 넘는 파일은 앞 30쪽 기준).
  분석 결과는 .cache/pdf_index.json 에 저장(페이지 수, 첫 줄 60자, 해시) → 새/바뀐 파일만 다시 분석.
  처음엔 20초 한도로 일부만 분석하고 다시 호출하면 이어서 함
- diff_pdf: 두 PDF의 텍스트를 줄 단위로 비교해 바뀐 줄만 (원본 vs 서명본, 버전 비교).
  문단 줄바꿈이 바뀌면 변경이 많아 보일 수 있음. 스캔 PDF는 비교 불가
- pdf_outline: 메타데이터 + 북마크 목차 (없으면 페이지별 첫 줄)
- read_pdf: 페이지 범위 텍스트 추출 (한 번에 최대 50쪽, 응답 최대 max_chars=30000자 —
  넘으면 페이지 단위로 멈추고 이어 읽을 start를 알려줌).
  텍스트 레이어가 없는 페이지는 자동으로 OCR (한 번에 최대 20쪽, 제목에 "(OCR)" 표시)
- ocr_pdf: 텍스트 레이어를 무시하고 강제 OCR (한 번에 최대 20쪽).
  텍스트가 깨져 나오거나 그림 속 글자를 읽어야 할 때
- search_pdf(query, path): 파일 또는 폴더 전체 검색 → 페이지당 한 줄. 사본 파일은 건너뜀.
  4글자 이하 영문 검색어(DFT, SSN…)는 단어 단위로만 일치. 텍스트 레이어만 검색 (스캔 PDF 제외).
  폴더 첫 검색은 40초 한도 — 다시 호출하면 이어서 (읽은 텍스트는 서버가 떠 있는 동안 메모리에만 보관)
- extract_pdf_images: PDF 속 그림을 파일로 저장 + 앞의 6개를 AI에게 이미지로 보여줌
  - 기본 저장 위치: ~/Downloads/pdf_images/<PDF 파일명>/ (save_dir로 변경, 허용 범위 안만 가능)
  - 여러 페이지에 반복되는 로고·배너는 한 번만 저장하고 미리보기에서 제외
  - 긴 변 100px 미만 아이콘은 건너뜀 (min_size로 조정)
  - JPEG/PNG는 원본 그대로, JPEG2000 등은 PNG로 변환해 저장
  - 벡터로 그린 도표는 PDF 안에서 이미지가 아니라서 추출되지 않음.
    PowerPoint에서 내보낸 PDF는 그라데이션·그림자 같은 장식이 이미지로 나올 수 있음
- summarize_pdf (prompt): 업무용 요약 템플릿

## 제한

- PDF_ALLOWED_DIRS 밖의 경로는 거부합니다.
- 열기 암호가 걸린 PDF는 열지 않습니다 (권한 제한만 있는 PDF는 읽음).

## OCR

- macOS 내장 Vision 프레임워크 사용 (한국어 ko-KR + 영어 en-US). 모든 처리는 이 Mac 안에서만 이뤄집니다.
- 페이지당 약 0.5~2초. macOS에서 처음 OCR할 때만 인식 모델 준비로 수십 초 걸릴 수 있습니다.
- 위첨자·작은 글씨·저해상도 스캔은 오인식이 있을 수 있습니다. 중요한 숫자는 원본과 대조하세요.
- OCR 패키지가 없으면 서버는 OCR 없이 텍스트 레이어만 읽습니다.
