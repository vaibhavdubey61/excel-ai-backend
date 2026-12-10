"""
calc_checker.py

Deterministic arithmetic verification for exam answers.

LLMs present working notes as chains such as
    = 4,800 hrs × (₹60 - ₹65) = 4,800 × (-₹5) = ₹24,000 (Adverse)
    Tax = ₹12,00,000 × 6% = ₹72,000
and occasionally get a step wrong. This module finds every "expression = value" step it can
parse, recomputes it with a safe evaluator (no eval()), and reports the steps that do not hold.

`verify_and_correct` then asks the model to repair the answer (propagating to dependent
figures) and re-checks the repair; anything still wrong is flagged to the reader.

Deliberately conservative: a step is only judged when both sides reduce to plain numbers,
so prose, symbols (AH, SR), dates and section numbers are skipped rather than misread.
"""
from __future__ import annotations

import ast
import logging
import math
import operator
import os
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger("calc_checker")

# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------
_MINUS_CHARS = "−–—"  # − – —
_MULTIPLIERS = {"lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "crore": 1e7, "crores": 1e7}
_ANNOTATION_RE = re.compile(
    r"\(\s*(?:a|f|adv|fav|adverse|favourable|favorable|approx\.?|approximately|rounded(?:\s+off)?|"
    r"dr|cr|profit|loss|gain|nil)\s*\)",
    re.IGNORECASE,
)
_TRAILING_WORDS_RE = re.compile(
    r"\b(?:adverse|favourable|favorable|approx\.?|approximately|only)\b\.?",
    re.IGNORECASE,
)
_UNIT_RE = re.compile(
    r"(?<=[\d)\s])(?:hrs?|hours?|units?|kgs?|kg|pcs|pieces|days?|months?|years?|yrs?|times|"
    r"p\.a\.|per\s+annum|per\s+unit|per\s+hour|per\s+kg|nos?\.?|ltrs?|litres?|tonnes?|mts?|sq\.?\s*ft|"
    r"shares?|machines?|workers?|employees?|labour\s+hours?|machine\s+hours?)\b\.?",
    re.IGNORECASE,
)
_CURRENCY_RE = re.compile(r"₹|\bRs\.?|\bINR\b|\$", re.IGNORECASE)
_YEAR_RANGE_RE = re.compile(r"\b(?:19|20)\d\d\s*-\s*\d\d\b")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_ALLOWED_EXPR_RE = re.compile(r"^(?:[0-9.+\-*/()\s]|sqrt)+$")


_ADVERSE_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:\(\s*(?:a|adv|adverse)\s*\)|\badverse\b)", re.IGNORECASE)
_FAVOURABLE_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:\(\s*(?:f|fav|favourable|favorable)\s*\)|\bfavou?rable\b)", re.IGNORECASE)


def _has_variance_tag(raw: str) -> bool:
    return bool(_ADVERSE_RE.search(raw) or _FAVOURABLE_RE.search(raw))


