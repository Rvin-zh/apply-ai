from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import HRFlowable, Image as RLImage, Paragraph, SimpleDocTemplate, Spacer

FONT_FILES = {
    "Arial": "/System/Library/Fonts/Supplemental/Arial.ttf",
    "Arial-Bold": "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "Arial-Italic": "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
}


@dataclass
class PDFVerificationResult:
    page_count: int
    ligature_counts: dict[str, int]
    is_valid: bool


def register_ligature_safe_fonts() -> str:
    """Register Arial TTFs when available so GSUB ligatures never corrupt ti/fi/ft/ff."""
    if all(Path(p).exists() for p in FONT_FILES.values()):
        for name, path in FONT_FILES.items():
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, path))
        return "Arial"
    return "Helvetica"


def _build_document_pdf_once(
    doc_dict: dict,
    out_pdf: Path,
    pagesize,
    logo_path: str | None,
    compact: bool = False,
) -> PDFVerificationResult:
    base_font = register_ligature_safe_fonts()
    bold_font = f"{base_font}-Bold"
    meta = doc_dict.get("metadata", {})
    sections = doc_dict.get("sections", {})
    section_order = doc_dict.get("section_order", list(sections.keys()))

    lr_margin = (15 if compact else 18) * mm
    tb_margin = (12 if compact else 15) * mm
    pdf = SimpleDocTemplate(
        str(out_pdf),
        pagesize=pagesize,
        leftMargin=lr_margin,
        rightMargin=lr_margin,
        topMargin=tb_margin,
        bottomMargin=tb_margin,
        title=meta.get("title", "Application Document"),
        author=meta.get("name", "Applicant"),
    )

    ink = colors.HexColor("#18181B")
    muted = colors.HexColor("#52525B")
    accent = colors.HexColor("#1E3A5F")

    body_fs = 8.9 if compact else 9.4
    body_lead = 11.4 if compact else 12.6
    s_name = ParagraphStyle("Name", fontName=bold_font, fontSize=13.5 if compact else 14, leading=16.5, textColor=ink, spaceAfter=2)
    s_contact = ParagraphStyle("Contact", fontName=base_font, fontSize=8.5 if compact else 9, leading=11.5, textColor=muted, spaceAfter=5)
    s_title = ParagraphStyle("Title", fontName=bold_font, fontSize=10.5 if compact else 11, leading=13.5, textColor=accent, spaceBefore=3, spaceAfter=5)
    s_sec = ParagraphStyle("SecHead", fontName=bold_font, fontSize=9.5 if compact else 10, leading=12.5, textColor=accent, spaceBefore=5 if compact else 7, spaceAfter=2.5, keepWithNext=True)
    s_body = ParagraphStyle("Body", fontName=base_font, fontSize=body_fs, leading=body_lead, textColor=ink, spaceAfter=3.2 if compact else 4.5)

    story: list = []
    if logo_path and Path(logo_path).exists():
        story.append(RLImage(logo_path, width=18 * mm, height=18 * mm))
        story.append(Spacer(1, 4))

    if meta.get("letterhead"):
        story.append(Paragraph(escape(meta["letterhead"]), s_contact))
    if meta.get("name"):
        story.append(Paragraph(escape(meta["name"]), s_name))
    if meta.get("contact"):
        story.append(Paragraph(escape(meta["contact"]), s_contact))
    story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#D4D4D8"), spaceAfter=6 if compact else 8))

    if meta.get("title"):
        story.append(Paragraph(escape(meta["title"]), s_title))
    if meta.get("recipient"):
        story.append(Paragraph(escape(meta["recipient"]), s_contact))
    if meta.get("salutation"):
        story.append(Paragraph(escape(meta["salutation"]), s_body))

    section_titles: dict[str, str] = doc_dict.get("section_titles", {})
    is_bulleted = bool(section_titles)
    for sec in section_order:
        items = sections.get(sec, [])
        if not items:
            continue
        if sec in section_titles:
            story.append(Paragraph(escape(section_titles[sec]), s_sec))
        if is_bulleted:
            for item in items:
                clean_item = item.lstrip("•·▪▸►-* ").strip()
                if clean_item:
                    story.append(Paragraph(f"• {escape(clean_item)}", s_body))
        else:
            story.append(Paragraph(escape(" ".join(items)), s_body))

    if meta.get("signoff"):
        story.append(Spacer(1, 4))
        story.append(Paragraph(escape(meta["signoff"]), s_body))
    if meta.get("signature"):
        story.append(Paragraph(f"<b>{escape(meta['signature'])}</b>", s_body))

    pdf.build(story)
    return verify_pdf_ligatures(out_pdf)


def render_document_pdf(
    doc_dict: dict,
    out_pdf: Path,
    page_size_name: str = "a4",
    logo_path: str | None = None,
    target_pages: int = 1,
) -> PDFVerificationResult:
    """Render a doc_editor JSON dict into a ligature-safe PDF, auto-compacting if a 1-page document overflows."""
    pagesize = letter if page_size_name.lower() == "letter" else A4
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    res = _build_document_pdf_once(doc_dict, out_pdf, pagesize, logo_path, compact=False)
    if target_pages == 1 and res.page_count > 1:
        res = _build_document_pdf_once(doc_dict, out_pdf, pagesize, logo_path, compact=True)
    return res


