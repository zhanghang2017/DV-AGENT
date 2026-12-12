"""Structured multi-format document reader and generator (PDF, DOCX, XLSX, PPTX)."""
import io
import os
from pathlib import Path

from .errors import AppError

SUPPORTED_DOC_FORMATS = {"pdf", "docx", "xlsx", "pptx"}
MAX_DOC_BYTES = 50 * 1024 * 1024


def _require_int_arg(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AppError(f"{name} 必须为整数", "INVALID_ARGUMENT")
    return value


def _require_module(module_name: str, package_hint: str):
    try:
        return __import__(module_name)
    except ImportError as error:
        raise AppError(f"缺少文档处理依赖 {package_hint}，请先运行安装", "MISSING_DEPENDENCY") from error


def read_document(
    file_path: str,
    *,
    page_start: int = 1,
    max_pages: int = 20,
    sheet: str | None = None,
    max_rows: int = 200,
) -> dict:
    path = Path(file_path)
    if not path.is_file():
        raise AppError(f"文档不存在：{file_path}", "FILE_NOT_FOUND")
    if path.stat().st_size > MAX_DOC_BYTES:
        raise AppError("文档超过 50 MiB 读取上限", "INVALID_ARGUMENT")
    ext = path.suffix.lower().lstrip(".")
    if ext not in SUPPORTED_DOC_FORMATS:
        raise AppError(f"不支持的文档格式 .{ext}，仅支持 pdf、docx、xlsx、pptx", "INVALID_ARGUMENT")
    page_start_i = _require_int_arg(page_start, "pageStart")
    max_pages_i = _require_int_arg(max_pages, "maxPages")
    max_rows_i = _require_int_arg(max_rows, "maxRows")

    if ext == "pdf":
        pypdf = _require_module("pypdf", "pypdf")
        reader = pypdf.PdfReader(str(path))
        total = len(reader.pages)
        start_idx = max(0, page_start_i - 1)
        end_idx = min(total, start_idx + max(1, min(50, max_pages_i)))
        pages = []
        for idx in range(start_idx, end_idx):
            text = (reader.pages[idx].extract_text() or "").strip()
            pages.append({"page": idx + 1, "text": text})
        return {"format": "pdf", "totalPages": total, "pageStart": start_idx + 1, "pages": pages}

    if ext == "docx":
        docx = _require_module("docx", "python-docx")
        document = docx.Document(str(path))
        paragraphs = [p.text.strip() for p in document.paragraphs if p.text and p.text.strip()]
        tables = []
        for table in document.tables[:20]:
            rows = [[cell.text.strip() for cell in row.cells] for row in table.rows[:100]]
            tables.append(rows)
        return {"format": "docx", "paragraphCount": len(paragraphs), "paragraphs": paragraphs[:300], "tables": tables}

    if ext == "xlsx":
        openpyxl = _require_module("openpyxl", "openpyxl")
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        try:
            names = list(wb.sheetnames)
            target_name = sheet if sheet and sheet in names else (names[0] if names else None)
            if not target_name:
                return {"format": "xlsx", "sheets": [], "activeSheet": None, "rows": []}
            ws = wb[target_name]
            limit = max(1, min(500, max_rows_i))
            rows = []
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx >= limit:
                    break
                rows.append(["" if cell is None else str(cell) for cell in row])
            return {"format": "xlsx", "sheets": names, "activeSheet": target_name, "rowCount": len(rows), "rows": rows}
        finally:
            wb.close()

    pptx = _require_module("pptx", "python-pptx")
    prs = pptx.Presentation(str(path))
    total_slides = len(prs.slides)
    start_idx = max(0, page_start_i - 1)
    end_idx = min(total_slides, start_idx + max(1, min(50, max_pages_i)))
    slides = []
    for idx in range(start_idx, end_idx):
        slide = prs.slides[idx]
        title_text = ""
        texts = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    if slide.shapes.title == shape and not title_text:
                        title_text = txt
                    else:
                        texts.append(txt)
        notes = ""
        if getattr(slide, "has_notes_slide", False) and slide.notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
        slides.append({"slide": idx + 1, "title": title_text, "texts": texts, "notes": notes})
    return {"format": "pptx", "totalSlides": total_slides, "slideStart": start_idx + 1, "slides": slides}


def _register_pdf_font() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    for font_name, candidate in (
        ("DVYaHei", r"C:\Windows\Fonts\msyh.ttc"),
        ("DVSimSun", r"C:\Windows\Fonts\simsun.ttc"),
        ("DVSimHei", r"C:\Windows\Fonts\simhei.ttf"),
    ):
        if os.path.exists(candidate):
            try:
                if font_name not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont(font_name, candidate))
                return font_name
            except Exception:
                continue
    return "Helvetica"


