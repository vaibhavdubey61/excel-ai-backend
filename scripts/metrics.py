"""
scripts/metrics.py

Shared Verbatim Grounding Metrics for CA AI Coach Evaluation:
1. quote_verbatim_rate:
   Share of quoted segments (>= 4 words) in Section 1 found verbatim in the retrieved chunks
   (normalized for whitespace, case, smart/straight quotes, markdown */_, and footnote tags [^1]).
2. quoted_word_share:
   Percentage of Section 1 total words that appear inside verified verbatim quotes.
"""
import re
from typing import List, Dict, Any, Optional

def normalize_text(text: str) -> str:
    """
    Normalizes text for robust verbatim matching:
    - Smart quotes to straight quotes (both single and double)
    - Strips footnote tags e.g. [^1], [1], [^a]
    - Strips markdown formatting (*, _, #, `, >)
    - Lowercases text
    - Collapses all whitespace (newlines, tabs, multiple spaces) to a single space
    """
    if not text:
        return ""
    # Smart quotes to straight quotes
    t = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    # Footnote references e.g. [^1], [^12], [1]
    t = re.sub(r'\[\^?\w+\]', '', t)
    # Strip markdown syntax symbols
    t = re.sub(r'[*_#`]', '', t)
    # Lowercase
    t = t.lower()
    # Normalize whitespace
    t = re.sub(r'\s+', ' ', t).strip()
    return t

def extract_section1(text: str) -> str:
    """Extracts content between Section 1 and Section 2 headers."""
    m = re.search(r'(?:###\s*)?Section 1[^\n]*\n([\s\S]*?)(?:(?:###\s*)?Section 2|\Z)', text, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return text[:len(text)//2]

def extract_quoted_segments(section1_text: str, min_words: int = 4) -> List[str]:
    """
    Extracts quoted segments from Section 1:
    - Text inside quotation marks: "..." or “...”
    - Blockquote lines: lines starting with >
    - Single quote segments: '...' or ‘...’
    Returns empty list if no explicit quoted segments exist.
    """
    segments = []
    # 1. Double quotes
    for m in re.finditer(r'["“]([^"”\n]+)["”]', section1_text):
        s = m.group(1).strip()
        if len(s.split()) >= min_words and s not in segments:
            segments.append(s)

    # 2. Blockquotes
    for line in section1_text.splitlines():
        line = line.strip()
        if line.startswith(">"):
            bq = line.lstrip("> ").strip()
            if len(bq.split()) >= min_words and bq not in segments:
                segments.append(bq)

    # 3. Single quotes (if no double quotes or blockquotes found)
    if not segments:
        for m in re.finditer(r"['‘]([^'’\n]+)['’]", section1_text):
            s = m.group(1).strip()
            if len(s.split()) >= min_words and s not in segments:
                segments.append(s)

    return segments

def quote_verbatim_rate(section1_text: str, chunks_text: str, min_words: int = 4) -> Optional[float]:
    """
    Share of quoted segments (>= 4 words) in Section 1 found verbatim in the retrieved chunks.
    Returns None (n/a) if Section 1 contains zero quoted segments.
    """
    quotes = extract_quoted_segments(section1_text, min_words=min_words)
    if not quotes:
        return None
    if not chunks_text:
        return 0.0

    norm_chunks = normalize_text(chunks_text)
    verified = 0
    for q in quotes:
        norm_q = normalize_text(q).strip(" .,;:!?-")
        if norm_q and norm_q in norm_chunks:
            verified += 1
    return round((verified / len(quotes)) * 100.0, 2)

def quoted_word_share(section1_text: str, chunks_text: str, min_words: int = 4) -> float:
    """
    Percentage of Section 1 total words that appear inside verified verbatim quotes.
    """
    if not section1_text or not chunks_text:
        return 0.0

    norm_sec1 = normalize_text(section1_text)
    total_words = len(norm_sec1.split())
    if total_words == 0:
        return 0.0

    quotes = extract_quoted_segments(section1_text, min_words=min_words)
    norm_chunks = normalize_text(chunks_text)

    verified_words = 0
    for q in quotes:
        norm_q = normalize_text(q).strip(" .,;:!?-")
        if norm_q and norm_q in norm_chunks:
            verified_words += len(norm_q.split())

    share = round((verified_words / total_words) * 100.0, 2)
    return min(100.0, share)

def compute_all_metrics(section1_text: str, chunks_text: str, min_words: int = 4) -> Dict[str, Any]:
    quotes = extract_quoted_segments(section1_text, min_words=min_words)
    rate = quote_verbatim_rate(section1_text, chunks_text, min_words=min_words)
    share = quoted_word_share(section1_text, chunks_text, min_words=min_words)
    return {
        "quote_verbatim_rate": rate,
        "quoted_word_share": share,
        "total_quotes": len(quotes)
    }