def _normalise_segment(seg: str, signed: bool = False) -> Optional[str]:
    """Reduces one '='-separated segment to a bare arithmetic expression, or None if it is not one.

    signed=True turns "24,000 (A)" into (-24000) and "12,000 (F)" into (12000), so that
    variances combine the way ICAI reconciles them.
    """
    s = seg.strip()
    if not s:
        return None
    s = re.sub(r"[*_`]{2,}", "", s)              # markdown bold/italic markers
    s = s.replace("**", "")
    if _YEAR_RANGE_RE.search(s):                  # "2025-26" is a year, not a subtraction
        return None
    for ch in _MINUS_CHARS:
        s = s.replace(ch, "-")
    s = s.replace("×", "*").replace("✕", "*").replace("·", "*").replace("÷", "/").replace("@", "*")
    s = s.replace("[", "(").replace("]", ")").replace("{", "(").replace("}", ")")
    s = re.sub(r"square\s+root\s+of\s*", "√", s, flags=re.IGNORECASE)
    # Leading label such as "WN 1:" or "Tax payable:" (only when the label has letters).
    if ":" in s:
        head, tail = s.rsplit(":", 1)
        if re.search(r"[A-Za-z]", head):
            s = tail
    s = _CURRENCY_RE.sub("", s)
    if signed:
        s = _ADVERSE_RE.sub(lambda m: f"(-{m.group(1)})", s)
        s = _FAVOURABLE_RE.sub(lambda m: f"({m.group(1)})", s)
    s = _ANNOTATION_RE.sub("", s)
    s = _TRAILING_WORDS_RE.sub("", s)
    s = _UNIT_RE.sub("", s)
    s = re.sub(r"(?<=\d),(?=\d)", "", s)          # 12,00,000 / 1,200,000
    s = re.sub(r"(\d)\s*%\s*of\b", r"\1% *", s, flags=re.IGNORECASE)
    s = re.sub(r"(?<=[\d)])\s*[xX]\s*(?=[\d(])", " * ", s)  # 4,800 x 60
    s = re.sub(
        r"(\d+(?:\.\d+)?)\s*(" + "|".join(_MULTIPLIERS) + r")\b",
        lambda m: f"({m.group(1)}*{int(_MULTIPLIERS[m.group(2).lower()])})",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", s)
    s = re.sub(r"√\s*(\d+(?:\.\d+)?)", r"sqrt(\1)", s)
    s = re.sub(r"√\s*\(", "sqrt(", s)
    s = s.replace("^", "**")
    s = s.strip().rstrip(".,;")
    if not s or not _ALLOWED_EXPR_RE.match(s) or not re.search(r"\d", s):
        return None
    return s


# ---------------------------------------------------------------------------
# Safe evaluation
# ---------------------------------------------------------------------------
_BIN_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _eval_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
        base, exp = _eval_node(node.left), _eval_node(node.right)
        if abs(exp) > 10 or abs(base) > 1e12:
            raise ValueError("exponent out of range")
        return base ** exp
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand))
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sqrt"
            and len(node.args) == 1 and not node.keywords):
        val = _eval_node(node.args[0])
        if val < 0:
            raise ValueError("negative sqrt")
        return math.sqrt(val)
    raise ValueError("unsupported expression")


def safe_eval(expr: str) -> Optional[float]:
    try:
        if len(expr) > 240:
            return None
        val = _eval_node(ast.parse(expr, mode="eval"))
        return float(val) if isinstance(val, (int, float)) else None
    except (SyntaxError, ValueError, ZeroDivisionError, TypeError, RecursionError, OverflowError):
        return None


def _has_operator(expr: str) -> bool:
    body = expr.strip()
    body = body[1:] if body.startswith("-") else body
    # "(5/100)" alone is a percentage literal and "(12*100000)" a lakh figure, not computation steps.
    if re.fullmatch(r"\(-?\d+(?:\.\d+)?(?:/100|\*\d+)?\)", body):
        return False
    return bool(re.search(r"[+\-*/]|sqrt", body))


def _displayed_decimals(raw: str) -> int:
    nums = _NUMBER_RE.findall(re.sub(r"(?<=\d),(?=\d)", "", raw))
    if not nums:
        return 0
    last = nums[-1] if raw.strip().endswith(nums[-1]) else nums[0]
    return len(last.split(".", 1)[1]) if "." in last else 0


def _inputs_are_rounded(expr: str) -> bool:
    """Inputs like 1.33 or 0.667 are usually rounded intermediates: allow proportional slack."""
    return any(len(n.split(".", 1)[1]) >= 1 for n in _NUMBER_RE.findall(expr) if "." in n and not n.endswith("/100"))


