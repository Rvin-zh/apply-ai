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
