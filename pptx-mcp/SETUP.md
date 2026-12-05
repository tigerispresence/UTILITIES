# PPTX MCP 서버 (macOS)

## 설치

Homebrew python은 시스템 전역 pip 설치를 막으므로 프로젝트 안 가상환경을 씁니다.

    cd /path/to/UTILITIES/pptx-mcp
    /opt/homebrew/bin/python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt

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

## 도구

- list_pptx: 폴더의 PPTX 목록 + 슬라이드 수 · 첫 제목.
  내용이 같은 사본은 "내용 동일", 많이 겹치는 파일은 "유사 (n%)"로 표시
- pptx_outline: 슬라이드 번호와 제목 (노트 있는 슬라이드는 [노트])
- read_pptx: 슬라이드 본문 추출. slides="2,5,7" / "3-6" 으로 필요한 장만.
  응답 최대 max_chars=30000자 — 넘으면 슬라이드 단위로 멈추고 이어 읽을 slides를 알려줌.
  노트는 기본 제외 (include_notes=True 로 포함).
  그림 속 글자는 기본 제외 — 결과 끝에 그림 있는 슬라이드 번호를 알려줌 (ocr=True 로 제자리에 포함)
- ocr_pptx: 그림(스크린샷·붙여넣은 표/도표·스캔) 속 글자만 OCR (한국어·영어, macOS Vision)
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

## 보안 메모

- PPTX_ALLOWED_DIRS 밖의 경로는 서버가 거부합니다. 범위를 넓히지 마세요.
- stdio 방식이라 서버는 이 PC에서만 돌고, 파일 내용은 PC를 벗어나지 않습니다.
- DRM이 걸린 파일은 열리지 않고 그 사실을 알려주는 메시지가 나옵니다.