def _bold_prefix(text: str) -> str:
    """Bold 'Project Name — ...' or 'Label: ...' prefixes cleanly."""
    for sep in (" — ", " - ", ": "):
        if sep in text:
            head, tail = text.split(sep, 1)
            if len(head) <= 45:
                return f"<b>{escape(head)}</b>{escape(sep)}{escape(tail)}"
    return escape(text)


def _build_academic_cv_once(
    cv_data: dict,
    out_pdf: Path,
    pagesize,
    compact: bool = False,
) -> PDFVerificationResult:
    base_font = register_ligature_safe_fonts()
    bold_font = f"{base_font}-Bold"
    italic_font = f"{base_font}-Italic"
    if italic_font not in pdfmetrics.getRegisteredFontNames():
        italic_font = base_font

    lr_margin = (12 if compact else 15) * mm
    tb_margin = (10 if compact else 13) * mm
    pdf = SimpleDocTemplate(
        str(out_pdf),
        pagesize=pagesize,
        leftMargin=lr_margin,
        rightMargin=lr_margin,
        topMargin=tb_margin,
        bottomMargin=tb_margin,
        title=f"{cv_data.get('name', 'Applicant')} - Curriculum Vitae",
        author=cv_data.get("name", "Applicant"),
    )

    ink = colors.HexColor("#18181B")
    muted = colors.HexColor("#4B5563")
    accent = colors.HexColor("#1E3A5F")
    rule_color = colors.HexColor("#CBD5E1")

    s_name = ParagraphStyle("CVName", fontName=bold_font, fontSize=14.0 if compact else 14.8, leading=16.0 if compact else 17.2, textColor=ink, spaceAfter=1.2)
    s_contact = ParagraphStyle("CVContact", fontName=base_font, fontSize=8.2 if compact else 8.7, leading=10.2 if compact else 11.2, textColor=muted, spaceAfter=2.5 if compact else 3.5)
    s_section = ParagraphStyle("CVSection", fontName=bold_font, fontSize=9.0 if compact else 9.6, leading=10.8 if compact else 11.8, textColor=accent, spaceBefore=3.5 if compact else 5.0, spaceAfter=1.2 if compact else 1.8, keepWithNext=True)
    s_entry_title = ParagraphStyle("CVEntryTitle", fontName=bold_font, fontSize=8.6 if compact else 9.2, leading=10.4 if compact else 11.5, textColor=ink, spaceBefore=1.4 if compact else 2.0, spaceAfter=0.4, keepWithNext=True)
    s_entry_sub = ParagraphStyle("CVEntrySub", fontName=italic_font, fontSize=8.0 if compact else 8.5, leading=9.8 if compact else 10.8, textColor=muted, spaceAfter=1.0 if compact else 1.6, keepWithNext=True)
    s_bullet = ParagraphStyle("CVBullet", fontName=base_font, fontSize=8.3 if compact else 9.0, leading=10.3 if compact else 11.4, textColor=ink, leftIndent=8, firstLineIndent=-8, spaceAfter=1.0 if compact else 1.5)

    story: list = [
        Paragraph(escape(cv_data.get("name", "Applicant")), s_name),
        Paragraph(escape(cv_data.get("contact", "")), s_contact),
    ]

    for sec in cv_data.get("sections", []):
        title = sec.get("title", "")
        entries = sec.get("entries", [])
        if not title or not entries:
            continue
        story.append(Paragraph(escape(title), s_section))
        story.append(HRFlowable(width="100%", thickness=0.5, color=rule_color, spaceBefore=0, spaceAfter=1.4 if compact else 2.0))
        for entry in entries:
            if entry.get("heading"):
                story.append(Paragraph(escape(entry["heading"]), s_entry_title))
            if entry.get("subheading"):
                story.append(Paragraph(escape(entry["subheading"]), s_entry_sub))
            for b in entry.get("bullets", []):
                clean_b = b.lstrip("•·▪▸►-* ").strip()
                if clean_b:
                    story.append(Paragraph(f"•  {_bold_prefix(clean_b)}", s_bullet))

    pdf.build(story)
    return verify_pdf_ligatures(out_pdf)


def render_academic_cv_pdf(
    cv_data: dict,
    out_pdf: Path,
    page_size_name: str = "a4",
    target_pages: int = 1,
) -> PDFVerificationResult:
    """Render a FullAcademicCV dict with render_pdfs.py typography and auto-compact if 1-page layout overflows."""
    pagesize = letter if page_size_name.lower() == "letter" else A4
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    res = _build_academic_cv_once(cv_data, out_pdf, pagesize, compact=False)
    if target_pages == 1 and res.page_count > 1:
        res = _build_academic_cv_once(cv_data, out_pdf, pagesize, compact=True)
    return res


def verify_pdf_ligatures(pdf_path: Path) -> PDFVerificationResult:
    """Verify page count and intact ti, fi, ft, ff substrings using pypdf.PdfReader."""
    reader = PdfReader(str(pdf_path))
    full_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    counts = {sub: full_text.count(sub) for sub in ("ti", "fi", "ft", "ff")}
    return PDFVerificationResult(
        page_count=len(reader.pages),
        ligature_counts=counts,
        is_valid=len(reader.pages) >= 1 and len(full_text.strip()) > 0,
    )
