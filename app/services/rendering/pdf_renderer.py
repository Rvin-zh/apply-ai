from dataclasses import dataclass
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import HRFlowable, Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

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


def _draw_page_chrome(canvas, doc, footer_label: str = "") -> None:
    """Draw a deep-navy top accent stripe and subtle footer label on PDF pages."""
    canvas.saveState()
    w, h = doc.pagesize
    canvas.setFillColor(colors.HexColor("#1E3A5F"))
    canvas.rect(0, h - 3.5 * mm, w, 3.5 * mm, stroke=0, fill=1)
    canvas.setFillColor(colors.HexColor("#3B82F6"))
    canvas.rect(0, h - 4.2 * mm, w, 0.7 * mm, stroke=0, fill=1)
    if footer_label:
        font_name = register_ligature_safe_fonts()
        canvas.setFont(font_name, 7.5)
        canvas.setFillColor(colors.HexColor("#64748B"))
        canvas.drawRightString(w - doc.rightMargin, 8 * mm, footer_label)
    canvas.restoreState()


def _build_document_pdf_once(
    doc_dict: dict,
    out_pdf: Path,
    pagesize,
    logo_path: str | None,
    compact: bool = False,
) -> PDFVerificationResult:
    base_font = register_ligature_safe_fonts()
    bold_font = f"{base_font}-Bold"
    italic_font = f"{base_font}-Italic"
    if italic_font not in pdfmetrics.getRegisteredFontNames():
        italic_font = base_font
    meta = doc_dict.get("metadata", {})
    sections = doc_dict.get("sections", {})
    section_order = doc_dict.get("section_order", list(sections.keys()))

    lr_margin = (15 if compact else 18) * mm
    tb_margin = (12 if compact else 15) * mm
    avail_w = pagesize[0] - 2 * lr_margin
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

    ink = colors.HexColor("#0F172A")
    muted = colors.HexColor("#475569")
    accent = colors.HexColor("#1E3A5F")
    rule_subtle = colors.HexColor("#CBD5E1")

    body_fs = 9.0 if compact else 9.8
    body_lead = 12.0 if compact else 13.8
    s_name = ParagraphStyle("Name", fontName=bold_font, fontSize=14.5 if compact else 16.0, leading=18.5, textColor=accent, spaceAfter=1.5)
    s_date = ParagraphStyle("Date", fontName=base_font, fontSize=8.5 if compact else 9.0, leading=12, textColor=muted, alignment=TA_RIGHT)
    s_contact = ParagraphStyle("Contact", fontName=base_font, fontSize=8.3 if compact else 8.9, leading=11.5, textColor=muted, spaceAfter=4)
    s_title = ParagraphStyle("Title", fontName=bold_font, fontSize=10.5 if compact else 11.2, leading=14, textColor=ink)
    s_recipient = ParagraphStyle("Recipient", fontName=italic_font, fontSize=9.0 if compact else 9.5, leading=12.5, textColor=muted, spaceBefore=2, spaceAfter=6)
    s_sec = ParagraphStyle("SecHead", fontName=bold_font, fontSize=9.5 if compact else 10, leading=12.5, textColor=accent, spaceBefore=5 if compact else 7, spaceAfter=2.5, keepWithNext=True)
    s_body = ParagraphStyle("Body", fontName=base_font, fontSize=body_fs, leading=body_lead, textColor=ink, alignment=TA_JUSTIFY, spaceAfter=4.5 if compact else 6.0)
    s_sal = ParagraphStyle("Salutation", fontName=bold_font, fontSize=body_fs, leading=body_lead, textColor=ink, spaceAfter=4.0 if compact else 5.5)

    story: list = []
    doc_date = (meta.get("date") or date.today().strftime("%B %d, %Y")).strip()
    has_uni_letterhead = bool(meta.get("uni_name") or meta.get("letterhead"))

    if has_uni_letterhead:
        uni_title = (meta.get("uni_name") or meta.get("letterhead") or "").strip().upper()
        uni_sub_parts = [
            p
            for p in [
                meta.get("contact", ""),
                " | ".join(x for x in [meta.get("uni_address", ""), meta.get("uni_location", "")] if x),
                " | ".join(
                    x
                    for x in [
                        f"Postal Code: {meta['uni_postal_code']}" if meta.get("uni_postal_code") else "",
                        f"Tel: {meta['uni_phone']}" if meta.get("uni_phone") else "",
                        meta.get("uni_domain", ""),
                    ]
                    if x
                ),
            ]
            if p
        ]
        s_uni = ParagraphStyle("UniHead", fontName=bold_font, fontSize=11.5 if compact else 12.5, leading=15, textColor=accent, spaceAfter=2)
        s_uni_sub = ParagraphStyle("UniSub", fontName=base_font, fontSize=7.8 if compact else 8.3, leading=10.8, textColor=muted)
        right_flow = [Paragraph(escape(uni_title), s_uni)]
        for sp in uni_sub_parts:
            right_flow.append(Paragraph(escape(sp), s_uni_sub))
        if logo_path and Path(logo_path).exists():
            lh_tbl = Table(
                [[RLImage(logo_path, width=18 * mm, height=18 * mm), right_flow, Paragraph(escape(doc_date), s_date)]],
                colWidths=[22 * mm, avail_w - 22 * mm - avail_w * 0.22, avail_w * 0.22],
            )
        else:
            lh_tbl = Table(
                [[right_flow, Paragraph(escape(doc_date), s_date)]],
                colWidths=[avail_w * 0.76, avail_w * 0.24],
            )
        lh_tbl.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        story.append(lh_tbl)
    else:
        if logo_path and Path(logo_path).exists():
            story.append(RLImage(logo_path, width=18 * mm, height=18 * mm))
            story.append(Spacer(1, 4))
        if meta.get("name"):
            hdr_tbl = Table(
                [[Paragraph(escape(meta["name"]), s_name), Paragraph(escape(doc_date), s_date)]],
                colWidths=[avail_w * 0.72, avail_w * 0.28],
            )
            hdr_tbl.setStyle(
                TableStyle(
                    [
                        ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 0),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                        ("TOPPADDING", (0, 0), (-1, -1), 0),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                    ]
                )
            )
            story.append(hdr_tbl)
        if meta.get("contact"):
            story.append(Paragraph(escape(meta["contact"]), s_contact))
    story.append(HRFlowable(width="100%", thickness=1.2, color=accent, spaceAfter=5 if compact else 7))

    if meta.get("title"):
        title_box = Table(
            [[Paragraph(escape(meta["title"]), s_title)]],
            colWidths=[avail_w],
        )
        title_box.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                    ("LINEBEFORE", (0, 0), (0, -1), 2.5, accent),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.append(title_box)
        story.append(Spacer(1, 4 if compact else 6))
    if meta.get("recipient"):
        story.append(Paragraph(escape(meta["recipient"]), s_recipient))
    if meta.get("salutation"):
        story.append(Paragraph(escape(meta["salutation"]), s_sal))

    section_titles: dict[str, str] = doc_dict.get("section_titles", {})
    is_bulleted = bool(section_titles)
    closing_from_section = ""
    for sec in section_order:
        items = sections.get(sec, [])
        if not items:
            continue
        if has_uni_letterhead and sec == "closing":
            closing_from_section = " ".join(str(x) for x in items).strip()
            continue
        if sec in section_titles:
            story.append(Paragraph(escape(section_titles[sec].upper()), s_sec))
            story.append(HRFlowable(width="100%", thickness=0.6, color=rule_subtle, spaceAfter=2.5))
        if is_bulleted:
            for item in items:
                clean_item = item.lstrip("•·▪▸►-* ").strip()
                if clean_item:
                    story.append(Paragraph(f'<font color="#1E3A5F">&#9642;</font>  {escape(clean_item)}', s_body))
        else:
            story.append(Paragraph(escape(" ".join(items)), s_body))

    if meta.get("signoff"):
        story.append(Spacer(1, 5))
        story.append(Paragraph(escape(meta["signoff"]), s_sal))
    elif closing_from_section:
        story.append(Spacer(1, 5))
        story.append(Paragraph(escape(closing_from_section), s_sal))

    if meta.get("signature"):
        story.append(Spacer(1, 8))
        story.append(Paragraph(f"<b>{escape(meta['signature'])}</b>", s_sal))
        if meta.get("prof_email"):
            story.append(Paragraph(escape(meta["prof_email"]), s_contact))
    elif has_uni_letterhead and (meta.get("name") or meta.get("prof_email")):
        story.append(Spacer(1, 6 if compact else 10))
        story.append(Paragraph("______________________________", s_contact))
        if meta.get("name"):
            story.append(Paragraph(f"<b>{escape(meta['name'])}</b>", s_sal))
        if meta.get("contact"):
            story.append(Paragraph(escape(meta["contact"]), s_contact))
        if meta.get("prof_email"):
            story.append(Paragraph(escape(f"Email: {meta['prof_email']}"), s_contact))

    footer = f"{meta.get('name', 'Applicant')}  |  {meta.get('title', '')}".strip(" |")
    on_page = lambda c, d: _draw_page_chrome(c, d, footer_label=footer[:90])
    pdf.build(story, onFirstPage=on_page, onLaterPages=on_page)
    body_words = sum(len(" ".join(str(x) for x in sections.get(s, [])).split()) for s in section_order)
    min_words = min(20, body_words) if body_words > 0 else 1
    return verify_pdf_ligatures(out_pdf, min_words=min_words)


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
    avail_w = pagesize[0] - 2 * lr_margin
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

    ink = colors.HexColor("#0F172A")
    muted = colors.HexColor("#475569")
    accent = colors.HexColor("#1E3A5F")
    rule_color = colors.HexColor("#1E3A5F")

    s_name = ParagraphStyle("CVName", fontName=bold_font, fontSize=16.0 if compact else 18.0, leading=19.0 if compact else 21.0, textColor=accent, alignment=TA_CENTER, spaceAfter=2.0)
    s_contact = ParagraphStyle("CVContact", fontName=base_font, fontSize=8.2 if compact else 8.7, leading=10.5 if compact else 11.4, textColor=muted, alignment=TA_CENTER, spaceAfter=4.0 if compact else 5.0)
    s_section = ParagraphStyle("CVSection", fontName=bold_font, fontSize=9.4 if compact else 10.0, leading=11.5 if compact else 12.2, textColor=accent, spaceBefore=5.0 if compact else 6.5, spaceAfter=1.2 if compact else 1.8, keepWithNext=True)
    s_entry_title = ParagraphStyle("CVEntryTitle", fontName=bold_font, fontSize=8.8 if compact else 9.4, leading=10.6 if compact else 11.6, textColor=ink, spaceBefore=2.0 if compact else 2.8, spaceAfter=0.5, keepWithNext=True)
    s_entry_sub = ParagraphStyle("CVEntrySub", fontName=italic_font, fontSize=8.0 if compact else 8.6, leading=9.8 if compact else 10.8, textColor=muted, spaceAfter=1.2 if compact else 1.8, keepWithNext=True)
    s_entry_right = ParagraphStyle("CVEntryRight", fontName=base_font, fontSize=8.0 if compact else 8.5, leading=9.8 if compact else 10.8, textColor=muted, alignment=TA_RIGHT)
    s_bullet = ParagraphStyle("CVBullet", fontName=base_font, fontSize=8.4 if compact else 9.0, leading=10.6 if compact else 11.6, textColor=ink, alignment=TA_LEFT, leftIndent=10, firstLineIndent=-10, spaceAfter=1.2 if compact else 1.8)

    story: list = [
        Paragraph(escape(cv_data.get("name", "Applicant")), s_name),
        Paragraph(escape(cv_data.get("contact", "")), s_contact),
        HRFlowable(width="100%", thickness=1.4, color=accent, spaceBefore=0, spaceAfter=3.5 if compact else 4.5),
    ]

    for sec in cv_data.get("sections", []):
        title = sec.get("title", "")
        entries = sec.get("entries", [])
        if not title or not entries:
            continue
        story.append(Paragraph(escape(title.upper()), s_section))
        story.append(HRFlowable(width="100%", thickness=0.75, color=rule_color, spaceBefore=0, spaceAfter=1.8 if compact else 2.4))
        for entry in entries:
            if entry.get("heading"):
                story.append(Paragraph(escape(entry["heading"]), s_entry_title))
            sub = (entry.get("subheading") or "").strip()
            if sub:
                if "|" in sub:
                    left_s, right_s = [p.strip() for p in sub.split("|", 1)]
                    sub_tbl = Table(
                        [[Paragraph(escape(left_s), s_entry_sub), Paragraph(escape(right_s), s_entry_right)]],
                        colWidths=[avail_w * 0.72, avail_w * 0.28],
                    )
                    sub_tbl.setStyle(
                        TableStyle(
                            [
                                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                                ("TOPPADDING", (0, 0), (-1, -1), 0),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
                            ]
                        )
                    )
                    story.append(sub_tbl)
                else:
                    story.append(Paragraph(escape(sub), s_entry_sub))
            for b in entry.get("bullets", []):
                clean_b = b.lstrip("•·▪▸►-* ").strip()
                if clean_b:
                    story.append(Paragraph(f'<font color="#1E3A5F">&#9642;</font>  {_bold_prefix(clean_b)}', s_bullet))

    cv_footer = f"{cv_data.get('name', 'Applicant')}  |  Curriculum Vitae"
    on_cv_page = lambda c, d: _draw_page_chrome(c, d, footer_label=cv_footer[:90])
    pdf.build(story, onFirstPage=on_cv_page, onLaterPages=on_cv_page)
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


def verify_pdf_ligatures(
    pdf_path: Path,
    min_words: int = 1,
    expected_phrases: list[str] | None = None,
) -> PDFVerificationResult:
    """Verify page count, non-empty content, expected phrases, and intact ti/fi/ft/ff substrings."""
    reader = PdfReader(str(pdf_path))
    full_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    counts = {sub: full_text.count(sub) for sub in ("ti", "fi", "ft", "ff")}
    low = full_text.lower()
    has_phrases = True
    if expected_phrases:
        has_phrases = all(p.strip().lower() in low for p in expected_phrases if p and p.strip())
    return PDFVerificationResult(
        page_count=len(reader.pages),
        ligature_counts=counts,
        is_valid=len(reader.pages) >= 1 and len(full_text.split()) >= min_words and has_phrases,
    )
