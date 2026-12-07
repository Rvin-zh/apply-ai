"""Render a formal academic Recommendation Letter as an editable .docx with university letterhead & signature space."""

from datetime import date
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor


def _remove_table_borders(table) -> None:
    tbl_pr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "none")
        borders.append(el)
    tbl_pr.append(borders)


def _add_bottom_border(paragraph, color_hex: str = "1E3A5F") -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    p_bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "12")
    bottom.set(qn("w:space"), "4")
    bottom.set(qn("w:color"), color_hex)
    p_bdr.append(bottom)
    p_pr.append(p_bdr)


def _clean_contact_without_uni(contact: str, uni_name: str) -> str:
    """Remove duplicated trailing university name from contact/title string."""
    if not contact or not uni_name:
        return contact.strip()
    c = contact.strip()
    if c.lower() == uni_name.lower():
        return ""
    for sep in (", ", " - ", " | ", " at "):
        suffix = f"{sep}{uni_name}".lower()
        if c.lower().endswith(suffix):
            c = c[: len(c) - len(suffix)].strip(" ,-|")
    return c


def _extract_department(contact: str, uni_name: str) -> str:
    """Extract faculty/department name from 'Assistant Professor, Faculty of Engineering' without printing rank twice."""
    c = _clean_contact_without_uni(contact, uni_name)
    for part in c.split(","):
        p = part.strip()
        if any(k in p.lower() for k in ("faculty", "department", "school", "college", "institute", "center")):
            return p
    return ""