def _matches(lhs: float, rhs: float, rhs_raw: str, lhs_expr: str, rhs_is_percent: bool, signed: bool = False) -> bool:
    candidates = [rhs]
    if rhs_is_percent:
        candidates.append(rhs * 100)  # "(300/1200) × 100 = 25%" vs "300/1200 = 25%"
    decimals = _displayed_decimals(rhs_raw)
    for target in candidates:
        tol = 0.5 * (10 ** -decimals) + 1e-9
        if _inputs_are_rounded(lhs_expr) or "sqrt" in lhs_expr:
            tol = max(tol, 0.005 * abs(target))
        # Ignore sign unless both sides carry (A)/(F): ICAI shows variances as positive figures.
        diff = abs(lhs - target) if signed else abs(abs(lhs) - abs(target))
        if diff <= tol:
            return True
        # ICAI rounds to the nearest rupee or ten in final figures (and EOQ-type results to whole units).
        if decimals == 0 and abs(target) >= 1000 and diff <= 10 and abs(target) % 10 == 0:
            return True
        if decimals == 0 and "sqrt" in lhs_expr and diff <= 1:
            return True
    return False


def _stated_value(rhs_raw: str, rhs_expr: Optional[str], signed: bool) -> Optional[float]:
    val: Optional[float] = None
    if rhs_expr is not None:
        val = safe_eval(rhs_expr)
    if val is None:
        # Stated value followed by prose: "₹72,000 is the tax payable" -> take the leading number.
        m = re.match(r"\s*[*_`]*\s*(?:₹|Rs\.?|INR)?\s*\(?\s*(-?\d[\d,]*(?:\.\d+)?)\s*(%|lakhs?|lacs?|crores?)?",
                     rhs_raw, re.IGNORECASE)
        if not m:
            return None
        val = float(m.group(1).replace(",", ""))
        unit = (m.group(2) or "").lower()
        if unit == "%":
            val /= 100
        elif unit in _MULTIPLIERS:
            val *= _MULTIPLIERS[unit]
    if signed:
        if _ADVERSE_RE.search(rhs_raw):
            val = -abs(val)
        elif _FAVOURABLE_RE.search(rhs_raw):
            val = abs(val)
    return val


def _logical_lines(text: str) -> List[str]:
    """Joins working-note continuation lines ("= 4,800 × 60" on its own line) onto the line above."""
    out: List[str] = []
    for line in text.splitlines():
        bare = re.sub(r"^[\s>*\-•]*", "", line)
        if out and bare.startswith("=") and not line.lstrip().startswith("|"):
            out[-1] = out[-1] + " " + bare
        else:
            out.append(line)
    return out


def _check_chain(cell: str, line: str, errors: List[Dict[str, Any]]) -> None:
    raw_segments = re.split(r"(?<![<>!=])=(?!=)", cell)
    if len(raw_segments) < 2:
        return
    for i in range(len(raw_segments) - 1):
        lhs_raw, rhs_raw = raw_segments[i], raw_segments[i + 1]
        signed = _has_variance_tag(lhs_raw) and _has_variance_tag(rhs_raw)
        lhs_expr = _normalise_segment(lhs_raw, signed=signed)
        if not lhs_expr or not _has_operator(lhs_expr):
            continue
        lhs_val = safe_eval(lhs_expr)
        if lhs_val is None:
            continue
        rhs_val = _stated_value(rhs_raw, _normalise_segment(rhs_raw, signed=signed), signed)
        if rhs_val is None:
            continue
        rhs_is_percent = bool(re.match(r"\s*[*_`]*\s*-?\d[\d,]*(?:\.\d+)?\s*%", rhs_raw))
        if _matches(lhs_val, rhs_val, rhs_raw, lhs_expr, rhs_is_percent, signed):
            continue
        computed = _format_number(_display_value(lhs_val, rhs_val, rhs_is_percent), percent=rhs_is_percent)
        if signed:
            computed += " (A)" if lhs_val < 0 else " (F)"
        errors.append({
            "line": line.strip()[:300],
            "expression": lhs_raw.strip()[:160],
            "stated": rhs_raw.strip()[:80],
            "computed": computed,
        })


_SLAB_RE = re.compile(
    r"(\d[\d,]*)\s*(?:to|-|–)\s*(?:₹|Rs\.?)?\s*(\d[\d,]*)\s*@\s*(\d+(?:\.\d+)?)\s*%", re.IGNORECASE)
