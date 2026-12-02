"""
icai_pyq_exemplars.py

Clean, authentic May 2026 ICAI Suggested Answer exemplars extracted from:
  - data/inter/pyq/93637bos-sa-int-may2026-sa1.pdf (Group 1)
  - data/inter/pyq/93638bos-sa-int-may2026-sa2.pdf (Group 2)

Used solely as formatting & structural blueprints in solver prompts (zero
embedding/network calls required). Study Material remains the primary legal and
accounting authority.
"""
import os
import re
from typing import Any, Dict, List, Optional

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PYQ_DIR = os.path.join(REPO_ROOT, "data", "inter", "pyq")

_LIGATURE_MAP = {
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\u00a0": " ",
}

_RUNNING_HEADER_RE = re.compile(
    r"^\s*(?:"
    r"INTERMEDIATE EXAMINATION:\s*MAY\s*2026|"
    r"SUGGESTED ANSWERS|"
    r"ADVANCED ACCOUNTING|"
    r"CORPORATE AND OTHER LAWS|"
    r"TAXATION|"
    r"COST AND MANAGEMENT ACCOUNTING|"
    r"AUDITING AND ETHICS|"
    r"FINANCIAL MANAGEMENT AND(?:\s+STRATEGIC MANAGEMENT)?|"
    r"STRATEGIC MANAGEMENT|"
    r"\d{1,3}"
    r")\s*$",
    re.IGNORECASE,
)


def clean_pyq_pdf_text(text: str) -> str:
    """Normalizes ICAI Suggested Answer PDF artifacts (` -> ₹, ligatures, running headers)."""
    if not text:
        return ""
    s = text
    for lig, repl in _LIGATURE_MAP.items():
        s = s.replace(lig, repl)
    # ICAI PDFs encode ₹ as backtick before numerals/spaces
    s = re.sub(r"`\s*(?=\d)", "₹ ", s)
    s = re.sub(r"(?<!\S)`(?=\s)", "₹", s)

    cleaned_lines: List[str] = []
    for line in s.splitlines():
        if _RUNNING_HEADER_RE.match(line):
            continue
        cleaned_lines.append(line.rstrip())
    return "\n".join(cleaned_lines).strip()


