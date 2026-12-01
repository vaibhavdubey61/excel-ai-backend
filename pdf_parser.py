"""
pdf_parser.py

Unified, layout-aware ICAI PDF parsing and cross-page structural chunking module.
Uses PyMuPDF (fitz) + pdfplumber to:
1. Strip repeating running headers and footers using bounding-box coordinates and frequency analysis.
2. Prevent superscript footnote numbers from fusing with headings/text using font size and baseline analysis.
3. Extract genuine multi-column tables (tax slabs, schedules, illustrations) into intact Markdown tables via pdfplumber,
   dropping empty ghost columns, collapsing duplicate spanned cells, and falling back to full PyMuPDF prose for
   1-column/callout boxes, sparse (>60% empty) tables, or bboxes losing >5% of raw PyMuPDF characters.
4. Continuously concatenate pages across page breaks so legal provisions, definitions, and provisos are never cut at page boundaries.
5. Split along ICAI structural boundaries (without splitting on Indian dates like 1.4.2025) with 800-word max cap and
   >=30 body-word stub merging.
6. Extract and attach sanitized metadata: course, level, subject, doc_name, chapter, section_or_standard, page_start, page_end.
"""
import io
import re
from collections import Counter
from typing import List, Dict, Any, Tuple, Optional, Union
import pymupdf
import pdfplumber

_PAGE_MARKER_RE = re.compile(r'<!-- PAGE_MARKER: (\d+) -->')
_ORDINAL_SUFFIXES = {"st", "nd", "rd", "th"}
_PROSE_CONTINUATION_WORDS = {
    "is", "are", "was", "were", "has", "have", "had", "shall", "will", "would",
    "can", "could", "may", "might", "must", "should", "provides", "provide",
    "requires", "require", "contains", "contain", "states", "state", "lists",
    "specifies", "specify", "stipulates", "stipulate", "allows", "allow",
    "empowers", "empower", "applies", "apply", "means", "mean", "relates",
    "deals", "comes", "enjoins", "entrust", "explains", "explain", "declares",
    "declare", "defines", "define", "mentions", "says", "say", "and", "or",
    "of", "in", "to", "for", "with", "by", "on", "from", "under", "read",
    "where", "when", "which", "if", "as", "not", "into", "over", "above",
    "below", "further", "also", "then", "than", "that", "this", "these",
    "those", "such", "all", "any", "no", "every", "each", "both", "either",
    "neither", "thereof", "therein", "thereto", "thereunder", "whose", "whom",
}


def _clean_cell_text(cell: Any) -> str:
    return re.sub(r'\s+', ' ', str(cell or "").replace("\n", " ")).strip()


def _is_numeric_cell(val: str) -> bool:
    return bool(re.match(r'^[\d,.\-%`₹()/+]+$', val.strip()))


def clean_table_rows(table: List[List[Any]]) -> Optional[List[List[str]]]:
    """
    Cleans a raw 2D pdfplumber table matrix:
    - Normalizes cell text and drops completely empty rows.
    - Drops 100%-empty ghost columns.
    - Collapses adjacent duplicate/spanned columns without discarding distinct numeric columns.
    - Enforces >= 2 non-empty columns AND >= 2 rows AND <= 60% empty cells.
    Returns cleaned 2D list of strings or None if table should fall back to PyMuPDF prose.
    """
    if not table or not any(table):
        return None

    cleaned: List[List[str]] = []
    for row in table:
        cleaned_row = [_clean_cell_text(cell) for cell in row]
        if any(cleaned_row):
            cleaned.append(cleaned_row)

    if len(cleaned) < 2:
        return None

    ncols = max(len(r) for r in cleaned)
    if ncols < 2:
        return None
    cleaned = [r + [""] * (ncols - len(r)) for r in cleaned]

    # 1. Drop 100%-empty ghost columns
    keep_cols = [j for j in range(ncols) if any(r[j] for r in cleaned)]
    cleaned = [[r[j] for j in keep_cols] for r in cleaned]
    if not cleaned or len(cleaned[0]) < 2:
        return None

    # 2. Collapse adjacent duplicate/spanned columns
    def _is_redundant_pair(c1: int, c2: int) -> bool:
        c1_sub = (
            all((not r[c1]) or (r[c1] == r[c2]) or (len(r[c1]) >= 3 and r[c1] in r[c2]) for r in cleaned)
            and not cleaned[0][c1]
        )
        c2_sub = (
            all((not r[c2]) or (r[c2] == r[c1]) or (len(r[c2]) >= 3 and r[c2] in r[c1]) for r in cleaned)
            and not cleaned[0][c2]
        )
        if c1_sub or c2_sub:
            return True
        for r in cleaned:
            a, b = r[c1], r[c2]
            if not a or not b:
                continue
            if a == b:
                if not _is_numeric_cell(a):
                    continue
                cnt1 = sum(1 for rr in cleaned if rr[c1])
                cnt2 = sum(1 for rr in cleaned if rr[c2])
                if min(cnt1, cnt2) <= 2:
                    continue
                return False
            if (len(a) >= 3 and (a in b or b in a)) or (len(b) >= 3 and (b in a or a in b)):
                continue
            if (len(a) <= 2 and a in ",.;:-") or (len(b) <= 2 and b in ",.;:-"):
                continue
            return False
        return True

    j = 0
    while j < len(cleaned[0]) - 1:
        if _is_redundant_pair(j, j + 1):
            span_anchor = ""
            for r in cleaned:
                a, b = r[j], r[j + 1]
                if not a:
                    if span_anchor and b and b in span_anchor and not _is_numeric_cell(b):
                        b = ""
                    else:
                        span_anchor = ""
                    r[j] = b
                elif not b or a == b:
                    if a and b and a == b and len(a) > 8:
                        span_anchor = a
                elif b in a:
                    span_anchor = a
                elif a in b:
                    r[j] = b
                    span_anchor = b
                elif len(a) <= 2 and a in ",.;:-":
                    r[j] = b
                    span_anchor = ""
                elif len(b) <= 2 and b in ",.;:-":
                    span_anchor = ""
                del r[j + 1]
        else:
            j += 1

    cleaned = [r for r in cleaned if any(r)]
    if len(cleaned) < 2 or len(cleaned[0]) < 2:
        return None

    # 3. Merge immediate multi-line header continuation row (e.g. 'S.' + 'No.') when >= 2 body rows remain
    while len(cleaned) >= 3:
        r0, r1 = cleaned[0], cleaned[1]
        non_empty_r1 = [idx for idx, val in enumerate(r1) if val]
        if (
            non_empty_r1
            and len(non_empty_r1) < len(r1)
            and all(r0[idx] and not _is_numeric_cell(r1[idx]) and len(r1[idx].split()) <= 3 for idx in non_empty_r1)
            and not any(re.match(r'^(\(?[a-z0-9]+\)|[0-9]+\.)\s', r1[idx], re.I) for idx in non_empty_r1)
            and sum(1 for v in r0 if v) >= 2
        ):
            for idx in non_empty_r1:
                r0[idx] = f"{r0[idx]} {r1[idx]}".strip()
            del cleaned[1]
        else:
            break

    # 4. Enforce <= 60% empty cells
    num_rows = len(cleaned)
    num_cols = len(cleaned[0])
    if num_rows < 2 or num_cols < 2:
        return None
    empty_cells = sum(1 for r in cleaned for c in r if not c)
    if (empty_cells / (num_rows * num_cols)) > 0.60:
        return None

    return cleaned