_AT_RATE_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*@\s*(\d+(?:\.\d+)?)\s*%")


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _table_cell_computation(cell: str) -> Optional[tuple]:
    """Finds a computation stated inside a table label cell. Returns (description, value) or None."""
    # 1. The whole cell is the working: "₹10 × (1 - 0.30)".
    whole = _normalise_segment(cell)
    if whole and _has_operator(whole):
        val = safe_eval(whole)
        if val is not None:
            return cell.strip("*_ `"), val
    # 2. Explicit working in brackets: "(₹ 2,00,000 × 15%)" or "(Actual Hours 22,000 × ₹ 30)",
    #    but not a bracket that is itself an operand of a larger expression ("× (1 - 0.30)").
    for gm in re.finditer(r"\(([^()]*\d[^()]*)\)", cell):
        before = cell[:gm.start()].rstrip()
        if before and before[-1] in "×*÷/+-−–x":
            continue
        grp = gm.group(1)
        m = re.search(r"[₹\d]", grp)
        expr = _normalise_segment(grp[m.start():]) if m else None
        if expr and _has_operator(expr):
            val = safe_eval(expr)
            if val is not None:
                return grp.strip(), val
    numbers = re.findall(r"\d[\d,]*(?:\.\d+)?", cell)
    # 3. Tax slab: "₹ 4,00,001 to ₹ 8,00,000 @ 5%"  (only when the cell holds exactly those numbers)
    m = _SLAB_RE.search(cell)
    if m and len(numbers) == 3:
        lo, hi, rate = _num(m.group(1)), _num(m.group(2)), float(m.group(3))
        width = hi - lo + (1 if str(int(lo)).endswith("1") and lo > 1 else 0)
        return m.group(0).strip(), width * rate / 100
    # 4. "On next ₹ 4,00,000 @ 5%"
    m = _AT_RATE_RE.search(cell)
    if m and len(numbers) == 2:
        return m.group(0).strip(), _num(m.group(1)) * float(m.group(2)) / 100
    return None


def _check_table_row(line: str, errors: List[Dict[str, Any]]) -> None:
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    for i, cell in enumerate(cells):
        if "=" in cell or not cell:
            continue
        found = _table_cell_computation(cell)
        if not found:
            continue
        desc, val = found
        stated_raw = next((c for c in cells[i + 1:] if c and c.strip("*_ `")), "")
        bare = stated_raw.strip("*_ `")
        if re.fullmatch(r"nil", bare, re.IGNORECASE):
            stated = 0.0
        elif re.fullmatch(r"\(?-?[₹\s]*\d[\d,]*(?:\.\d+)?\)?", bare):
            stated = _num(re.sub(r"[^\d.,]", "", bare))
        else:
            continue
        decimals = _displayed_decimals(bare)
        tol = max(0.5 * 10 ** -decimals, 0.0) + 1e-9
        diff = abs(abs(val) - stated)
        if diff <= tol or (decimals == 0 and stated >= 1000 and diff <= 10 and stated % 10 == 0):
            continue
        errors.append({
            "line": line.strip()[:300],
            "expression": desc[:160],
            "stated": bare[:80],
            "computed": _format_number(abs(val)),
        })


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def find_calculation_errors(text: str, max_errors: int = 20) -> List[Dict[str, Any]]:
    """Returns the arithmetic steps in `text` whose stated result does not match the computation."""
    errors: List[Dict[str, Any]] = []
    if not text:
        return errors
    for line in _logical_lines(text):
        if "≈" in line:
            continue
        is_table = line.lstrip().startswith("|")
        if is_table and not re.fullmatch(r"[\s|:\-]+", line):
            _check_table_row(line, errors)
        if "=" in line:
            for cell in (line.split("|") if is_table else [line]):
                if "=" in cell:
                    _check_chain(cell, line, errors)
        if len(errors) >= max_errors:
            return errors[:max_errors]
    return errors