def write_document_bytes(fmt: str, spec: dict) -> bytes:
    ext = fmt.lower().lstrip(".")
    if ext not in SUPPORTED_DOC_FORMATS:
        raise AppError(f"不支持生成 .{ext} 格式，仅支持 pdf、docx、xlsx、pptx", "INVALID_ARGUMENT")
    if not isinstance(spec, dict):
        raise AppError("doc_write 的 content 参数必须为结构化对象", "INVALID_ARGUMENT")

    buf = io.BytesIO()
    if ext == "docx":
        docx = _require_module("docx", "python-docx")
        document = docx.Document()
        if isinstance(spec.get("title"), str) and spec["title"].strip():
            document.add_heading(spec["title"].strip(), level=0)
        for sec in spec.get("sections") or []:
            if not isinstance(sec, dict):
                continue
            if isinstance(sec.get("heading"), str) and sec["heading"].strip():
                document.add_heading(sec["heading"].strip(), level=1)
            for para in sec.get("paragraphs") or []:
                if isinstance(para, str):
                    document.add_paragraph(para)
            table_rows = sec.get("table") or []
            if isinstance(table_rows, list) and table_rows and isinstance(table_rows[0], list) and table_rows[0]:
                cols = max(len(r) for r in table_rows if isinstance(r, list))
                table = document.add_table(rows=len(table_rows), cols=cols)
                for r_idx, row in enumerate(table_rows):
                    for c_idx in range(cols):
                        val = row[c_idx] if isinstance(row, list) and c_idx < len(row) else ""
                        table.cell(r_idx, c_idx).text = "" if val is None else str(val)
        for para in spec.get("paragraphs") or []:
            if isinstance(para, str):
                document.add_paragraph(para)
        document.save(buf)
        return buf.getvalue()

    if ext == "xlsx":
        openpyxl = _require_module("openpyxl", "openpyxl")
        wb = openpyxl.Workbook()
        sheets = spec.get("sheets")
        if isinstance(sheets, list) and sheets:
            first = wb.active
            for idx, item in enumerate(sheets):
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or f"Sheet{idx + 1}")[:31]
                ws = first if idx == 0 else wb.create_sheet(title=name)
                if idx == 0:
                    ws.title = name
                for row in item.get("rows") or []:
                    if isinstance(row, list):
                        ws.append(row)
        else:
            ws = wb.active
            for row in spec.get("rows") or []:
                if isinstance(row, list):
                    ws.append(row)
        wb.save(buf)
        return buf.getvalue()

    if ext == "pptx":
        pptx = _require_module("pptx", "python-pptx")
        prs = pptx.Presentation()
        slides = spec.get("slides") or []
        for idx, item in enumerate(slides):
            if not isinstance(item, dict):
                continue
            layout = prs.slide_layouts[0 if idx == 0 and not item.get("bullets") else 1]
            slide = prs.slides.add_slide(layout)
            if slide.shapes.title and isinstance(item.get("title"), str):
                slide.shapes.title.text = item["title"]
            raw_bullets = item.get("bullets")
            bullets = raw_bullets if isinstance(raw_bullets, list) else ([raw_bullets] if isinstance(raw_bullets, str) and raw_bullets.strip() else [])
            if bullets and len(slide.placeholders) > 1:
                tf = slide.placeholders[1].text_frame
                tf.clear()
                for b_idx, bullet in enumerate(bullets):
                    p = tf.paragraphs[0] if b_idx == 0 else tf.add_paragraph()
                    p.text = str(bullet)
            if isinstance(item.get("notes"), str) and item["notes"].strip():
                slide.notes_slide.notes_text_frame.text = item["notes"].strip()
        prs.save(buf)
        return buf.getvalue()

    _require_module("reportlab", "reportlab")
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    font_name = _register_pdf_font()
    title_style = ParagraphStyle("DVTitle", fontName=font_name, fontSize=16, leading=22, spaceAfter=12)
    h1_style = ParagraphStyle("DVH1", fontName=font_name, fontSize=13, leading=18, spaceBefore=8, spaceAfter=6)
    body_style = ParagraphStyle("DVBody", fontName=font_name, fontSize=10.5, leading=16, spaceAfter=6)

    def _esc(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    story = []
    if isinstance(spec.get("title"), str) and spec["title"].strip():
        story.append(Paragraph(_esc(spec["title"].strip()), title_style))
    for sec in spec.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        if isinstance(sec.get("heading"), str) and sec["heading"].strip():
            story.append(Paragraph(_esc(sec["heading"].strip()), h1_style))
        for para in sec.get("paragraphs") or []:
            if isinstance(para, str) and para.strip():
                story.append(Paragraph(_esc(para), body_style))
    for para in spec.get("paragraphs") or []:
        if isinstance(para, str) and para.strip():
            story.append(Paragraph(_esc(para), body_style))
    if not story:
        story.append(Spacer(1, 12))
    SimpleDocTemplate(buf, pagesize=A4).build(story)
    return buf.getvalue()
