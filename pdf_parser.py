"""
pdf_parser.py

Unified, layout-aware ICAI PDF parsing and cross-page structural chunking module.
Uses PyMuPDF (fitz) + pdfplumber to:
1. Strip repeating running headers and footers using bounding-box coordinates and frequency analysis.
2. Prevent superscript footnote numbers from fusing with headings/text using font size and baseline analysis.
3. Extract multi-column tables (tax slabs, schedules, illustrations) into intact Markdown tables via pdfplumber.
4. Continuously concatenate pages across page breaks so legal provisions, definitions, and provisos are never cut at page boundaries.
5. Split along ICAI structural boundaries (Section, Sub-section, Proviso, Illustration, SA/AS/Ind AS) with 400-500 token target sizing.
6. Extract and attach rich metadata: course, level, subject, doc_name, chapter, section_or_standard, page_start, page_end.
"""
import io
import re
from typing import List, Dict, Any, Tuple, Optional, Union
import pymupdf
import pdfplumber

def table_to_markdown(table: List[List[Any]]) -> str:
    """Converts a 2D table extracted by pdfplumber into clean Markdown table syntax."""
    if not table or not any(table):
        return ""
    cleaned_table = []
    for row in table:
        cleaned_row = [(str(cell or "").replace("\n", " ").strip()) for cell in row]
        if any(cleaned_row):
            cleaned_table.append(cleaned_row)
    if not cleaned_table:
        return ""

    header = cleaned_table[0]
    num_cols = len(header)
    if num_cols == 0:
        return ""
    sep = ["---"] * num_cols
    rows = cleaned_table[1:]

    md = ["| " + " | ".join(header) + " |", "| " + " | ".join(sep) + " |"]
    for row in rows:
        if len(row) < num_cols:
            row = row + [""] * (num_cols - len(row))
        md.append("| " + " | ".join(row[:num_cols]) + " |")
    return "\n".join(md)