MAY_2026_EXEMPLARS: Dict[str, Dict[str, Any]] = {
    "law_audit_case_study": {
        "style": "Law / Audit Case Study",
        "structure": "Applicable Provision / SA -> Analysis & Application to Facts -> Conclusion",
        "source_pdf": "93637bos-sa-int-may2026-sa1.pdf",
        "paper": "Paper 2: Corporate and Other Laws",
        "question_ref": "May 2026 Q1(a) (5 Marks)",
        "pages": "56-58 (PDF pp. 60-62)",
        "question": (
            "Dhruvika, a social worker promoting tribal art and culture in Southern Rajasthan, "
            "planned to incorporate a company to market artisan products via e-commerce and "
            "distribute net profits equally among members as a goodwill gesture. "
            "(i) Can Dhruvika be granted a licence u/s 8 of the Companies Act, 2013? (3 Marks) "
            "(ii) If artisans are unwilling to be members, can she incorporate an OPC u/s 8? (2 Marks)"
        ),
        "answer": (
            "**(i) Grant of Licence under Section 8 of the Companies Act, 2013**\n\n"
            "**Applicable Provision:**\n"
            "According to Section 8(1) of the Companies Act, 2013, where it is proved to the satisfaction of the Central Government "
            "(power delegated to the ROC) that a person or an association of persons proposed to be registered as a limited company:\n"
            "(a) has in its objects the promotion of commerce, art, science, sports, education, research, social welfare, religion, charity, protection of environment or any such other object;\n"
            "(b) intends to apply its profits, if any, or other income in promoting its objects; and\n"
            "(c) intends to prohibit the payment of any dividend to its members,\n"
            "the Central Government may, by licence, allow registration as a limited company without the words \"Limited\" or \"Private Limited\".\n\n"
            "**Analysis & Application to Facts:**\n"
            "In the given case, Dhruvika proposed to incorporate a company with the artisans as its members, but intended to distribute "
            "the net profits equally among the members, showing a clear intention to distribute dividend. Since Section 8(1) specifically "
            "prohibits payment of any dividend to members and requires profits to be applied solely towards promoting its objects, "
            "the statutory conditions are not satisfied.\n\n"
            "**Conclusion:**\n"
            "The licence for incorporation of the company under Section 8 cannot be granted to Dhruvika.\n\n"
            "**(ii) Incorporation of One Person Company (OPC) under Section 8**\n\n"
            "**Applicable Provision:**\n"
            "According to Rule 3(5) of the Companies (Incorporation) Rules, 2014, a One Person Company cannot be incorporated or converted into a company under Section 8 of the Act.\n\n"
            "**Conclusion:**\n"
            "Even if the artisans are unwilling to be members, Dhruvika cannot incorporate a One Person Company under Section 8 of the Companies Act, 2013."
        ),
    },
    "direct_descriptive_theory": {
        "style": "Direct Descriptive Theory",
        "structure": "Crisp ICAI Keywords + Structured Numbered/Lettered Bullets",
        "source_pdf": "93638bos-sa-int-may2026-sa2.pdf",
        "paper": "Paper 5: Auditing and Ethics",
        "question_ref": "May 2026 Q3(b) (5 Marks)",
        "pages": "51, 53 (PDF pp. 55, 57)",
        "question": (
            "(i) Where should the \"Basis for Opinion\" section be included in the auditor's report? (1 Mark)\n"
            "(ii) What are the key elements included in this section? (4 Marks)"
        ),
        "answer": (
            "**(i) Placement of \"Basis for Opinion\" Section:**\n"
            "The auditor's report shall include a section, **directly following the Opinion section**, with the heading **\"Basis for Opinion\"**.\n\n"
            "**(ii) Key Elements Included in the \"Basis for Opinion\" Section:**\n"
            "- **(I)** States that the audit was conducted in accordance with **Standards on Auditing (SAs)**.\n"
            "- **(II)** Refers to the section of the auditor's report that describes the **auditor's responsibilities under the SAs**.\n"
            "- **(III)** Includes a statement that the **auditor is independent of the entity** in accordance with the relevant ethical requirements relating to the audit and has fulfilled the auditor's other ethical responsibilities in accordance with these requirements.\n"
            "- **(IV)** States whether the auditor believes that the **audit evidence** obtained is **sufficient and appropriate** to provide a basis for the auditor's opinion."
        ),
    },
    "accounting_costing_practical": {
        "style": "Accounting / Costing Practical",
        "structure": "Working Notes -> Cost Statement / Journal Entries / Ledger Table",
        "source_pdf": "93638bos-sa-int-may2026-sa2.pdf",
        "paper": "Paper 4: Cost and Management Accounting",
        "question_ref": "May 2026 Q1(a) (5 Marks)",
        "pages": "8, 10 (PDF pp. 12, 14)",
        "question": (
            "XYZ Limited uses batch costing for Batch A-01 (20 Ergonomic Executive Chairs): Direct Material ₹ 55,500; "
            "Direct Labour: Cutting & Shaping 300 hrs @ ₹ 50/hr, Polishing & Finishing 200 hrs @ ₹ 40/hr; "
            "Factory Overheads: Cutting & Shaping 300 hrs @ ₹ 8/hr, Polishing & Finishing 200 hrs @ ₹ 8/hr; "
            "Admin & Selling Overheads: 20% of Works Cost; Profit: 25% on Selling Price. "
            "Calculate (i) Total Cost of the Batch and (ii) Selling Price per Chair."
        ),
        "answer": (
            "**Working Notes:**\n"
            "1. **Direct Labour:** Cutting & Shaping = 300 hrs × ₹ 50 = ₹ 15,000; Polishing & Finishing = 200 hrs × ₹ 40 = ₹ 8,000.\n"
            "2. **Factory Overheads:** Cutting & Shaping = 300 hrs × ₹ 8 = ₹ 2,400; Polishing & Finishing = 200 hrs × ₹ 8 = ₹ 1,600.\n"
            "3. **Profit Margin:** Profit of 25% on Selling Price equals 1/3rd (33.33%) on Total Cost.\n\n"
            "**(i) Statement showing Total Cost of Batch A-01 (20 Chairs)**\n\n"
            "| Particulars | Amount (₹) |\n"
            "| :--- | ---: |\n"
            "| Direct Material Cost | 55,500 |\n"
            "| Direct Labour: Cutting & Shaping (300 hrs × ₹ 50) | 15,000 |\n"
            "| Direct Labour: Polishing & Finishing (200 hrs × ₹ 40) | 8,000 |\n"
            "| **Prime Cost** | **78,500** |\n"
            "| Add: Factory Overheads — Cutting & Shaping (300 hrs × ₹ 8) | 2,400 |\n"
            "| Add: Factory Overheads — Polishing & Finishing (200 hrs × ₹ 8) | 1,600 |\n"
            "| **Factory Cost / Works Cost** | **82,500** |\n"
            "| Add: Administrative & Selling Overheads (20% of Works Cost ₹ 82,500) | 16,500 |\n"
            "| **Total Cost** | **99,000** |\n\n"
            "**(ii) Selling Price per Chair:**\n"
            "- Total Sales = Total Cost + 1/3rd of Total Cost = ₹ 99,000 + ₹ 33,000 = ₹ 1,32,000\n"
            "- Selling Price per Chair = ₹ 1,32,000 ÷ 20 chairs = **₹ 6,600 per chair**"
        ),
    },
    "taxation_fm_computation": {
        "style": "Taxation / FM Computation",
        "structure": "Structured Computation Table + Inline Statutory Explanatory Notes",
        "source_pdf": "93637bos-sa-int-may2026-sa1.pdf",
        "paper": "Paper 3: Taxation",
        "question_ref": "May 2026 Q4(a) (4 Marks)",
        "pages": "109-113 (PDF pp. 113-117)",
        "question": (
            "Compute Gross Total Income of Mr. Navyam (aged 39) for A.Y. 2026-27 under Section 115BAC "
            "default tax regime and list losses to be carried forward (covering rental income ₹ 2,52,000, "
            "self-occupied HP loss ₹ 2,00,000, b/f let-out HP loss ₹ 1,60,000 from belated return A.Y. 2024-25, "
            "chemical business profit ₹ 2,73,000, s.35AD business profit ₹ 6,50,000, b/f Happy Stay loss ₹ 2,10,000, "
            "b/f s.35AD loss ₹ 4,50,000, unabsorbed depreciation ₹ 6,80,000, speculative income ₹ 1,90,000, "
            "b/f speculative losses ₹ 1,60,000 (A.Y. 2022-23) & ₹ 2,20,000 (A.Y. 2020-21), betting loss ₹ 1,60,000, "
            "dividend ₹ 1,47,000, minor daughter's TV dance award ₹ 3,00,000, race-horse loss ₹ 1,20,000)."
        ),
        "answer": (
            "**(i) Computation of Gross Total Income of Mr. Navyam for A.Y. 2026-27 (Default Tax Regime u/s 115BAC)**\n\n"
            "| Particulars | Amount (₹) | Amount (₹) |\n"
            "| :--- | ---: | ---: |\n"
            "| **I. Income from House Property** | | |\n"
            "| Rental income (computed) | 2,52,000 | |\n"
            "| Less: Loss from self-occupied house property *(Interest deduction u/s 24(b) is not allowed for self-occupied property under default tax regime)* | Nil | |\n"
            "| Less: Set-off of brought forward let-out HP loss of A.Y. 2024-25 *(Allowed even on belated return; 8-year period not lapsed)* | (1,60,000) | **92,000** |\n"
            "| **II. Profits and Gains of Business or Profession** | | |\n"
            "| Profit from chemical dealership business | 2,73,000 | |\n"
            "| Profit from business specified u/s 35AD | 6,50,000 | |\n"
            "| Less: Brought forward loss from Happy Stay business (A.Y. 2023-24) *(Within 8 years)* | (2,10,000) | |\n"
            "| Less: Brought forward loss from s.35AD specified business (A.Y. 2023-24) *(Not allowed under s.115BAC)* | Nil | |\n"
            "| Less: Unabsorbed depreciation (A.Y. 2023-24) | (6,80,000) | **33,000** |\n"
            "| **III. Income from Speculative Business** | | |\n"
            "| Current speculative income | 1,90,000 | |\n"
            "| Less: Speculative loss (A.Y. 2020-21) *(4-year limit lapsed)* | Nil | |\n"
            "| Less: Speculative loss (A.Y. 2022-23) *(Within 4-year limit)* | (1,60,000) | **30,000** |\n"
            "| **IV. Income from Other Sources** | | |\n"
            "| Gross dividend from Indian companies | 1,47,000 | |\n"
            "| Minor daughter's TV dance award *(Not clubbed, as earned from skill and talent)* | Nil | **1,47,000** |\n"
            "| **Gross Total Income** | | **3,02,000** |\n\n"
            "**(ii) Losses to be Carried Forward to A.Y. 2027-28:**\n"
            "- **Loss from business specified u/s 35AD (A.Y. 2023-24):** Nil *(Deemed to have been given full effect under s.115BAC; no carry forward).* \n"
            "- **Loss from betting:** Nil *(Can neither be set off nor carried forward).* \n"
            "- **Loss on maintenance of race horses (A.Y. 2026-27):** **₹ 1,20,000** *(Can be set off only against race-horse income; carried forward up to 4 assessment years i.e., A.Y. 2030-31).* \n\n"
            "**Explanatory Note:** If it is assumed that the s.35AD business loss of ₹ 4,50,000 (A.Y. 2023-24) is not attributable to deduction u/s 35AD, "
            "it can be set off against the ₹ 6,50,000 profit from specified business; remaining unabsorbed depreciation of ₹ 1,48,000 (₹ 6,80,000 − ₹ 5,32,000) "
            "would carry forward indefinitely and Gross Total Income would be Nil."
        ),
    },
}


