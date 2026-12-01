"""
pdf_exporter.py

Converts ICAI Coach Markdown responses (headings, bold keywords, bullets/♦,
blockquotes, numbered lists, and Markdown tables) into a styled A4 PDF using
PyMuPDF (`pymupdf.Story` / `fitz.Story`) with zero external binaries.
"""
import html
import io
import re
from datetime import datetime
from typing import List, Optional, Tuple

import pymupdf


PDF_CSS = """
@page {
    size: a4;
    margin: 22mm 15mm 18mm 15mm;
}
body {
    font-family: sans-serif;
    font-size: 9.8pt;
    line-height: 1.5;
    color: #1f2937;
    margin: 0;
    padding: 0;
}
.title-banner {
    background-color: #f8fafc;
    border: 1px solid #cbd5e1;
    border-left: 4px solid #d97706;
    padding: 10px 14px;
    margin-bottom: 14px;
}
.title-main {
    font-size: 13.5pt;
    font-weight: bold;
    color: #0f172a;
    margin: 0 0 4px 0;
}
.title-meta {
    font-size: 8.5pt;
    color: #475569;
    margin: 0;
}
h1 {
    font-size: 13pt;
    font-weight: bold;
    color: #1e3a5f;
    border-bottom: 1.5px solid #cbd5e1;
    padding-bottom: 3px;
    margin-top: 14px;
    margin-bottom: 6px;
}
h2 {
    font-size: 11.5pt;
    font-weight: bold;
    color: #1e3a5f;
    border-bottom: 1px solid #e2e8f0;
    padding-bottom: 2px;
    margin-top: 12px;
    margin-bottom: 5px;
}
h3 {
    font-size: 10.5pt;
    font-weight: bold;
    color: #92400e;
    margin-top: 11px;
    margin-bottom: 4px;
}
h4 {
    font-size: 9.8pt;
    font-weight: bold;
    color: #334155;
    margin-top: 9px;
    margin-bottom: 3px;
}
p {
    margin: 0 0 6px 0;
}
ul, ol {
    margin: 4px 0 8px 0;
    padding-left: 18px;
}
li {
    margin-bottom: 3px;
}
p.diamond-item {
    margin: 2px 0 4px 16px;
    text-indent: -12px;
}
span.diamond-mark {
    color: #b45309;
    font-weight: bold;
}
strong {
    color: #0f172a;
    font-weight: bold;
}
em {
    font-style: italic;
}
code {
    font-family: monospace;
    font-size: 8.8pt;
    background-color: #f1f5f9;
    padding: 1px 3px;
    color: #0f172a;
}
pre {
    font-family: monospace;
    font-size: 8.5pt;
    background-color: #f8fafc;
    border: 1px solid #e2e8f0;
    padding: 8px 10px;
    margin: 8px 0;
    white-space: pre-wrap;
}
blockquote {
    border-left: 3px solid #d97706;
    background-color: #fffbeb;
    padding: 7px 11px;
    margin: 8px 0;
    color: #374151;
}
hr {
    border: 0;
    border-top: 1px solid #cbd5e1;
    margin: 10px 0;
}
table.md-table {
    width: 100%;
    border-collapse: collapse;
    margin: 9px 0 11px 0;
    font-size: 8.8pt;
}
table.md-table th {
    background-color: #1e3a5f;
    color: #ffffff;
    font-weight: bold;
    padding: 6px 7px;
    border: 1px solid #94a3b8;
    text-align: left;
}
table.md-table td {
    padding: 5px 7px;
    border: 1px solid #cbd5e1;
    vertical-align: top;
}
table.md-table tr.alt-row td {
    background-color: #f8fafc;
}
"""


def _format_inline_markdown(text: str) -> str:
    """Escapes HTML entities and converts inline Markdown (code, bold, italic)."""
    code_placeholders: List[str] = []

    def _save_code(match: re.Match) -> str:
        idx = len(code_placeholders)
        code_placeholders.append(f"<code>{html.escape(match.group(1), quote=False)}</code>")
        return f"@@CODE{idx}@@"

    s = re.sub(r"`([^`\n]+)`", _save_code, text)
    s = html.escape(s, quote=False)

    # Bold (**...** or __...__)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"__(.+?)__", r"<strong>\1</strong>", s)
    # Italic (*...*), avoiding math multiplication surrounded by spaces/digits
    s = re.sub(r"(?<![\w*])\*(?!\s)([^\*\n]+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", s)

    for idx, code_html in enumerate(code_placeholders):
        s = s.replace(f"@@CODE{idx}@@", code_html)
    return s