def render_recommendation_docx(
    doc_dict: dict,
    out_docx: Path,
    logo_path: str | None = None,
) -> Path:
    """Render an editable Word (.docx) Recommendation Letter with university letterhead, contact details, & blank signature block."""
    out_docx.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()

    for sec in doc.sections:
        sec.top_margin = Inches(0.55)
        sec.bottom_margin = Inches(0.55)
        sec.left_margin = Inches(0.85)
        sec.right_margin = Inches(0.85)

    meta = doc_dict.get("metadata", {})
    sections = doc_dict.get("sections", {})
    section_order = doc_dict.get("section_order", list(sections.keys()))
    accent = RGBColor(0x1E, 0x3A, 0x5F)
    muted = RGBColor(0x4B, 0x55, 0x63)

    uni_name = (meta.get("uni_name") or "UNIVERSITY").strip()
    uni_location = (meta.get("uni_location") or "").strip()
    uni_address = (meta.get("uni_address") or "").strip()
    uni_postal = (meta.get("uni_postal_code") or "").strip()
    uni_phone = (meta.get("uni_phone") or "").strip()
    uni_domain = (meta.get("uni_domain") or "").strip()
    raw_contact = (meta.get("contact") or "").strip()
    clean_contact = _clean_contact_without_uni(raw_contact, uni_name)
    dept_line = _extract_department(clean_contact, uni_name)

    # Letterhead table: Narrow logo cell (left) | University Name, Dept, Address/Postal, Tel/Domain (right)
    hdr_table = doc.add_table(rows=1, cols=2)
    hdr_table.autofit = False
    _remove_table_borders(hdr_table)
    left_cell, right_cell = hdr_table.rows[0].cells
    left_cell.width = Inches(1.1)
    right_cell.width = Inches(5.7)

    if logo_path and Path(logo_path).exists():
        p_logo = left_cell.paragraphs[0]
        p_logo.add_run().add_picture(logo_path, width=Inches(0.85))

    p_uni = right_cell.paragraphs[0]
    p_uni.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p_uni.paragraph_format.space_after = Pt(1)
    r_uni = p_uni.add_run(uni_name.upper())
    r_uni.bold = True
    r_uni.font.name = "Calibri"
    r_uni.font.size = Pt(13)
    r_uni.font.color.rgb = accent

    if dept_line:
        p_dept = right_cell.add_paragraph()
        p_dept.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        p_dept.paragraph_format.space_after = Pt(1)
        r_dept = p_dept.add_run(dept_line)
        r_dept.font.name = "Calibri"
        r_dept.font.size = Pt(9.5)
        r_dept.font.color.rgb = accent

    addr_parts = [p for p in [uni_address or uni_location, f"Postal Code: {uni_postal}" if uni_postal else ""] if p]
    if addr_parts:
        p_addr = right_cell.add_paragraph()
        p_addr.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        p_addr.paragraph_format.space_after = Pt(1)
        r_addr = p_addr.add_run(" | ".join(addr_parts))
        r_addr.font.name = "Calibri"
        r_addr.font.size = Pt(8.5)
        r_addr.font.color.rgb = muted

    tel_dom_parts = [p for p in [f"Tel: {uni_phone}" if uni_phone else "", uni_domain] if p]
    if tel_dom_parts:
        p_tel = right_cell.add_paragraph()
        p_tel.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        p_tel.paragraph_format.space_after = Pt(0)
        r_tel = p_tel.add_run(" | ".join(tel_dom_parts))
        r_tel.font.name = "Calibri"
        r_tel.font.size = Pt(8.5)
        r_tel.font.color.rgb = muted

    rule_p = doc.add_paragraph()
    rule_p.paragraph_format.space_before = Pt(2)
    rule_p.paragraph_format.space_after = Pt(6)
    _add_bottom_border(rule_p)

    # Right-aligned Date below letterhead rule
    p_date = doc.add_paragraph()
    p_date.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p_date.paragraph_format.space_after = Pt(10)
    r_date = p_date.add_run(date.today().strftime("%B %d, %Y"))
    r_date.font.name = "Calibri"
    r_date.font.size = Pt(9.5)
    r_date.font.color.rgb = muted

    # Body paragraphs (auto-tighten slightly if longer than 340 words to keep signature on page 1)
    total_body_words = sum(
        len((v.strip() if isinstance(v, str) else " ".join(v)).split())
        for k, v in sections.items()
        if k != "closing"
    )
    compact_docx = total_body_words > 340
    closing_text = "Sincerely,"
    for sec_id in section_order:
        raw_sec = sections.get(sec_id, [])
        text = raw_sec.strip() if isinstance(raw_sec, str) else " ".join(raw_sec).strip()
        if not text:
            continue
        if sec_id == "closing":
            closing_text = text.split("\n")[0].strip() or "Sincerely,"
            continue
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(6 if compact_docx else 8)
        p.paragraph_format.line_spacing = 1.12 if compact_docx else 1.15
        if sec_id != "salutation":
            p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        run = p.add_run(text)
        run.font.name = "Calibri"
        run.font.size = Pt(10.0 if compact_docx else 10.5)
        if sec_id == "salutation":
            run.bold = True

    # Signature block (separate Sincerely + blank space + signature line)
    p_close = doc.add_paragraph()
    p_close.paragraph_format.space_before = Pt(10 if compact_docx else 14)
    p_close.paragraph_format.space_after = Pt(18 if compact_docx else 26)
    r_close = p_close.add_run(closing_text)
    r_close.font.name = "Calibri"
    r_close.font.size = Pt(10.5)

    p_line = doc.add_paragraph()
    p_line.paragraph_format.space_after = Pt(4)
    r_line = p_line.add_run("______________________________")
    r_line.font.name = "Calibri"
    r_line.font.size = Pt(10)

    ftr_table = doc.add_table(rows=1, cols=2)
    ftr_table.autofit = False
    _remove_table_borders(ftr_table)
    f_left, f_right = ftr_table.rows[0].cells
    f_left.width = Inches(3.7)
    f_right.width = Inches(3.1)

    p_fl = f_left.paragraphs[0]
    r_prof = p_fl.add_run(f"{meta.get('name', 'Faculty Referee')}\n")
    r_prof.bold = True
    r_prof.font.name = "Calibri"
    r_prof.font.size = Pt(10)
    details = [
        clean_contact,
        uni_name,
        f"Email: {meta['prof_email']}" if meta.get("prof_email") else "",
    ]
    r_det = p_fl.add_run("\n".join(d for d in details if d))
    r_det.font.name = "Calibri"
    r_det.font.size = Pt(9)
    r_det.font.color.rgb = accent

    p_fr = f_right.paragraphs[0]
    p_fr.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    uni_footer_lines = [
        uni_name,
        uni_address or uni_location,
        f"Postal Code: {uni_postal}" if uni_postal else "",
        f"Tel: {uni_phone}" if uni_phone else "",
        uni_domain,
    ]
    r_fr = p_fr.add_run("\n".join(x for x in uni_footer_lines if x))
    r_fr.font.name = "Calibri"
    r_fr.font.size = Pt(8.5)
    r_fr.font.color.rgb = muted

    doc.save(str(out_docx))
    return out_docx


