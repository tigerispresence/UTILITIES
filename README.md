# UTILITIES

## MCP 서버

로컬 문서를 AI(Claude 등)가 적은 토큰으로 읽도록 하는 stdio MCP 서버. 파일은 PC 밖으로 나가지 않고,
`*_ALLOWED_DIRS` 로 지정한 폴더 밖은 거부한다. macOS · Windows · Linux, Python 3.11 이상.
OCR(한국어·영어)은 OS에 맞는 엔진을 자동으로 고른다: macOS Vision / Windows OCR / RapidOCR / Tesseract.

| 폴더 | 도구 |
|---|---|
| [pptx-mcp](pptx-mcp/) | `list_pptx` · `pptx_outline` · `read_pptx` · `ocr_pptx` · `pptx_notes` · `search_pptx` · `diff_pptx` |
| [pdf-mcp](pdf-mcp/) | `list_pdf` · `pdf_outline` · `read_pdf` · `ocr_pdf` · `search_pdf` · `diff_pdf` · `extract_pdf_images` |
| [docx-mcp](docx-mcp/) | `list_docx` · `docx_outline` · `read_docx` · `search_docx` · `docx_review` · `diff_docx` · `ocr_docx` |
| [excel-mcp](excel-mcp/) | `list_excel` · `excel_outline` · `read_sheet` · `sheet_stats` · `query_sheet` · `search_excel` · `diff_excel` · `ocr_excel` |
| [visio-mcp](visio-mcp/) | `list_visio` · `visio_outline` · `read_visio` · `search_visio` · `diff_visio` · `ocr_visio` · 만들기: `create_visio_schematic`(RTL·VHDL·넷리스트 → 회로도) · `pptx_to_visio` · `preview_visio` |

설치와 등록 방법은 각 폴더의 `SETUP.md` 참고.

## 브라우저 도구

| 폴더 | 내용 |
|---|---|
| [visio-viewer](visio-viewer/) | `.vsdx` 다이어그램을 브라우저에서 보는 단일 HTML 파일 (설치·업로드 없음) |

## Claude Code 스킬

| 폴더 | 내용 |
|---|---|
| [rtl-netlist-analyzer](skills/rtl-netlist-analyzer/) | Verilog·SystemVerilog·VHDL RTL·게이트 넷리스트(+Liberty, SDC)의 구조적 타이밍 분석: 클록 트리와 skew, 데이터패스 깊이, SDC 제약이 걸리는 경로, CDC·동기화기·리셋 검사, 회로도 JSON 내보내기. 순수 Python, EDA 툴 불필요. 설치는 `INSTALL.md` 참고 |