def _split_table_row(line: str) -> List[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_separator(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = _split_table_row(stripped)
    if not cells:
        return False
    return all(bool(re.match(r"^:?-{2,}:?$", c)) for c in cells)


def _parse_alignments(sep_line: str) -> List[str]:
    aligns: List[str] = []
    for c in _split_table_row(sep_line):
        if c.startswith(":") and c.endswith(":"):
            aligns.append("center")
        elif c.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def markdown_to_html(
    markdown_text: str,
    title: str = "",
    level: str = "",
    subject: str = "",
) -> str:
    """Converts Markdown prose, tables, lists, ♦ bullets, and blockquotes to clean HTML."""
    lines = (markdown_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: List[str] = []

    if title or level or subject:
        meta_parts = ["Excel AI — ICAI Exam Coach"]
        if level:
            lvl_clean = level.strip()
            meta_parts.append(lvl_clean if lvl_clean.upper().startswith("CA") else f"CA {lvl_clean}")
        if subject:
            meta_parts.append(subject.strip())
        meta_parts.append(datetime.now().strftime("%d %b %Y"))
        banner_title = html.escape((title or "ICAI Study Notes & Solution").strip(), quote=False)
        banner_meta = html.escape("  •  ".join(meta_parts), quote=False)
        out.append(
            f'<div class="title-banner">'
            f'<p class="title-main">{banner_title}</p>'
            f'<p class="title-meta">{banner_meta}</p>'
            f"</div>"
        )

    i = 0
    n = len(lines)
    in_ul = False
    in_ol = False

    def _close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            _close_lists()
            i += 1
            continue

        # Code fence ```
        if stripped.startswith("```"):
            _close_lists()
            i += 1
            code_lines: List[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(html.escape(lines[i], quote=False))
                i += 1
            if i < n:
                i += 1
            out.append(f"<pre><code>{chr(10).join(code_lines)}</code></pre>")
            continue

        # Horizontal rule
        if re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", stripped):
            _close_lists()
            out.append("<hr/>")
            i += 1
            continue

        # Headings (# through ####)
        hm = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if hm:
            _close_lists()
            h_level = len(hm.group(1))
            out.append(f"<h{h_level}>{_format_inline_markdown(hm.group(2).strip())}</h{h_level}>")
            i += 1
            continue

        # Markdown Table (header line + separator line)
        if "|" in stripped and (i + 1 < n) and _is_table_separator(lines[i + 1]):
            _close_lists()
            headers = _split_table_row(lines[i])
            aligns = _parse_alignments(lines[i + 1])
            i += 2
            rows: List[List[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1

            tbl_parts = ['<table class="md-table"><thead><tr>']
            for idx, h_cell in enumerate(headers):
                al = aligns[idx] if idx < len(aligns) else "left"
                tbl_parts.append(f'<th style="text-align:{al};">{_format_inline_markdown(h_cell)}</th>')
            tbl_parts.append("</tr></thead><tbody>")

            for r_idx, row in enumerate(rows):
                row_cls = ' class="alt-row"' if r_idx % 2 == 1 else ""
                tbl_parts.append(f"<tr{row_cls}>")
                col_count = max(len(headers), len(row))
                for c_idx in range(col_count):
                    cell_txt = row[c_idx] if c_idx < len(row) else ""
                    al = aligns[c_idx] if c_idx < len(aligns) else "left"
                    tbl_parts.append(f'<td style="text-align:{al};">{_format_inline_markdown(cell_txt)}</td>')
                tbl_parts.append("</tr>")
            tbl_parts.append("</tbody></table>")
            out.append("".join(tbl_parts))
            continue

        # Blockquote (> ...)
        if stripped.startswith(">"):
            _close_lists()
            bq_lines: List[str] = []
            while i < n and lines[i].strip().startswith(">"):
                content = re.sub(r"^>\s?", "", lines[i].strip())
                if content:
                    bq_lines.append(_format_inline_markdown(content))
                i += 1
            out.append(f"<blockquote>{'<br/>'.join(bq_lines)}</blockquote>")
            continue

        # ICAI Diamond bullet (♦)
        dm = re.match(r"^\s*♦\s*(.+)$", line)
        if dm:
            _close_lists()
            indent_spaces = len(line) - len(line.lstrip(" "))
            extra_margin = min(32, indent_spaces * 4)
            style_attr = f' style="margin-left:{16 + extra_margin}px;"' if extra_margin else ""
            out.append(
                f'<p class="diamond-item"{style_attr}>'
                f'<span class="diamond-mark">♦</span>&nbsp; {_format_inline_markdown(dm.group(1).strip())}</p>'
            )
            i += 1
            continue

        # Standard bullet (-, *, •)
        bm = re.match(r"^\s*(?:[-*•])\s+(.+)$", line)
        if bm:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{_format_inline_markdown(bm.group(1).strip())}</li>")
            i += 1
            continue

        # Numbered list (1. or 1))
        om = re.match(r"^\s*\d+[\.\)]\s+(.+)$", line)
        if om:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{_format_inline_markdown(om.group(1).strip())}</li>")
            i += 1
            continue

        # Plain paragraph (coalesce consecutive plain lines)
        _close_lists()
        para_lines: List[str] = []
        while i < n:
            cur = lines[i]
            cur_s = cur.strip()
            if (
                not cur_s
                or cur_s.startswith("```")
                or cur_s.startswith("#")
                or cur_s.startswith(">")
                or re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", cur_s)
                or re.match(r"^\s*(?:[-*•♦])\s+", cur)
                or re.match(r"^\s*\d+[\.\)]\s+", cur)
                or ("|" in cur_s and i + 1 < n and _is_table_separator(lines[i + 1]))
            ):
                break
            para_lines.append(_format_inline_markdown(cur_s))
            i += 1
        if para_lines:
            out.append(f"<p>{'<br/>'.join(para_lines)}</p>")

    _close_lists()
    return f"<html><body>{''.join(out)}</body></html>"


def _stamp_headers_and_footers(
    doc: pymupdf.Document,
    title: str,
    level: str,
    subject: str,
) -> None:
    """Stamps crisp ICAI Coach header and Page X of Y footer onto every A4 page."""
    total_pages = len(doc)
    lvl_badge = level.strip()
    if lvl_badge and not lvl_badge.upper().startswith("CA"):
        lvl_badge = f"CA {lvl_badge}"

    left_header = "Excel AI | ICAI Exam Coach"
    if lvl_badge and subject:
        left_header = f"{left_header} ({lvl_badge} - {subject.strip()})"
    elif lvl_badge:
        left_header = f"{left_header} ({lvl_badge})"

    right_title = (title or "Study Notes").strip()
    if len(right_title) > 48:
        right_title = right_title[:45].rstrip() + "..."

    for idx in range(total_pages):
        page = doc[idx]
        w = page.rect.width
        h = page.rect.height

        # Header text and divider line
        page.insert_text(
            pymupdf.Point(40, 28),
            left_header[:70],
            fontsize=8.5,
            fontname="helv",
            color=(0.12, 0.23, 0.37),
        )
        tw = pymupdf.get_text_length(right_title, fontname="helv", fontsize=8.0)
        page.insert_text(
            pymupdf.Point(max(40, w - 40 - tw), 28),
            right_title,
            fontsize=8.0,
            fontname="helv",
            color=(0.35, 0.40, 0.46),
        )
        page.draw_line(
            pymupdf.Point(40, 36),
            pymupdf.Point(w - 40, 36),
            color=(0.80, 0.84, 0.89),
            width=0.75,
        )

        # Footer divider line and page numbers
        page.draw_line(
            pymupdf.Point(40, h - 36),
            pymupdf.Point(w - 40, h - 36),
            color=(0.80, 0.84, 0.89),
            width=0.75,
        )
        page.insert_text(
            pymupdf.Point(40, h - 22),
            "Excel Educational Institute • Official ICAI Grounded Coach",
            fontsize=8.0,
            fontname="helv",
            color=(0.45, 0.49, 0.54),
        )
        page_label = f"Page {idx + 1} of {total_pages}"
        pw = pymupdf.get_text_length(page_label, fontname="helv", fontsize=8.0)
        page.insert_text(
            pymupdf.Point(w - 40 - pw, h - 22),
            page_label,
            fontsize=8.0,
            fontname="helv",
            color=(0.30, 0.35, 0.40),
        )


def export_markdown_to_pdf(
    markdown: str,
    title: str = "ICAI Coach Notes",
    level: str = "Inter",
    subject: str = "",
) -> bytes:
    """Renders Markdown into a styled A4 PDF document using PyMuPDF Story."""
    html_body = markdown_to_html(
        markdown_text=markdown,
        title=title,
        level=level,
        subject=subject,
    )

    story = pymupdf.Story(html=html_body, user_css=PDF_CSS)
    bio = io.BytesIO()
    writer = pymupdf.DocumentWriter(bio)
    mediabox = pymupdf.paper_rect("a4")
    # Leave headroom (48pt) for header and footroom (46pt) for page numbers
    content_rect = mediabox + (40, 48, -40, -46)

    more = 1
    page_guard = 0
    while more and page_guard < 200:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(content_rect)
        story.draw(dev, None)
        writer.end_page()
        page_guard += 1
    writer.close()

    doc = pymupdf.open(stream=bio.getvalue(), filetype="pdf")
    try:
        _stamp_headers_and_footers(doc, title=title, level=level, subject=subject)
        doc.subset_fonts()
        return doc.tobytes(garbage=4, deflate=True)
    finally:
        doc.close()