def render_academic_cv_docx(cv_data: dict, out_docx: Path) -> Path:
    """Render a clean, ATS-safe academic CV as an editable .docx matching the PDF layout."""
    out_docx.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    for sec in doc.sections:
        sec.top_margin = Inches(0.55)
        sec.bottom_margin = Inches(0.55)
        sec.left_margin = Inches(0.7)
        sec.right_margin = Inches(0.7)

    accent = RGBColor(0x1E, 0x3A, 0x5F)
    muted = RGBColor(0x4B, 0x55, 0x63)

    p_name = doc.add_paragraph()
    p_name.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_name.paragraph_format.space_after = Pt(2)
    r_name = p_name.add_run(cv_data.get("name") or "Applicant")
    r_name.bold = True
    r_name.font.name = "Calibri"
    r_name.font.size = Pt(16)
    r_name.font.color.rgb = accent

    contact = (cv_data.get("contact") or "").strip()
    if contact:
        p_cnt = doc.add_paragraph()
        p_cnt.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_cnt.paragraph_format.space_after = Pt(6)
        r_cnt = p_cnt.add_run(contact)
        r_cnt.font.name = "Calibri"
        r_cnt.font.size = Pt(9)
        r_cnt.font.color.rgb = muted

    for sec in cv_data.get("sections", []):
        title = (sec.get("title") or "").strip()
        entries = sec.get("entries", [])
        if not title or not entries:
            continue
        p_hdr = doc.add_paragraph()
        p_hdr.paragraph_format.space_before = Pt(8)
        p_hdr.paragraph_format.space_after = Pt(3)
        r_hdr = p_hdr.add_run(title.upper())
        r_hdr.bold = True
        r_hdr.font.name = "Calibri"
        r_hdr.font.size = Pt(11)
        r_hdr.font.color.rgb = accent
        _add_bottom_border(p_hdr, "1E3A5F")

        for ent in entries:
            heading = (ent.get("heading") or "").strip()
            subheading = (ent.get("subheading") or "").strip()
            if heading or subheading:
                p_ent = doc.add_paragraph()
                p_ent.paragraph_format.space_before = Pt(3)
                p_ent.paragraph_format.space_after = Pt(1)
                if heading:
                    r_h = p_ent.add_run(heading)
                    r_h.bold = True
                    r_h.font.name = "Calibri"
                    r_h.font.size = Pt(10)
                if subheading:
                    sep = "  —  " if heading else ""
                    r_sub = p_ent.add_run(f"{sep}{subheading}")
                    r_sub.italic = True
                    r_sub.font.name = "Calibri"
                    r_sub.font.size = Pt(9.5)
                    r_sub.font.color.rgb = muted
            for b in ent.get("bullets", []):
                if not str(b).strip():
                    continue
                p_b = doc.add_paragraph(style="List Bullet")
                p_b.paragraph_format.space_before = Pt(0)
                p_b.paragraph_format.space_after = Pt(1.5)
                r_b = p_b.add_run(str(b).strip())
                r_b.font.name = "Calibri"
                r_b.font.size = Pt(9.5)

    doc.save(str(out_docx))
    return out_docx