def load_pyq_exemplars(pyq_dir: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """
    Loads the 4 authentic May 2026 ICAI exemplars cleanly without any embedding or API calls.
    When `data/inter/pyq/` exists on disk, verifies source PDF availability and attaches provenance.
    """
    target_dir = pyq_dir or DEFAULT_PYQ_DIR
    available_pdfs: Dict[str, str] = {}
    if os.path.isdir(target_dir):
        for fname in os.listdir(target_dir):
            if fname.lower().endswith(".pdf"):
                available_pdfs[fname.lower()] = os.path.join(target_dir, fname)

    loaded: Dict[str, Dict[str, Any]] = {}
    for key, ex in MAY_2026_EXEMPLARS.items():
        entry = dict(ex)
        src = entry["source_pdf"].lower()
        entry["source_path"] = available_pdfs.get(src, "")
        entry["loaded_from_disk"] = bool(entry["source_path"])
        loaded[key] = entry
    return loaded


def select_exemplar_keys(query: str = "", subject: str = "", doc_type: str = "") -> List[str]:
    """Selects the 1-2 most relevant formatting exemplar keys for a query/paper."""
    combined = f"{subject} {query}".lower()

    if doc_type == "question_paper":
        return [
            "law_audit_case_study",
            "direct_descriptive_theory",
            "accounting_costing_practical",
            "taxation_fm_computation",
        ]

    selected: List[str] = []
    if any(k in combined for k in (
        "tax", "gst", "cgst", "sgst", "igst", "itc", "115bac", "income", "assessment",
        "deduction", "capital gain", "tds", "levy", "financial management", "wacc",
        "npv", "irr", "leverage", "cost of capital", "dividend", "working capital",
    )):
        selected.append("taxation_fm_computation")

    if any(k in combined for k in (
        "journal", "ledger", "balance sheet", "profit and loss", "cash flow", "cost sheet",
        "variance", "batch", "process", "standard costing", "marginal", "break even",
        "as ", "ind as", "depreciation", "reconstruction", "amalgamation", "compute", "calculate",
    )):
        if "accounting_costing_practical" not in selected:
            selected.append("accounting_costing_practical")

    if any(k in combined for k in (
        "ltd", "company", "mr.", "ms.", "dhruvika", "auditor", "audit", "section",
        "act,", "companies act", "fema", "llp", "sa ", "caro", "advise", "examine",
        "validity", "whether", "comment",
    )):
        if "law_audit_case_study" not in selected:
            selected.append("law_audit_case_study")

    if any(k in combined for k in (
        "explain", "state", "enumerate", "what are", "distinguish", "meaning",
        "objectives", "features", "advantages", "disadvantages", "elements", "factors",
    )):
        if "direct_descriptive_theory" not in selected:
            selected.append("direct_descriptive_theory")

    if not selected:
        return ["law_audit_case_study", "direct_descriptive_theory"]
    return selected[:2]


def format_exemplars_for_prompt(
    query: str = "",
    subject: str = "",
    doc_type: str = "",
    retrieved_pyq_chunks: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    Formats May 2026 ICAI formatting blueprints (plus optional top-2 live PYQ matches)
    for injection into the solver prompt.
    """
    exemplars = load_pyq_exemplars()
    keys = select_exemplar_keys(query=query, subject=subject, doc_type=doc_type)

    lines: List[str] = [
        "[ICAI MAY 2026 SUGGESTED ANSWER FORMATTING BLUEPRINTS (STYLE & STRUCTURE ONLY)]:",
        "Follow the matching structure below. Primary legal/accounting authority comes strictly from Study Material excerpts.",
    ]
    for k in keys:
        ex = exemplars[k]
        lines.append(
            f"\n--- Blueprint: {ex['style']} ({ex['structure']}) | {ex['paper']} [{ex['question_ref']}] ---\n"
            f"{ex['answer']}"
        )

    if retrieved_pyq_chunks:
        lines.append(
            "\n[RETRIEVED MAY 2026 PYQ FORMATTING EXEMPLARS (v2-ca-inter-pyq — PRESENTATION ONLY, NOT PRIMARY LEGAL AUTHORITY)]:"
        )
        for idx, c in enumerate(retrieved_pyq_chunks[:2], start=1):
            q_ref = c.get("question_number") or c.get("section_or_standard") or f"PYQ {idx}"
            doc_n = c.get("doc_name") or "May 2026 Suggested Answers"
            body = clean_pyq_pdf_text((c.get("content") or c.get("text") or "").strip())[:1600]
            lines.append(f"--- PYQ Exemplar {idx} ({doc_n} | {q_ref}) ---\n{body}")

    return "\n".join(lines)
