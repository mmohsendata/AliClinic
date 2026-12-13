"""Reference-range parsing and abnormal-value flagging.

Supported range text (Arabic/English digits, en/em dashes, units ignored):
    "4.5-11.0"     "<200"   ">=40"   "≤5.7"
    "M: 13.5-17.5; F: 12-15.5"   (also ذكر: / أنثى:)
    "13-17 | crit <7 >20"        (critical limits after a pipe)
Flags: N normal, L low, H high, LL / HH critical, "" = cannot be evaluated
(non-numeric result or unparseable range) - never guessed.
"""
import re

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬؛", "0123456789.,;")  # includes the Arabic semicolon ؛
_NUM = r"(\d+(?:[.,]\d+)?)"
_BETWEEN = re.compile(rf"^\s*{_NUM}\s*[-–—~]\s*{_NUM}")
_LIMIT = re.compile(rf"^\s*(<=|>=|≤|≥|<|>)\s*{_NUM}")
_SEX = re.compile(r"(?:^|;)\s*(M|F|ذكر|أنثى|انثى)\s*[:=]\s*([^;]+)", re.IGNORECASE)


def _num(text):
    return float(text.replace(",", "."))


def to_number(value):
    cleaned = str(value or "").translate(_DIGITS).strip()
    match = re.match(rf"^[<>]?\s*{_NUM}", cleaned)
    return _num(match.group(1)) if match and not re.search(r"\d\s*[-–]\s*\d", cleaned) else None


def _parse_core(text):
    text = text.translate(_DIGITS)
    between = _BETWEEN.match(text)
    if between:
        low, high = _num(between.group(1)), _num(between.group(2))
        return (low, high) if low <= high else None
    limit = _LIMIT.match(text)
    if limit:
        op, number = limit.group(1), _num(limit.group(2))
        return (None, number) if op in ("<", "<=", "≤") else (number, None)
    return None


def parse_range(text, sex=None):
    """Return ``(low, high, crit_low, crit_high)`` or None. ``sex``: 'M'/'F'/None."""
    text = (text or "").translate(_DIGITS)
    main, _, crit_text = text.partition("|")
    pairs = _SEX.findall(main)
    if pairs:
        wanted = {"M": "M", "ذكر": "M", "F": "F", "أنثى": "F", "انثى": "F"}
        by_sex = {wanted[k.upper() if k.isascii() else k]: v for k, v in pairs}
        if sex not in by_sex:
            return None  # sex-specific range but patient sex unknown: do not guess
        main = by_sex[sex]
    core = _parse_core(main)
    if core is None:
        return None
    crit_low = crit_high = None
    for op, number in re.findall(rf"(<=|>=|≤|≥|<|>)\s*{_NUM}", crit_text):
        if op in ("<", "<=", "≤"):
            crit_low = _num(number)
        else:
            crit_high = _num(number)
    return (*core, crit_low, crit_high)


def sex_code(gender):
    return {"ذكر": "M", "أنثى": "F"}.get(gender)


def flag(value, range_text, gender=None):
    number = to_number(value)
    parsed = parse_range(range_text, sex_code(gender))
    if number is None or parsed is None:
        return ""
    low, high, crit_low, crit_high = parsed
    if crit_low is not None and number < crit_low:
        return "LL"
    if crit_high is not None and number > crit_high:
        return "HH"
    if low is not None and number < low:
        return "L"
    if high is not None and number > high:
        return "H"
    return "N"