def render_document_docx(doc_dict: dict, out_docx: Path) -> Path:
    """Render an SOP or formal academic document dictionary as an editable .docx."""
    out_docx.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    for sec in doc.sections:
        sec.top_margin = Inches(0.65)
        sec.bottom_margin = Inches(0.65)
        sec.left_margin = Inches(0.85)
        sec.right_margin = Inches(0.85)

    meta = doc_dict.get("metadata", {})
    sections = doc_dict.get("sections", {})
    section_order = doc_dict.get("section_order", list(sections.keys()))
    accent = RGBColor(0x1E, 0x3A, 0x5F)
    muted = RGBColor(0x4B, 0x55, 0x63)

    if meta.get("name"):
        p_n = doc.add_paragraph()
        p_n.paragraph_format.space_after = Pt(2)
        r_n = p_n.add_run(meta["name"])
        r_n.bold = True
        r_n.font.name = "Calibri"
        r_n.font.size = Pt(14)
        r_n.font.color.rgb = accent
    if meta.get("contact"):
        p_c = doc.add_paragraph()
        p_c.paragraph_format.space_after = Pt(4)
        r_c = p_c.add_run(meta["contact"])
        r_c.font.name = "Calibri"
        r_c.font.size = Pt(9.5)
        r_c.font.color.rgb = muted
    if meta.get("title"):
        p_t = doc.add_paragraph()
        p_t.paragraph_format.space_before = Pt(4)
        p_t.paragraph_format.space_after = Pt(6)
        r_t = p_t.add_run(meta["title"])
        r_t.bold = True
        r_t.font.name = "Calibri"
        r_t.font.size = Pt(12)
        _add_bottom_border(p_t, "1E3A5F")

    if meta.get("recipient"):
        p_rec = doc.add_paragraph(meta["recipient"])
        p_rec.paragraph_format.space_after = Pt(4)
    if meta.get("salutation"):
        p_sal = doc.add_paragraph(meta["salutation"])
        p_sal.paragraph_format.space_after = Pt(6)

    for key in section_order:
        raw_sec = sections.get(key, [])
        if isinstance(raw_sec, str):
            text = raw_sec.strip()
        else:
            text = " ".join(str(s).strip() for s in raw_sec if str(s).strip())
        if not text:
            continue
        p_body = doc.add_paragraph()
        p_body.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        p_body.paragraph_format.space_after = Pt(6)
        r_body = p_body.add_run(text)
        r_body.font.name = "Calibri"
        r_body.font.size = Pt(10.5)

    if meta.get("signoff"):
        p_so = doc.add_paragraph(meta["signoff"])
        p_so.paragraph_format.space_before = Pt(8)
        p_so.paragraph_format.space_after = Pt(2)
    if meta.get("signature"):
        p_sig = doc.add_paragraph()
        r_sig = p_sig.add_run(meta["signature"])
        r_sig.bold = True
        r_sig.font.name = "Calibri"
        r_sig.font.size = Pt(10.5)

    doc.save(str(out_docx))
    return out_docx


def verify_docx_pdf_parity(
    docx_path: Path,
    pdf_path: Path,
    required_strings: list[str] | None = None,
) -> tuple[bool, list[str]]:
    """Read back both finished DOCX and PDF files and verify both are non-empty and contain required strings."""
    from pypdf import PdfReader

    d = Document(str(docx_path))
    docx_chunks = [p.text for p in d.paragraphs if p.text.strip()]
    for tbl in d.tables:
        for row in tbl.rows:
            for cell in row.cells:
                if cell.text.strip():
                    docx_chunks.append(cell.text)
    docx_text = "\n".join(docx_chunks).lower()

    reader = PdfReader(str(pdf_path))
    pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages).lower()

    missing: list[str] = []
    if not docx_text.strip():
        missing.append("docx_empty")
    if not pdf_text.strip():
        missing.append("pdf_empty")
    for req in required_strings or []:
        clean = (req or "").strip()
        if not clean:
            continue
        low = clean.lower()
        if low not in docx_text:
            missing.append(f"docx_missing:{clean}")
        if low not in pdf_text:
            missing.append(f"pdf_missing:{clean}")
    return len(missing) == 0, missing