def _rows_to_markdown(cleaned_table: List[List[str]]) -> str:
    """Formats a pre-cleaned 2D string table into Markdown syntax."""
    if not cleaned_table or len(cleaned_table) < 2:
        return ""
    header = cleaned_table[0]
    num_cols = len(header)
    if num_cols < 2:
        return ""
    sep = ["---"] * num_cols
    rows = cleaned_table[1:]

    md = [
        "| " + " | ".join(c.replace("|", "/") for c in header) + " |",
        "| " + " | ".join(sep) + " |",
    ]
    for row in rows:
        padded = row + [""] * max(0, num_cols - len(row))
        md.append("| " + " | ".join(c.replace("|", "/") for c in padded[:num_cols]) + " |")
    return "\n".join(md)


def table_to_markdown(table: List[List[Any]]) -> str:
    """Converts a 2D table extracted by pdfplumber into clean Markdown table syntax, or '' if rejected."""
    cleaned = clean_table_rows(table)
    if not cleaned:
        return ""
    return _rows_to_markdown(cleaned)


def extract_tables_map(
    pdf_source: Union[str, bytes, io.BytesIO],
    max_pages: Optional[int] = None
) -> Dict[int, List[Dict[str, Any]]]:
    """
    Extracts genuine multi-column tables and their bounding boxes per page using pdfplumber.
    Returns: {page_number: [{"bbox": (x0, y0, x1, y1), "md": markdown_str, "rows": cleaned_rows}]}
    """
    tables_by_page: Dict[int, List[Dict[str, Any]]] = {}
    try:
        if isinstance(pdf_source, bytes):
            plum_pdf = pdfplumber.open(io.BytesIO(pdf_source))
        elif isinstance(pdf_source, io.BytesIO):
            pdf_source.seek(0)
            plum_pdf = pdfplumber.open(pdf_source)
        else:
            plum_pdf = pdfplumber.open(pdf_source)

        with plum_pdf:
            for pno, page in enumerate(plum_pdf.pages):
                if max_pages and pno >= max_pages:
                    break
                page_tables = []
                try:
                    found_tables = page.find_tables()
                    for t in found_tables:
                        extracted = t.extract()
                        cleaned_rows = clean_table_rows(extracted)
                        if not cleaned_rows:
                            continue
                        md_str = _rows_to_markdown(cleaned_rows)
                        if md_str:
                            page_tables.append({
                                "bbox": t.bbox,  # (x0, top, x1, bottom)
                                "md": md_str,
                                "rows": cleaned_rows,
                            })
                except Exception:
                    pass
                if page_tables:
                    tables_by_page[pno + 1] = page_tables
    except Exception:
        # Graceful fallback if pdfplumber fails on corrupt stream
        pass

    return tables_by_page