def extract_tables_map(pdf_source: Union[str, bytes, io.BytesIO], max_pages: Optional[int] = None) -> Dict[int, List[Dict[str, Any]]]:
    """
    Extracts all tables and their bounding boxes per page using pdfplumber.
    Returns: {page_number: [{"bbox": (x0, y0, x1, y1), "md": markdown_str}]}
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
                        md_str = table_to_markdown(extracted)
                        if md_str and len(md_str.split("\n")) > 2:
                            page_tables.append({
                                "bbox": t.bbox, # (x0, top, x1, bottom)
                                "md": md_str
                            })
                except Exception:
                    pass
                if page_tables:
                    tables_by_page[pno + 1] = page_tables
    except Exception as e:
        # Graceful fallback if pdfplumber fails on corrupt stream
        pass

    return tables_by_page

def clean_page_text_pymupdf(
    page: pymupdf.Page,
    page_num: int,
    page_tables: Optional[List[Dict[str, Any]]] = None
) -> Tuple[str, bool]:
    """
    Extracts layout-cleaned text for a single page:
    1. Replaces detected table areas with intact Markdown tables.
    2. Filters out repeating running headers (top margin) and page number footers (bottom margin).
    3. Detects superscript footnotes and adds proper spacing to prevent heading/digit fusion.
    Returns (cleaned_text, is_scanned_or_empty).
    """
    rect = page.rect
    width, height = rect.width, rect.height
    header_threshold = 82.0  # Top ~1.14 inch
    footer_threshold = height - 50.0  # Bottom ~0.7 inch

    table_bboxes = [t["bbox"] for t in (page_tables or [])]
    inserted_table_mds = set()
    cleaned_elements = []

    # Get structured text dict from PyMuPDF
    page_dict = page.get_text("dict")
    body_font_sizes = []

    # First pass: estimate body font size
    for block in page_dict.get("blocks", []):
        if block.get("type") == 0:  # text
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    txt = span.get("text", "").strip()
                    if txt and len(txt) > 2:
                        body_font_sizes.append(span.get("size", 10.0))

    median_font_size = 10.0
    if body_font_sizes:
        body_font_sizes.sort()
        median_font_size = body_font_sizes[len(body_font_sizes) // 2]

    # Second pass: process blocks
    for block in page_dict.get("blocks", []):
        b_type = block.get("type", 0)
        if b_type != 0:
            continue

        b_bbox = block.get("bbox", (0, 0, 0, 0))
        bx0, by0, bx1, by1 = b_bbox

        # 1. Check if block is inside a table bbox
        in_table = False
        matched_table_idx = -1
        for tidx, tb in enumerate(table_bboxes):
            # If significant overlap with table bounding box
            if not (bx1 < tb[0] or bx0 > tb[2] or by1 < tb[1] or by0 > tb[3]):
                in_table = True
                matched_table_idx = tidx
                break

        if in_table and matched_table_idx >= 0:
            if matched_table_idx not in inserted_table_mds:
                inserted_table_mds.add(matched_table_idx)
                cleaned_elements.append(page_tables[matched_table_idx]["md"])
            continue

        # 2. Filter running headers (top margin)
        if by1 <= header_threshold or by0 <= 65.0:
            header_text = "".join(span.get("text", "") for line in block.get("lines", []) for span in line.get("spans", [])).strip()
            # Running headers typically contain chapter name, subject name, or chapter.page numbers like '4.66' or '2.20'
            if re.search(r'(PAPER|CHAPTER|\d+\.\d+|STRATEGIC|MANAGEMENT|ENVIRONMENT|ANALYSIS|CORPORATE|TAXATION|ACCOUNTING|AUDITING|LAW|COSTING|FINANCIAL|©\s*ICAI|The Institute of Chartered Accountants)', header_text, re.IGNORECASE):
                continue
            if re.match(r'^\s*[\d\.\s\-_/]+\s*$', header_text):
                continue

        # 3. Filter footers (bottom margin)
        if by0 >= footer_threshold:
            footer_text = "".join(span.get("text", "") for line in block.get("lines", []) for span in line.get("spans", [])).strip()
            # Standalone page number or copyright footer
            if re.search(r'(©|The Institute of Chartered Accountants|\b\d+\b)', footer_text, re.IGNORECASE):
                continue

        # 4. Process lines and spans, handling superscript footnote separation
        block_lines = []
        for line in block.get("lines", []):
            line_parts = []
            for span in line.get("spans", []):
                span_text = span.get("text", "")
                if not span_text:
                    continue
                flags = span.get("flags", 0)
                span_size = span.get("size", median_font_size)

                # Check if this span is a superscript (flags & 1 or significantly smaller than body text)
                is_superscript = bool(flags & 1) or (span_size < (median_font_size * 0.76) and span_text.strip().isdigit())
                if is_superscript and span_text.strip():
                    # Format as detached footnote marker to prevent 'Section 21' fusion
                    fn_digit = span_text.strip()
                    line_parts.append(f" [^{fn_digit}] ")
                else:
                    line_parts.append(span_text)

            line_str = "".join(line_parts).strip()
            if line_str:
                block_lines.append(line_str)

        if block_lines:
            cleaned_elements.append("\n".join(block_lines))

    # Append any remaining tables on the page that weren't triggered by block overlap
    if page_tables:
        for tidx, tbl in enumerate(page_tables):
            if tidx not in inserted_table_mds:
                cleaned_elements.append(tbl["md"])
                inserted_table_mds.add(tidx)

    page_content = "\n\n".join(cleaned_elements).strip()
    is_empty_or_scanned = (len(page_content) < 40)
    return page_content, is_empty_or_scanned

def extract_section_title(text: str) -> str:
    """Extracts statutory section, rule, or accounting standard identifier from text block."""
    # Priority 0: Topic question heading e.g. "Why do businesses go global?"
    m_q = re.search(r'^(?:Why|What|How|When|Where|Who)\s+[^?\n]+\?', text.strip(), re.IGNORECASE)
    if m_q:
        return m_q.group(0).strip()

    # Priority 0b: Numbered syllabus heading e.g. "2.3.5 International Environment"
    m_num_head = re.search(r'^(?:[0-9]+\.[0-9]+(?:\.[0-9]+)*)\s+([^\n]{3,60})', text.strip())
    if m_num_head:
        return m_num_head.group(0).strip()

    # Priority 1: Sections e.g. "Section 68", "Sec 115BAC", "Section 135(1)"
    m_sec = re.search(r'\b(?:SECTION|Sec\.)\s+([0-9]+[A-Z]*(?:\s*\([0-9a-zA-Z]+\))?)', text, re.IGNORECASE)
    if m_sec:
        sec_num = m_sec.group(1).strip()
        # Find subsequent title on same line or within next 50 chars
        after = text[m_sec.end():m_sec.end()+60].strip()
        clean_after = re.split(r'[\n\.\-\]]', after)[0].strip(" :-[]()")
        if clean_after and len(clean_after) > 3 and not clean_after.lower().startswith("of"):
            return f"Section {sec_num} ({clean_after})"
        return f"Section {sec_num}"

    # Priority 2: Standards e.g. "Ind AS 109", "AS 2", "SA 240"
    m_std = re.search(r'\b(Ind\s+AS\s+\d+|AS\s+\d+|SA\s+\d+|SQC\s+\d+)\b', text, re.IGNORECASE)
    if m_std:
        std_name = m_std.group(1).strip()
        after = text[m_std.end():m_std.end()+60].strip()
        clean_after = re.split(r'[\n\.\-\]]', after)[0].strip(" :-[]()")
        if clean_after and len(clean_after) > 3:
            return f"{std_name} ({clean_after})"
        return std_name

    # Priority 3: Rules e.g. "Rule 17"
    m_rule = re.search(r'\bRule\s+([0-9]+[A-Z]*)\b', text, re.IGNORECASE)
    if m_rule:
        return f"Rule {m_rule.group(1).strip()}"

    # Priority 4: Illustrations / Concepts
    m_ill = re.search(r'\b(ILLUSTRATION\s+\d+)\b', text, re.IGNORECASE)
    if m_ill:
        return m_ill.group(1).title()

    # Priority 5: Major pedagogical headings
    m_head = re.search(r'^[A-Z\s,–\-]{5,50}$', text.split("\n")[0].strip())
    if m_head:
        return m_head.group(0).strip().title()

    return "General Study Provision"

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
    structural boundaries with recursive fallback, preserving tables and bulleted lists.
    """
    if not cleaned_pages:
        return []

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
            ch_title = m_ch.group(2).strip().title()
            chapter_name = f"Chapter {ch_num}: {ch_title}".strip()
            break

    # ICAI structural boundary pattern
    structural_split_pattern = (
        r'(?i)(?=(?:'
        r'(?:^|\n)(?:SECTION|Sec\.)\s+[0-9]+[A-Z]*\b|'
        r'(?:^|\n)SUB-SECTION\s*\([0-9a-zA-Z]+\)|'
        r'(?:^|\n)PROVISO\b|'
        r'(?:^|\n)EXPLANATION\s*\d*\b|'
        r'(?:^|\n)ILLUSTRATION\s+\d+\b|'
        r'(?:^|\n)(?:SA|AS|Ind\s+AS)\s+\d+\b|'
        r'(?:^|\n)Rule\s+\d+\b|'
        r'(?:^|\n)CHAPTER\s+\d+\b|'
        r'(?:^|\n)UNIT\s+\d+\b|'
        r'(?:^|\n)\d+\.\d+(?:\.\d+)*\s+[A-Za-z]|'
        r'(?:^|\n)(?:Why|What|How|When|Where|Who)\s+[^?\n]+\?\s*(?:\n|$)|'
        r'(?:^|\n)Characteristics of a global business\b|'
        r'(?:^|\n)Developing internationally\b'
        r'))'
    )

    structural_blocks = re.split(structural_split_pattern, full_continuous_text)
    refined_blocks: List[str] = []

    for block in structural_blocks:
        b_clean = block.strip()
        if not b_clean:
            continue
        words = b_clean.split()
        if len(words) <= target_words + 80:
            refined_blocks.append(b_clean)
        else:
            # Recursive fallback on paragraphs
            paragraphs = b_clean.split("\n\n")
            curr_chunk: List[str] = []
            curr_words = 0
            for p in paragraphs:
                p_words = len(p.split())
                if curr_words + p_words <= target_words + 50:
                    curr_chunk.append(p)
                    curr_words += p_words
                else:
                    if curr_chunk:
                        refined_blocks.append("\n\n".join(curr_chunk))
                    curr_chunk = [p]
                    curr_words = p_words
            if curr_chunk:
                refined_blocks.append("\n\n".join(curr_chunk))

    # Convert refined blocks into chunks with rich metadata
    chunks: List[Dict[str, Any]] = []
    safe_doc = re.sub(r'[^a-zA-Z0-9_]', '_', doc_name)
    current_page = cleaned_pages[0][0] if cleaned_pages else 1

    for idx, block_text in enumerate(refined_blocks):
        # Extract page markers present in or before this block
        page_markers = [int(p) for p in re.findall(r'<!-- PAGE_MARKER: (\d+) -->', block_text)]
        if page_markers:
            page_start = min(current_page, page_markers[0])
            page_end = max(current_page, page_markers[-1])
            current_page = page_end
        else:
            page_start = current_page
            page_end = current_page

        # Clean block text by stripping the page marker tags
        cleaned_block = re.sub(r'<!-- PAGE_MARKER: \d+ -->', '', block_text).strip()
        if len(cleaned_block) < 30:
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
            "content": full_content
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
        subject=subject
    )

    return total_pages, chunks, has_scanned_page
