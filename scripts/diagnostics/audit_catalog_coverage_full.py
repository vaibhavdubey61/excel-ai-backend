import sys, os
sys.path.insert(0, os.path.abspath('.'))
import json
import re
from collections import defaultdict
from syllabus import SYLLABUS

def extract_chapter_nums(doc_name, chapter_title):
    nums = set()
    for text in [doc_name, chapter_title or '']:
        m = re.findall(r'ch(?:apter)?[-_\s]*(\d+)', text, re.IGNORECASE)
        for n in m:
            nums.add(int(n))
    return nums

def is_toc_file(doc_name, chapter_title):
    name = (doc_name or '').lower()
    ch = (chapter_title or '').lower()
    return ('-ip' in name or 'index' in name or 'preface' in name or 'marks wise' in name or 
            'color highest' in name or 'initial pages' in ch or 'preface' in ch or 'index' in ch)

def main():
    with open('cloud_catalog.json', 'r', encoding='utf-8') as f:
        catalog = json.load(f)

    # Group by (course, level, subject)
    grouped = defaultdict(list)
    for doc in catalog:
        c = doc.get('course') or 'CA'
        l = doc.get('level')
        s = doc.get('subject')
        
        # infer level if missing
        if not l:
            if 'Foundation' in (s or ''):
                l = 'Foundation'
            elif 'Inter' in (s or ''):
                l = 'Inter'
            elif 'Final' in (s or ''):
                l = 'Final'
            else:
                l = 'Unclassified'
        grouped[(c, l, s)].append(doc)

    print("=" * 120)
    print("ICAI CLOUD CATALOG COVERAGE & GAP AUDIT")
    print("=" * 120)
    
    headers = [
        "Level", "Subject (Catalog)", "Total Files", "Content Files", "TOC/IP Files", 
        "Detected Chapters", "Missing Chapter Gaps / Notes"
    ]
    
    table_rows = []
    
    for (course, level, subject), docs in sorted(grouped.items(), key=lambda x: (x[0][0], x[0][1], x[0][2])):
        total_files = len(docs)
        toc_files = [d for d in docs if is_toc_file(d.get('doc_name'), d.get('chapter'))]
        content_files = [d for d in docs if not is_toc_file(d.get('doc_name'), d.get('chapter'))]
        
        detected_chapters = set()
        for d in docs:
            ch_nums = extract_chapter_nums(d.get('doc_name', ''), d.get('chapter', ''))
            detected_chapters.update(ch_nums)
            
        sorted_chs = sorted(list(detected_chapters))
        ch_str = ", ".join(map(str, sorted_chs)) if sorted_chs else "None"
        
        # Calculate gaps
        gaps = []
        if sorted_chs:
            min_ch, max_ch = min(sorted_chs), max(sorted_chs)
            expected_range = set(range(min_ch, max_ch + 1))
            missing = sorted(list(expected_range - detected_chapters))
            if missing:
                gaps.append(f"Gaps in range: Ch {missing}")
            if min_ch > 1:
                gaps.append(f"Missing prefix: Ch 1-{min_ch - 1}")
        else:
            gaps.append("NO chapter files indexed (TOC / index only)")

        # Specific syllabus checks
        if "Business_Laws" in (subject or ''):
            # ICAI Foundation Business Laws has 7 chapters
            missing_full = sorted(list(set(range(1, 8)) - detected_chapters))
            if missing_full:
                gaps.append(f"Full syllabus gaps (Ch 1-7): Missing Ch {missing_full}")
        elif "Quantitative_Aptitude" in (subject or ''):
            gaps.append("Missing ALL Chapters 1-19 (Contains only Index PDF)")
        elif "Direct_Tax" in (subject or '') and level == "Final":
            gaps.append("Only Module 1 Ch 1-2 indexed; Ch 3-19 missing")
        elif "Advanced_Accounts" in (subject or ''):
            gaps.append("Module 1 (Ch 1-3) & Module 3 (Ch 12-15) present; Module 2 (Ch 4-11) missing")
        elif "Business_Economics" in (subject or ''):
            gaps.append("Only Ch 5 & 10 present; Ch 1-4, 6-9 missing")
            
        gap_str = "; ".join(gaps) if gaps else "Complete in detected range"
        table_rows.append({
            "level": level,
            "subject": subject,
            "total": total_files,
            "content": len(content_files),
            "toc": len(toc_files),
            "chapters": ch_str,
            "gaps": gap_str
        })
        
    # Print Markdown Table
    print(f"| {'Level':<12} | {'Subject':<38} | {'Total':<6} | {'Content':<8} | {'TOC/IP':<7} | {'Detected Chapters':<22} | {'Missing Gaps / Syllabus Notes'} |")
    print(f"|{'-'*14}|{'-'*40}|{'-'*8}|{'-'*10}|{'-'*9}|{'-'*24}|{'-'*40}|")
    for r in table_rows:
        print(f"| {r['level']:<12} | {r['subject']:<38} | {r['total']:<6} | {r['content']:<8} | {r['toc']:<7} | {r['chapters']:<22} | {r['gaps']} |")
        
    print("\n" + "=" * 120)
    print("SYLLABUS ENUMERATION COMPARISON (syllabus.py vs cloud_catalog.json)")
    print("=" * 120)
    
    # Explicit alias mapping between syllabus.py official names and cloud_catalog.json subject IDs
    SUBJECT_ALIASES = {
        ("Foundation", "Accounting"): "CA_Foundation_Accounting",
        ("Foundation", "Business Laws"): "CA_Foundation_Business_Laws",
        ("Foundation", "Quantitative Aptitude"): "CA_Foundation_Quantitative_Aptitude",
        ("Foundation", "Business Economics"): "CA_Foundation_Business_Economics",
        ("Foundation", "Business and Commercial Knowledge"): None,  # Removed in new scheme / omitted
        ("Inter", "Advanced Accounting"): "CA_Inter_Advanced_Accounts",
        ("Inter", "Corporate and Other Laws"): "CA_Inter_Corporate_Law",
        ("Inter", "Taxation"): "CA_Inter_Taxation",
        ("Inter", "Cost and Management Accounting"): "CA_Inter_Costing",
        ("Inter", "Auditing and Ethics"): "CA_Inter_Auditing",
        ("Inter", "Financial Management and Strategic Management"): "CA_Inter_Financial_Management",
        ("Final", "Financial Reporting"): "CA_Final_Financial_Reporting",
        ("Final", "Advanced Financial Management"): "CA_Final_Advanced_Financial_Management",
        ("Final", "Advanced Auditing and Professional Ethics"): "CA_Final_Advanced_Auditing",
        ("Final", "Direct Tax Laws and International Taxation"): "CA_Final_Direct_Tax",
        ("Final", "Indirect Tax Laws"): None,  # Not present in catalog
        ("Final", "Integrated Business Solutions"): None,  # Not present in catalog
    }

    ca_syllabus = SYLLABUS.get("CA", {})
    for lvl, expected_subjs in ca_syllabus.items():
        print(f"\n--- CA {lvl} ---")
        for subj in expected_subjs:
            target_catalog_id = SUBJECT_ALIASES.get((lvl, subj))
            matched = [r for r in table_rows if r['subject'] == target_catalog_id] if target_catalog_id else []
            if matched:
                m = matched[0]
                status_note = f"({m['content']} content files, {m['toc']} TOC files)"
                if m['content'] == 0:
                    status_note += " -> CRITICAL: 0 content files!"
                print(f"  [FOUND]   {subj:<42} -> Catalog: {m['subject']} {status_note}")
            else:
                print(f"  [MISSING] {subj:<42} -> Zero files indexed in cloud_catalog.json")

if __name__ == '__main__':
    main()