def _bbox_area(b: Tuple[float, float, float, float]) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _bbox_containment_ratio(inner: Tuple[float, float, float, float], outer: Tuple[float, float, float, float]) -> float:
    ix0 = max(inner[0], outer[0])
    iy0 = max(inner[1], outer[1])
    ix1 = min(inner[2], outer[2])
    iy1 = min(inner[3], outer[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    area_inner = _bbox_area(inner)
    if area_inner <= 0.0:
        return 0.0
    return ((ix1 - ix0) * (iy1 - iy0)) / area_inner


def _point_in_bbox(cx: float, cy: float, bbox: Tuple[float, float, float, float], tol: float = 2.0) -> bool:
    return (bbox[0] - tol) <= cx <= (bbox[2] + tol) and (bbox[1] - tol) <= cy <= (bbox[3] + tol)


def _is_running_header(header_text: str, by1: float, header_threshold: float) -> bool:
    if by1 > header_threshold + 8.0:
        return False
    if re.search(
        r'(PAPER|CHAPTER|\d+\.\d+|STRATEGIC|MANAGEMENT|ENVIRONMENT|ANALYSIS|CORPORATE|TAXATION|ACCOUNTING|AUDITING|LAW|COSTING|FINANCIAL|©\s*ICAI|The Institute of Chartered Accountants)',
        header_text,
        re.IGNORECASE,
    ):
        return True
    if re.match(r'^\s*[\d\.\s\-_/]+\s*$', header_text):
        return True
    return False


def _is_footer_line(footer_text: str) -> bool:
    if re.search(r'(©|The Institute of Chartered Accountants)', footer_text, re.IGNORECASE):
        return True
    if re.match(r'^\s*(?:\d{1,4}|\d+\.\s*\d+)\s*$', footer_text):
        return True
    return False


def _filter_accepted_tables(
    page_dict: Dict[str, Any],
    page_tables: Optional[List[Dict[str, Any]]],
    header_threshold: float,
    footer_threshold: float,
) -> List[Dict[str, Any]]:
    """
    Filters candidate tables against PyMuPDF span text inside each table bbox:
    - Drops nested sub-tables contained >= 80% within an outer accepted table.
    - Falls back to PyMuPDF prose if >5% of raw PyMuPDF characters in that bbox are lost
      or if word coverage drops below 80% (e.g. reversed landscape text).
    """
    if not page_tables:
        return []

    # Collect body text spans with center coordinates
    body_spans: List[Tuple[float, float, str]] = []
    for block in page_dict.get("blocks", []):
        if block.get("type", 0) != 0:
            continue
        bx0, by0, bx1, by1 = block.get("bbox", (0.0, 0.0, 0.0, 0.0))
        btxt = "".join(
            span.get("text", "")
            for line in block.get("lines", [])
            for span in line.get("spans", [])
        ).strip()
        if not btxt:
            continue
        if (by1 <= header_threshold or by0 <= 65.0) and _is_running_header(btxt, by1, header_threshold):
            continue
        if by0 >= footer_threshold and _is_footer_line(btxt):
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                st = span.get("text", "").strip()
                if not st:
                    continue
                sx0, sy0, sx1, sy1 = span.get("bbox", (0.0, 0.0, 0.0, 0.0))
                body_spans.append(((sx0 + sx1) / 2.0, (sy0 + sy1) / 2.0, st))

    # Sort largest area first so outer tables take precedence over nested sub-tables
    sorted_tables = sorted(page_tables, key=lambda t: _bbox_area(t["bbox"]), reverse=True)
    accepted: List[Dict[str, Any]] = []

    for tbl in sorted_tables:
        tb = tbl["bbox"]
        # Re-validate via clean_table_rows if rows weren't pre-attached
        rows = tbl.get("rows")
        if rows is not None:
            if len(rows) < 2 or len(rows[0]) < 2:
                continue
            empty_cells = sum(1 for r in rows for c in r if not c)
            if (empty_cells / (len(rows) * len(rows[0]))) > 0.60:
                continue
            tbl_text_src = " ".join(c for r in rows for c in r if c)
        else:
            tbl_text_src = tbl.get("md", "")

        if any(_bbox_containment_ratio(tb, acc["bbox"]) >= 0.80 for acc in accepted):
            continue

        bbox_spans = [st for cx, cy, st in body_spans if _point_in_bbox(cx, cy, tb)]
        raw_in_bbox = " ".join(bbox_spans)
        raw_nonws = re.sub(r'\s+', '', raw_in_bbox)
        tbl_nonws = re.sub(r'\s+', '', tbl_text_src)

        if raw_nonws:
            lost_chars = sum((Counter(raw_nonws) - Counter(tbl_nonws)).values())
            if (lost_chars / len(raw_nonws)) > 0.05:
                continue

            raw_words = re.findall(r'[a-z0-9]+', raw_in_bbox.lower())
            tbl_words = re.findall(r'[a-z0-9]+', tbl_text_src.lower())
            if raw_words:
                lost_words = sum((Counter(raw_words) - Counter(tbl_words)).values())
                if (lost_words / len(raw_words)) > 0.20:
                    continue

            if rows is not None:
                raw_nums = Counter(tok for st in bbox_spans for tok in re.findall(r'\d[\d,\.]*\d', st))
                cell_nums = Counter(re.findall(r'\d[\d,\.]*\d', " ".join(c for r in rows for c in r if c)))
                if raw_nums - cell_nums:
                    continue

        accepted.append(tbl)

    return accepted


def clean_page_text_pymupdf(
    page: pymupdf.Page,
    page_num: int,
    page_tables: Optional[List[Dict[str, Any]]] = None
) -> Tuple[str, bool]:
    """
    Extracts layout-cleaned text for a single page:
    1. Replaces verified multi-column table areas with intact Markdown tables (without swallowing non-table lines).
    2. Keeps full PyMuPDF prose for 1-column/callout boxes and rejected/lossy tables.
    3. Filters out repeating running headers (top margin) and standalone page number/copyright footers (bottom margin).
    4. Detects superscript footnotes and adds proper spacing to prevent heading/digit fusion.
    Returns (cleaned_text, is_scanned_or_empty).
    """
    rect = page.rect
    height = rect.height
    header_threshold = 82.0
    footer_threshold = height - 50.0

    page_dict = page.get_text("dict")
    accepted_tables = _filter_accepted_tables(page_dict, page_tables, header_threshold, footer_threshold)
    table_bboxes = [t["bbox"] for t in accepted_tables]
    inserted_table_mds = set()
    cleaned_elements: List[str] = []

    # First pass: estimate body font size
    body_font_sizes = []
    for block in page_dict.get("blocks", []):
        if block.get("type") == 0:
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    txt = span.get("text", "").strip()
                    if txt and len(txt) > 2:
                        body_font_sizes.append(span.get("size", 10.0))

    median_font_size = 10.0
    if body_font_sizes:
        body_font_sizes.sort()
        median_font_size = body_font_sizes[len(body_font_sizes) // 2]

    def _format_line(line_dict: Dict[str, Any]) -> str:
        line_parts = []
        for span in line_dict.get("spans", []):
            span_text = span.get("text", "")
            if not span_text:
                continue
            flags = span.get("flags", 0)
            span_size = span.get("size", median_font_size)
            stripped = span_text.strip()

            is_sup_flag = bool(flags & 1) and stripped.lower() not in _ORDINAL_SUFFIXES
            is_small_digit = (span_size < (median_font_size * 0.76)) and stripped.isdigit() and len(stripped) <= 3
            if (is_sup_flag or is_small_digit) and stripped:
                if stripped.isdigit() and len(stripped) <= 3:
                    line_parts.append(f" [^{stripped}] ")
                elif is_sup_flag and len(stripped) <= 2 and not stripped.isalpha():
                    line_parts.append(f" [^{stripped}] ")
                else:
                    line_parts.append(span_text)
            else:
                line_parts.append(span_text)
        return "".join(line_parts).strip()

    # Second pass: process blocks (line-by-line when touching a table bbox)
    for block in page_dict.get("blocks", []):
        if block.get("type", 0) != 0:
            continue

        b_bbox = block.get("bbox", (0.0, 0.0, 0.0, 0.0))
        bx0, by0, bx1, by1 = b_bbox

        # 1. Filter running headers (top margin)
        if by1 <= header_threshold or by0 <= 65.0:
            header_text = "".join(
                span.get("text", "")
                for line in block.get("lines", [])
                for span in line.get("spans", [])
            ).strip()
            if _is_running_header(header_text, by1, header_threshold):
                continue

        # 2. Filter footers (bottom margin) — never strip substantive footnotes
        if by0 >= footer_threshold:
            footer_text = "".join(
                span.get("text", "")
                for line in block.get("lines", [])
                for span in line.get("spans", [])
            ).strip()
            if _is_footer_line(footer_text):
                continue

        # 3. Check if block overlaps any accepted table bbox
        touches_table = any(
            not (bx1 < tb[0] or bx0 > tb[2] or by1 < tb[1] or by0 > tb[3])
            for tb in table_bboxes
        )

        if not touches_table:
            block_lines = []
            for line in block.get("lines", []):
                line_str = _format_line(line)
                if line_str:
                    block_lines.append(line_str)
            if block_lines:
                cleaned_elements.append("\n".join(block_lines))
        else:
            # Process line-by-line so prose lines outside tb are NEVER dropped
            pending_lines: List[str] = []
            for line in block.get("lines", []):
                lx0, ly0, lx1, ly1 = line.get("bbox", (0.0, 0.0, 0.0, 0.0))
                lcx, lcy = (lx0 + lx1) / 2.0, (ly0 + ly1) / 2.0
                matched_tidx = -1
                for tidx, tb in enumerate(table_bboxes):
                    if _point_in_bbox(lcx, lcy, tb):
                        matched_tidx = tidx
                        break
                if matched_tidx >= 0:
                    if pending_lines:
                        cleaned_elements.append("\n".join(pending_lines))
                        pending_lines = []
                    if matched_tidx not in inserted_table_mds:
                        inserted_table_mds.add(matched_tidx)
                        cleaned_elements.append(accepted_tables[matched_tidx]["md"])
                else:
                    line_str = _format_line(line)
                    if line_str:
                        pending_lines.append(line_str)
            if pending_lines:
                cleaned_elements.append("\n".join(pending_lines))

    # Insert any remaining accepted tables not triggered by PyMuPDF line centers
    for tidx, tbl in enumerate(accepted_tables):
        if tidx not in inserted_table_mds:
            cleaned_elements.append(tbl["md"])
            inserted_table_mds.add(tidx)

    page_content = "\n\n".join(cleaned_elements).strip()
    is_empty_or_scanned = (len(page_content) < 40)
    return page_content, is_empty_or_scanned


def _is_indian_date_prefix(text: str) -> bool:
    """Checks if text begins with an Indian date like 1.4.2025, 01.04.2025, or 01.04.25."""
    return bool(
        re.match(
            r'^(?:0\d\.\d{1,2}|\d{1,2}\.0\d|\d{1,2}\.\d{1,2}\.(?:19|20)\d{2}\b|\d{1,2}\.\d{1,2}\.\d{2}(?:\s|$|[,\-\)]))',
            text.strip(),
        )
    )


def _sanitize_section_label(label: str) -> str:
    """Strips Markdown table debris, newlines, Indian dates, and dangling parens from section_or_standard."""
    if not label:
        return "General Study Provision"
    s = re.sub(r'\s+', ' ', label).strip()
    if "|" in s:
        s = s.split("|", 1)[0].strip()
    s = re.sub(r'\s*---+\s*', ' ', s).strip(" |:-•*,;")
    if not s or _is_indian_date_prefix(s):
        return "General Study Provision"
    if re.match(r'^[\d.\s,/-]+$', s):
        return "General Study Provision"
    # Balance or strip dangling parentheses
    while s.count("(") > s.count(")"):
        idx = s.rfind("(")
        before = s[:idx].strip()
        after = s[idx + 1:].strip()
        if not after or after.endswith(("(", ",", "-", "|")):
            s = before
        else:
            s = before if len(before) >= 4 else f"{before} {after}".strip()
    while s.count(")") > s.count("("):
        idx = s.rfind(")")
        s = (s[:idx] + s[idx + 1:]).strip()
    s = s.strip(" |:-•*,;")
    if len(s) > 80:
        s = s[:80].rsplit(" ", 1)[0].strip(" |:-•*,;(")
    return s or "General Study Provision"


def _clean_after_subtitle(raw_after: str) -> str:
    """Extracts a concise, valid heading subtitle on the same line without table/prose debris."""
    same_line = raw_after.split("\n", 1)[0].split("|", 1)[0]
    if same_line.lstrip().startswith((",", ";", "*")):
        return ""
    candidate = re.split(r'[.\-\]]', same_line)[0].strip(" :-[](),*;")
    if not candidate or len(candidate) <= 3:
        return ""
    if "|" in same_line and len(candidate) < 4:
        return ""
    # Reject raw leading punctuation or prose continuation fragments
    first_word = re.sub(r'[^a-z]', '', candidate.split(" ", 1)[0].lower())
    if not first_word or first_word in _PROSE_CONTINUATION_WORDS:
        return ""
    if re.match(r'^(?:[,;*:/]|\(\s*[,;*]|of\b)', candidate, re.I):
        return ""
    if candidate.count("(") != candidate.count(")"):
        return ""
    if len(candidate) > 50:
        candidate = candidate[:50].rsplit(" ", 1)[0].strip(" ,;-")
    return candidate


def extract_section_title(text: str) -> str:
    """Extracts sanitized statutory section, rule, or accounting standard identifier from text block."""
    stripped = text.strip()
    non_table_lines = [l for l in stripped.splitlines() if not l.lstrip().startswith("|")]
    search_text = "\n".join(non_table_lines).strip() or stripped

    # Priority 0: Topic question heading e.g. "Why do businesses go global?"
    m_q = re.search(r'^(?:Why|What|How|When|Where|Who)[ \t]+[^?\n|]{3,80}\?', search_text, re.IGNORECASE)
    if m_q:
        return _sanitize_section_label(m_q.group(0))

    # Priority 0b: Numbered syllabus heading e.g. "2.3.5 International Environment" (never dates or page breaks)
    m_num_head = re.match(
        r'^(?!0\d\.)(?!\d{1,2}\.\d{1,2}\.(?:19|20)\d{2}\b)(?!\d{1,2}\.\d{1,2}\.\d{2}(?:\s|$|[,\-\)]))'
        r'([1-9]\d*\.\d+(?:\.\d+)*)[ \t]+([A-Z"“][^\n|]{2,65})',
        search_text,
    )
    if m_num_head:
        return _sanitize_section_label(m_num_head.group(0))

    # Priority 1: Sections e.g. "Section 68", "Sec. 115BAC", "Section 135(1)" (exclude 'sub-section 1')
    m_sec = re.search(
        r'(?<!-)\b(?:SECTION|Sec\.?)\s+([0-9]+[A-Z]*(?:\s*\([0-9a-zA-Z]+\))*)',
        search_text,
        re.IGNORECASE,
    )
    if m_sec:
        sec_num = re.sub(r'\s+', '', m_sec.group(1).strip())
        after = search_text[m_sec.end():m_sec.end() + 70]
        clean_after = _clean_after_subtitle(after)
        if clean_after:
            return _sanitize_section_label(f"Section {sec_num} ({clean_after})")
        return _sanitize_section_label(f"Section {sec_num}")

    # Priority 2: Standards e.g. "Ind AS 109", "AS 2", "SA 240"
    m_std = re.search(r'\b(Ind\s+AS\s+\d+|AS\s+\d+|SA\s+\d+|SQC\s+\d+)\b', search_text, re.IGNORECASE)
    if m_std:
        std_name = re.sub(r'\s+', ' ', m_std.group(1).strip())
        after = search_text[m_std.end():m_std.end() + 60]
        clean_after = _clean_after_subtitle(after)
        if clean_after:
            return _sanitize_section_label(f"{std_name} ({clean_after})")
        return _sanitize_section_label(std_name)

    # Priority 3: Rules e.g. "Rule 17"
    m_rule = re.search(r'\bRule\s+([0-9]+[A-Z]*)\b', search_text, re.IGNORECASE)
    if m_rule:
        return _sanitize_section_label(f"Rule {m_rule.group(1).strip()}")

    # Priority 4: Illustrations / Concepts
    m_ill = re.search(r'\b(ILLUSTRATION\s+\d+)\b', search_text, re.IGNORECASE)
    if m_ill:
        return _sanitize_section_label(m_ill.group(1).title())

    # Priority 5: Major pedagogical headings
    first_line = search_text.split("\n", 1)[0].strip()
    m_head = re.match(r'^[A-Z\s,–\-]{5,50}$', first_line)
    if m_head:
        return _sanitize_section_label(m_head.group(0).strip().title())

    return "General Study Provision"


def _strip_page_markers(text: str) -> str:
    return _PAGE_MARKER_RE.sub("", text).strip()


def _body_word_count(text: str) -> int:
    return len(_strip_page_markers(text).split())


def _is_bullet_start(line: str) -> bool:
    s = line.lstrip()
    return bool(
        re.match(
            r'^(?:[♦•➢▪◦]|[-*]\s+|\([a-zA-Z0-9]{1,4}\)\s+|[a-zA-Z0-9]{1,3}\)\s+|\d{1,3}\.\s+|[ivxlcdm]+\.\s+)',
            s,
        )
    )


def _split_markdown_table_paragraph(para: str, max_words: int) -> List[str]:
    """Splits an oversized Markdown table at row boundaries while repeating the header + separator row."""
    lines = para.splitlines()
    # Preserve any leading/trailing page markers around table lines
    table_lines = [l for l in lines if l.lstrip().startswith("|")]
    marker_lines = [l for l in lines if _PAGE_MARKER_RE.fullmatch(l.strip())]
    if len(table_lines) < 3:
        return [para]

    header_row = table_lines[0]
    sep_row = table_lines[1]
    data_rows = table_lines[2:]
    header_words = len(header_row.split()) + len(sep_row.split())

    pieces: List[str] = []
    curr_rows: List[str] = [header_row, sep_row]
    curr_words = header_words

    for row in data_rows:
        rw = len(row.split())
        if len(curr_rows) > 2 and curr_words + rw > max_words:
            pieces.append("\n".join(curr_rows))
            curr_rows = [header_row, sep_row, row]
            curr_words = header_words + rw
        else:
            curr_rows.append(row)
            curr_words += rw

    if len(curr_rows) > 2:
        pieces.append("\n".join(curr_rows))

    if marker_lines and pieces:
        pieces[0] = "\n".join(marker_lines) + "\n\n" + pieces[0]
    return pieces or [para]


def _group_atomic_units(para: str) -> List[str]:
    """
    Groups a prose/bullet paragraph into atomic units so a bullet item is never split mid-sentence.
    Falls back to sentence boundaries only if a single unit exceeds max_words.
    """
    lines = para.splitlines()
    units: List[List[str]] = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if _PAGE_MARKER_RE.fullmatch(s):
            if units:
                units[-1].append(s)
            else:
                units.append([s])
        elif _is_bullet_start(s) or not units:
            units.append([line])
        else:
            units[-1].append(line)
    return ["\n".join(u) for u in units]


def _split_long_unit_at_sentences(unit: str, max_words: int) -> List[str]:
    """Splits an unusually long single prose unit at sentence boundaries (never mid-sentence)."""
    if _body_word_count(unit) <= max_words:
        return [unit]

    sentences = re.split(r'(?<=[.!?])\s+(?=[A-Z0-9(\["\'‘“♦•])', unit)
    if len(sentences) <= 1:
        # Last resort if a single run-on sentence exceeds max_words
        words = unit.split()
        out = []
        for i in range(0, len(words), max_words):
            out.append(" ".join(words[i:i + max_words]))
        return out

    pieces: List[str] = []
    curr: List[str] = []
    curr_w = 0
    for sent in sentences:
        sw = _body_word_count(sent)
        if curr and curr_w + sw > max_words:
            pieces.append(" ".join(curr))
            curr = [sent]
            curr_w = sw
        else:
            curr.append(sent)
            curr_w += sw
    if curr:
        pieces.append(" ".join(curr))
    return pieces


def _split_oversized_block(block_text: str, target_words: int, max_words: int) -> List[str]:
    """
    Splits a block exceeding target_words + 80 along paragraphs, table rows (repeating header),
    atomic bullet units, and sentence boundaries so every resulting piece has <= max_words body words.
    """
    paragraphs = [p.strip() for p in block_text.split("\n\n") if p.strip()]
    atomic_paras: List[str] = []

    for p in paragraphs:
        if _body_word_count(p) <= max_words:
            atomic_paras.append(p)
            continue

        # Check if Markdown table
        p_lines = [l for l in p.splitlines() if l.strip()]
        if any(l.lstrip().startswith("|") for l in p_lines) and any(re.match(r'^\|\s*---', l.lstrip()) for l in p_lines):
            atomic_paras.extend(_split_markdown_table_paragraph(p, max_words))
        else:
            units = _group_atomic_units(p)
            for u in units:
                if _body_word_count(u) <= max_words:
                    atomic_paras.append(u)
                else:
                    atomic_paras.extend(_split_long_unit_at_sentences(u, max_words))

    soft_limit = min(max_words, target_words + 50)
    pieces: List[str] = []
    curr_parts: List[str] = []
    curr_words = 0

    for p in atomic_paras:
        pw = _body_word_count(p)
        limit = max_words if not curr_parts else soft_limit
        # Allow a single non-table unit to fill up to max_words cleanly without creating tiny fragments
        if curr_parts and curr_words + pw > limit:
            pieces.append("\n\n".join(curr_parts))
            curr_parts = [p]
            curr_words = pw
        else:
            curr_parts.append(p)
            curr_words += pw

    if curr_parts:
        pieces.append("\n\n".join(curr_parts))
    return pieces


def _merge_tiny_stubs(blocks: List[str], min_body_words: int = 30, max_body_words: int = 750) -> List[str]:
    """
    Merges tiny stubs (< min_body_words, excluding [Subject | ...] prefix and page markers)
    forward into the next chunk, or backward into the previous chunk at EOF.
    """
    if not blocks:
        return []

    work = [b for b in blocks if _body_word_count(b) > 0]
    merged: List[str] = []
    i = 0

    while i < len(work):
        blk = work[i]
        bw = _body_word_count(blk)
        if bw < min_body_words:
            if i + 1 < len(work):
                nxt = work[i + 1]
                if bw + _body_word_count(nxt) <= max_body_words:
                    work[i + 1] = f"{blk}\n\n{nxt}"
                    i += 1
                    continue
                elif merged and _body_word_count(merged[-1]) + bw <= max_body_words:
                    merged[-1] = f"{merged[-1]}\n\n{blk}"
                    i += 1
                    continue
                else:
                    # Merge forward and re-split cleanly if combined > max_body_words
                    combined = f"{blk}\n\n{nxt}"
                    resplit = _split_oversized_block(combined, max_body_words, max_body_words)
                    work[i + 1:i + 2] = resplit
                    i += 1
                    continue
            else:
                # EOF stub: merge backward into last emitted chunk
                if merged:
                    combined = f"{merged[-1]}\n\n{blk}"
                    if _body_word_count(combined) <= max_body_words:
                        merged[-1] = combined
                    else:
                        resplit = _split_oversized_block(combined, max_body_words, max_body_words)
                        merged[-1:] = resplit
                else:
                    merged.append(blk)
                i += 1
                continue

        merged.append(blk)
        i += 1

    return merged


def chunk_continuous_document(
    cleaned_pages: List[Tuple[int, str]],
    doc_name: str,
    course: str = "CA",
    level: str = "Inter",
    subject: str = "General",
    target_words: int = 400,
    overlap_words: int = 70
) -> List[Dict[str, Any]]:
    """
    Concatenates cleaned pages continuously across page breaks and splits along ICAI
    structural boundaries with recursive fallback, preserving tables and bulleted lists,
    capping chunks at 800 total words and merging tiny stubs (<30 body words).
    """
    if not cleaned_pages:
        return []

    max_body_words = 740
    max_total_words = 800

    # Build continuous text stream with page markers
    continuous_fragments = []
    for page_num, text in cleaned_pages:
        if not text.strip():
            continue
        continuous_fragments.append(f"\n\n<!-- PAGE_MARKER: {page_num} -->\n\n{text}")

    full_continuous_text = "".join(continuous_fragments)
    if not full_continuous_text.strip():
        return []

    # Detect Chapter Title if available in first 3 pages
    chapter_name = ""
    for _, p_text in cleaned_pages[:3]:
        m_ch = re.search(r'\bCHAPTER\s*([0-9IVXLCDM]+)?\s*[\n:]?\s*([A-Z\s,–\-]{4,50})', p_text)
        if m_ch:
            ch_num = m_ch.group(1) or ""
            ch_title = re.sub(r'\s+', ' ', m_ch.group(2)).strip().title()
            chapter_name = f"Chapter {ch_num}: {ch_title}".strip()
            break

    # ICAI structural boundary pattern (date-safe, hyphen-safe, avoids lowercase mid-sentence 'section')
    structural_split_pattern = (
        r'(?=(?:'
        r'(?:^|\n)(?<!-)(?:SECTION|Section|Sec\.)[ \t]+[0-9]+[A-Z]*\b|'
        r'(?:^|\n)(?i:SUB-SECTION)[ \t]*\([0-9a-zA-Z]+\)|'
        r'(?:^|\n)(?i:PROVISO)\b|'
        r'(?:^|\n)(?i:EXPLANATION)[ \t]*\d*\b|'
        r'(?:^|\n)(?i:ILLUSTRATION)[ \t]+\d+\b|'
        r'(?:^|\n)(?:SA|AS|Ind[ \t]+AS)[ \t]+\d+\b|'
        r'(?:^|\n)Rule[ \t]+\d+\b|'
        r'(?:^|\n)(?i:CHAPTER)[ \t]+\d+\b|'
        r'(?:^|\n)(?i:UNIT)[ \t]+\d+\b|'
        r'(?:^|\n)(?!0\d\.)(?!\d{1,2}\.\d{1,2}\.(?:19|20)\d{2}\b)(?!\d{1,2}\.\d{1,2}\.\d{2}(?:\s|$|[,\-\)]))[1-9]\d*\.\d+(?:\.\d+)*[ \t]+[A-Z"“]|'
        r'(?:^|\n)(?i:Why|What|How|When|Where|Who)[ \t]+[^?\n]+\?[ \t]*(?:\n|$)|'
        r'(?:^|\n)(?i:Characteristics of a global business)\b|'
        r'(?:^|\n)(?i:Developing internationally)\b'
        r'))'
    )

    structural_blocks = re.split(structural_split_pattern, full_continuous_text)
    refined_blocks: List[str] = []

    for block in structural_blocks:
        b_clean = block.strip()
        if not b_clean:
            continue
        if _body_word_count(b_clean) <= target_words + 80:
            refined_blocks.append(b_clean)
        else:
            refined_blocks.extend(_split_oversized_block(b_clean, target_words, max_body_words))

    # Merge tiny stubs (<30 body words) forward (backward if EOF)
    refined_blocks = _merge_tiny_stubs(refined_blocks, min_body_words=30, max_body_words=max_body_words)

    # Convert refined blocks into chunks with rich metadata & strict <= 800 total words cap
    chunks: List[Dict[str, Any]] = []
    safe_doc = re.sub(r'[^a-zA-Z0-9_]', '_', doc_name)
    current_page = cleaned_pages[0][0] if cleaned_pages else 1

    # Expand any edge-case block where prefix pushes total words over 800
    final_blocks: List[str] = []
    for blk in refined_blocks:
        cleaned_blk = _strip_page_markers(blk)
        if not cleaned_blk:
            continue
        est_sec = extract_section_title(cleaned_blk)
        est_prefix = f"[{subject} | {doc_name} | {est_sec} (Pages 999-999)]"
        allowed_body = max_total_words - len(est_prefix.split()) - 2
        if len(cleaned_blk.split()) > allowed_body:
            final_blocks.extend(_split_oversized_block(blk, allowed_body, allowed_body))
        else:
            final_blocks.append(blk)

    for idx, block_text in enumerate(final_blocks):
        marker_matches = list(_PAGE_MARKER_RE.finditer(block_text))
        if marker_matches:
            first_m = marker_matches[0]
            before_first = re.sub(r'\s+', '', block_text[:first_m.start()])
            first_page_num = int(first_m.group(1))
            last_page_num = int(marker_matches[-1].group(1))
            page_start = current_page if before_first else first_page_num
            page_end = max(page_start, last_page_num)
            current_page = last_page_num
        else:
            page_start = current_page
            page_end = current_page

        cleaned_block = _strip_page_markers(block_text)
        if not cleaned_block:
            continue

        section_standard = extract_section_title(cleaned_block)
        page_str = f"Page {page_start}" if page_start == page_end else f"Pages {page_start}-{page_end}"
        section_label = f"{section_standard} ({page_str})"

        chunk_id = f"{safe_doc}_c{idx+1:04d}"
        prefix = f"[{subject} | {doc_name} | {section_label}]"
        full_content = f"{prefix}\n{cleaned_block}"

        chunk_obj = {
            "id": chunk_id,
            "doc_name": doc_name,
            "course": course,
            "level": level,
            "subject": subject,
            "chapter": chapter_name,
            "section": section_label,
            "section_or_standard": section_standard,
            "page_start": page_start,
            "page_end": page_end,
            "content": full_content,
        }
        chunks.append(chunk_obj)

    return chunks


def is_toc_file(doc_name: str, chapter_name: str = "") -> bool:
    """Checks if a document or chapter name corresponds to an ICAI TOC / Initial Pages file."""
    name = (doc_name or "").lower()
    ch = (chapter_name or "").lower()
    return (
        name.endswith("-ip.pdf")
        or "-ip." in name
        or "initial pages" in ch
        or "preface" in name
        or "preface" in ch
        or "index" in name
        or "index" in ch
    )


def extract_chunks_from_pdf_stream(
    pdf_source: Union[str, bytes, io.BytesIO],
    doc_name: str,
    subject: str = "General",
    course: str = "CA",
    level: str = "Inter",
    skip_toc: bool = True
) -> Tuple[int, List[Dict[str, Any]], bool]:
    """
    Unified entry point for PDF parsing and chunking.
    Accepts file path, bytes, or BytesIO stream.
    Skips TOC / Initial Pages files when skip_toc=True.
    Returns (total_pages, chunks, needs_ocr).
    """
    if skip_toc and is_toc_file(doc_name):
        return 0, [], False

    # 1. Extract tables map via pdfplumber
    tables_map = extract_tables_map(pdf_source)

    # 2. Extract layout-aware cleaned pages via PyMuPDF
    if isinstance(pdf_source, bytes):
        doc = pymupdf.open(stream=pdf_source, filetype="pdf")
    elif isinstance(pdf_source, io.BytesIO):
        pdf_source.seek(0)
        doc = pymupdf.open(stream=pdf_source.read(), filetype="pdf")
    else:
        doc = pymupdf.open(pdf_source)

    total_pages = len(doc)
    cleaned_pages: List[Tuple[int, str]] = []
    has_scanned_page = False

    for pno in range(total_pages):
        page = doc[pno]
        page_tables = tables_map.get(pno + 1, [])
        page_text, is_scanned = clean_page_text_pymupdf(page, pno + 1, page_tables)
        if is_scanned:
            has_scanned_page = True
        cleaned_pages.append((pno + 1, page_text))

    # 3. Continuous cross-page chunking
    chunks = chunk_continuous_document(
        cleaned_pages=cleaned_pages,
        doc_name=doc_name,
        course=course,
        level=level,
        subject=subject,
    )

    return total_pages, chunks, has_scanned_page