def _display_value(lhs: float, rhs: float, rhs_is_percent: bool) -> float:
    """Value to show the reader, in the same scale as the stated figure (25% vs 0.25)."""
    val = abs(lhs)
    if not rhs_is_percent:
        return val
    stated_pct = abs(rhs) * 100
    return val if abs(val - stated_pct) < abs(val * 100 - stated_pct) else val * 100


def _format_number(val: float, percent: bool = False) -> str:
    if abs(val - round(val)) < 1e-6:
        out = _indian_grouping(int(round(val)))
    else:
        out = f"{val:,.2f}".rstrip("0").rstrip(".")
    return f"{out}%" if percent else out


def _indian_grouping(n: int) -> str:
    sign = "-" if n < 0 else ""
    s = str(abs(n))
    if len(s) <= 3:
        return sign + s
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return sign + ",".join(groups + [tail])


def enabled() -> bool:
    return os.getenv("CALC_CHECK_ENABLED", "true").lower() not in ("0", "false", "no")


_FIX_SYSTEM = (
    "You are a meticulous CA examiner correcting arithmetic in an answer. "
    "Fix ONLY the arithmetic: correct each listed step, then recompute every later figure that depends on it "
    "(totals, tax, conclusions). Keep the wording, structure, headings, tables, citations and formatting identical "
    "otherwise. Output ONLY the full corrected answer, with no preface or commentary."
)


def _build_fix_prompt(answer: str, errors: List[Dict[str, Any]]) -> str:
    listed = "\n".join(
        f"- `{e['expression']} = {e['stated']}` is wrong: the computation gives {e['computed']}."
        for e in errors
    )
    return (
        "An automated calculator re-computed the working in the answer below and found these errors:\n"
        f"{listed}\n\n"
        "Return the complete corrected answer.\n\n"
        "ANSWER TO CORRECT:\n"
        f"{answer}"
    )


def _flag_note(errors: List[Dict[str, Any]]) -> str:
    shown = errors[:5]
    lines = [f"- `{e['expression']} = {e['stated']}`: recomputed as **{e['computed']}**" for e in shown]
    more = f"\n- …and {len(errors) - len(shown)} more" if len(errors) > len(shown) else ""
    return (
        "\n\n> ⚠️ **Calculation check:** the automatic re-check could not confirm these steps. "
        "Please verify them and any figures that depend on them:\n"
        + "\n".join("> " + l for l in lines) + ("\n> " + more.strip() if more else "")
    )


async def verify_and_correct(
    answer: str,
    llm_fix: Callable[[str, str], Awaitable[str]],
    timeout_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Checks `answer`; if a step is wrong, asks the model to repair it once and re-checks.

    `llm_fix(system_instruction, prompt)` returns the model's corrected answer text.
    Returns {"reply", "errors_found", "errors_remaining", "corrected"}.
    """
    import asyncio

    result = {"reply": answer, "errors_found": 0, "errors_remaining": 0, "corrected": False}
    if not enabled() or not answer:
        return result
    errors = find_calculation_errors(answer)
    result["errors_found"] = len(errors)
    if not errors:
        return result

    timeout_s = timeout_s if timeout_s is not None else float(os.getenv("CALC_FIX_TIMEOUT", "45"))
    fixed: Optional[str] = None
    try:
        fixed = await asyncio.wait_for(llm_fix(_FIX_SYSTEM, _build_fix_prompt(answer, errors)), timeout=timeout_s)
    except Exception as e:  # timeout, model failure: fall back to flagging
        logger.warning("Calculation fix call failed: %s", e)

    candidate = answer
    remaining = errors
    if fixed and len(fixed.strip()) >= 0.5 * len(answer.strip()):
        fixed_errors = find_calculation_errors(fixed)
        if len(fixed_errors) < len(errors):
            candidate, remaining = fixed.strip(), fixed_errors
            result["corrected"] = True

    if remaining:
        candidate = candidate + _flag_note(remaining)
    result["reply"] = candidate
    result["errors_remaining"] = len(remaining)
    return result
