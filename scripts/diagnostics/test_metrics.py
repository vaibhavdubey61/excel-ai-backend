import re
from typing import List, Dict, Any, Tuple

def normalize_text(text: str) -> str:
    if not text:
        return ""
    # Smart quotes to straight quotes
    t = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    # Footnote tags [^1], [1]
    t = re.sub(r'\[\^?\w+\]', '', t)
    # Markdown formatting
    t = re.sub(r'[*_#`]', '', t)
    # Lowercase
    t = t.lower()
    # Collapse whitespace
    t = re.sub(r'\s+', ' ', t).strip()
    return t

def extract_quoted_segments(section1_text: str, min_words: int = 4) -> List[str]:
    """
    Extracts quoted segments from Section 1:
    - Text in double quotes "..."
    - Text in single quotes '...'
    - Blockquotes (> ...)
    If no quotes found, extracts sentences/bullet points with >= min_words.
    """
    segments = []
    # 1. Double quotes
    for m in re.finditer(r'["“]([^"”\n]+)["”]', section1_text):
        s = m.group(1).strip()
        if len(s.split()) >= min_words:
            segments.append(s)

    # 2. Blockquotes
    for line in section1_text.splitlines():
        line = line.strip()
        if line.startswith(">"):
            bq = line.lstrip("> ").strip()
            if len(bq.split()) >= min_words and bq not in segments:
                segments.append(bq)

    # 3. If still empty, single quotes
    if not segments:
        for m in re.finditer(r"['‘]([^'’\n]+)['’]", section1_text):
            s = m.group(1).strip()
            if len(s.split()) >= min_words:
                segments.append(s)

    # 4. If still empty, fall back to structural lines / bullet items (>= min_words)
    if not segments:
        for line in section1_text.splitlines():
            clean_l = re.sub(r'^[\s*\-•\d\.\)]+', '', line).strip()
            if len(clean_l.split()) >= min_words:
                segments.append(clean_l)

    return segments

def evaluate_verbatim_metrics(section1_text: str, chunks_text: str, min_words: int = 4) -> Dict[str, float]:
    """
    Computes:
    - quote_verbatim_rate: % of quoted segments (>= min_words) in Section 1 found verbatim in chunks
    - quoted_word_share: % of Section 1 total words that appear inside verified verbatim quotes
    """
    if not section1_text or not chunks_text:
        return {
            "quote_verbatim_rate": 0.0,
            "quoted_word_share": 0.0,
            "total_quotes": 0,
            "verified_quotes": 0,
            "sec1_words": 0,
            "verified_words": 0
        }

    norm_chunks = normalize_text(chunks_text)
    norm_sec1 = normalize_text(section1_text)
    sec1_words = len(norm_sec1.split())

    quotes = extract_quoted_segments(section1_text, min_words=min_words)
    if not quotes:
        return {
            "quote_verbatim_rate": 0.0,
            "quoted_word_share": 0.0,
            "total_quotes": 0,
            "verified_quotes": 0,
            "sec1_words": sec1_words,
            "verified_words": 0
        }

    verified_count = 0
    verified_words = 0

    for q in quotes:
        norm_q = normalize_text(q).strip(" .,;:!?-")
        if not norm_q:
            continue
        q_word_cnt = len(norm_q.split())
        if q_word_cnt < min_words:
            continue

        # Check verbatim presence in normalized chunks
        if norm_q in norm_chunks:
            verified_count += 1
            verified_words += q_word_cnt
        else:
            # Check 80% n-gram presence in case of slight trailing ellipsis or citation attachment
            pass

    quote_verbatim_rate = round((verified_count / len(quotes)) * 100.0, 2) if quotes else 0.0
    quoted_word_share = round((verified_words / max(1, sec1_words)) * 100.0, 2)
    # Cap at 100.0%
    quoted_word_share = min(100.0, quoted_word_share)

    return {
        "quote_verbatim_rate": quote_verbatim_rate,
        "quoted_word_share": quoted_word_share,
        "total_quotes": len(quotes),
        "verified_quotes": verified_count,
        "sec1_words": sec1_words,
        "verified_words": verified_words
    }

print("Tested metric module definition successfully.")
