import logging
import warnings

logging.getLogger("pypdf").setLevel(logging.ERROR)
logging.getLogger("pypdf._cmap").setLevel(logging.ERROR)
warnings.filterwarnings("ignore", message=".*Advanced encoding.*")

import io, re
from datetime import datetime
import fitz
from pypdf import PdfReader
from io import BytesIO
import calendar
import contextlib

def safe_extract_page(page, pdf_bytes: bytes, page_idx: int) -> str:
    txt = ""
    try:
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            txt = page.extract_text(extraction_mode="layout") or ""
    except Exception:
        pass
    if not txt.strip():
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            txt = doc[page_idx].get_text("text") or ""
    return txt.replace("\xa0", " ")

def normalize_date(raw_date: str, fallback: str) -> str:
    no_ord = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b", r"\1", raw_date.strip(), flags=re.I)
    spaced = re.sub(r"(?<=\d)(?=[A-Za-z])|(?<=[A-Za-z])(?=\d)", " ", no_ord)
    clean = re.sub(r"[\s/,.-]+", " ", spaced).strip()
    for fmt in ("%d %b %Y", "%d %B %Y", "%d %b %y", "%d %B %y", "%b %d %Y", "%B %d %Y", "%d %m %Y", "%d %m %y", "%Y %m %d"):
        try:
            return datetime.strptime(clean, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    for fmt in ("%b %Y", "%B %Y"):
        try:
            dt = datetime.strptime(clean, fmt)
            last_day = calendar.monthrange(dt.year, dt.month)[1]
            return f"{dt.year:04d}-{dt.month:02d}-{last_day:02d}"
        except ValueError:
            continue
    return fallback

def fmt_bal(val: float, is_cc: bool) -> str:
    return f"{abs(val):,.2f} Cr" if (is_cc and val < 0) else f"{val:,.2f}"

def parse_signed_amt(raw: str) -> float:
    s = raw.strip()
    is_cr = s.lower().endswith(("cr", "dr"))
    is_neg_side = s.lower().endswith("cr")
    val = float(re.sub(r"[^\d.-]", "", s))
    if is_cr:
        return -val if (is_neg_side and val > 0) else val
    return val

def extract_dates(head_text: str, fallback_date: str, rules: dict):
    for pat in rules.get("date_patterns", []):
        m = re.search(pat, head_text, re.I | re.M | re.S)
        if m:
            if m.lastindex and m.lastindex >= 2:
                return normalize_date(m.group(1), fallback_date), normalize_date(m.group(2), fallback_date)
            d = normalize_date(m.group(1), fallback_date)
            return d, d

    dt_pat = r"(?:\d{1,2}(?:st|nd|rd|th)?[\s/.-]*(?:[A-Za-z]{3,9}|\d{1,2})[\s/,.-]*\d{2,4}|[A-Za-z]{3,9}\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{2,4})"
    rng = re.search(rf"({dt_pat})\s*(?:to|-|–|through)\s*({dt_pat})", head_text, re.I)
    if rng:
        return normalize_date(rng.group(1), fallback_date), normalize_date(rng.group(2), fallback_date)

    single = re.search(rf"(?:Statement\s+Date|Period\s+Ending|As\s+of|Dated)\s*:?\s*({dt_pat})", head_text, re.I)
    d = normalize_date(single.group(1), fallback_date) if single else fallback_date
    return d, d

def extract_balance(full_text: str, is_cc: bool, rules: dict):
    for pat in rules.get("balance_patterns", []):
        m = re.search(pat, full_text, re.I | re.M | re.S)
        if m:
            groups = [g for g in m.groups() if g]
            amt_str = groups[-1]
            curr = next((g.upper() for g in groups[:-1] if len(g) == 3 and g.isalpha()), "AED")
            return curr, fmt_bal(parse_signed_amt(amt_str), is_cc)

    if rules.get("use_last_ledger_cr_dr") and not is_cc:
        cr_matches = re.findall(r"([\d,]+\.\d{2})\s*(Cr|Dr)\b", full_text, re.I)
        if cr_matches:
            amt_str, side = cr_matches[-1]
            val = float(amt_str.replace(",", ""))
            return "AED", fmt_bal(-val if side.lower() == "dr" else val, False)

    lbl_m = re.search(r"(?<!CASHBACK\s)(?:Closing\s+Book\s+Balance|Closing\s+Balance|Ending\s+Balance)\s*(?:\(([A-Z]{3})\))?\s*:?\s*([A-Z]{3})?\s*([-+]?[\d,]+\.\d{2})", full_text, re.I)
    if lbl_m:
        curr = (lbl_m.group(1) or lbl_m.group(2) or "AED").upper()
        return curr, fmt_bal(float(lbl_m.group(3).replace(",", "")), is_cc)

    return "AED", "0.00"

def match_account(head_text: str, compact: str, bank: dict):
    norm_head = re.sub(r"[ \t]+", " ", head_text)
    flat_head = re.sub(r"\s+", " ", head_text).lower()
    for a in bank.get("accounts", []):
        must = a.get("must_contain", "")
        if must and must.lower() not in flat_head:
            continue

        raw_unmasked = a.get("account_numbers") or ([a["account_number"]] if a.get("account_number") else [])
        raw_masked = a.get("masked_numbers") or ([a["masked_number"]] if a.get("masked_number") else [])
        disp = a.get("account_display") or (raw_unmasked[0] if raw_unmasked else "UnknownAccount")

        for u in raw_unmasked:
            clean_u = re.sub(r"[\s-]+", "", u)
            if clean_u and clean_u in compact:
                return a, clean_u, disp

        for m in raw_masked:
            clean_m = re.sub(r"[ \t]+", " ", m).strip()
            if clean_m and clean_m in norm_head:
                return a, clean_m, disp

    return None, "UnknownAccount", "UnknownAccount"

def parse_pdf(pdf_bytes: bytes, bank: dict, fallback_date: str):
    pdf_bytes = pdf_bytes.lstrip()
    all_pages = PdfReader(io.BytesIO(pdf_bytes)).pages
    full_text = "\n".join(safe_extract_page(p, pdf_bytes, i) for i, p in enumerate(all_pages))
    head_text = "\n".join(safe_extract_page(p, pdf_bytes, i) for i, p in enumerate(all_pages[:2]))
    compact = re.sub(r"[\s-]+", "", head_text)

    matched_cfg, acct_clean, acct_display = match_account(head_text, compact, bank)
    is_cc = (matched_cfg.get("account_prefix", "").upper() == "CC") if matched_cfg else ("credit card" in head_text.lower())

    rules = (matched_cfg.get("parser_rules") if matched_cfg else None) or bank.get("parser_rules", {})
    start_date, end_date = extract_dates(head_text, fallback_date, rules)
    currency, balance_fmt = extract_balance(full_text, is_cc, rules)

    return matched_cfg, acct_clean, acct_display, start_date, end_date, end_date[:7], (f"{start_date}_to_{end_date}" if start_date != end_date else end_date), f"{start_date} to {end_date}", currency, balance_fmt

def safe_extract_text(pdf_bytes: bytes) -> str:
    pdf_bytes = pdf_bytes.lstrip()
    reader = PdfReader(BytesIO(pdf_bytes))
    return "\n".join(safe_extract_page(p, pdf_bytes, i) for i, p in enumerate(reader.pages))

def _parse_num(s: str) -> float:
    s = s.strip()
    neg = s.startswith("(") and s.endswith(")")
    val = float(s.strip("()").replace(",", ""))
    return -val if neg else val

def extract_extras(full_text: str, rules: dict) -> dict:
    extras = {}
    defaults = rules.get("extra_defaults", {})
    for key, pat in rules.get("extra_patterns", {}).items():
        m = re.search(pat, full_text, re.I | re.M)
        if m:
            raw = m.group(1).strip()
            if raw.startswith("(") and raw.endswith(")"):
                extras[key] = f"{_parse_num(raw):,.2f}"
            else:
                extras[key] = raw
        else:
            extras[key] = defaults.get(key, "")

    for key, rcfg in rules.get("extra_row_rules", {}).items():
        pat = rcfg["pattern"]
        inc = rcfg.get("include_regex", "")
        exc = rcfg.get("exclude_regex", "")
        mode = rcfg.get("mode", "count")
        total_val, count_val = 0.0, 0
        for m in re.finditer(pat, full_text, re.I | re.M):
            row_txt = m.group(0)
            if inc and not re.search(inc, row_txt, re.I):
                continue
            if exc and re.search(exc, row_txt, re.I):
                continue
            amt = _parse_num(m.group(1))
            if amt > 0:
                count_val += 1
                total_val += amt
        extras[key] = f"{total_val:,.2f}" if mode == "sum" else f"{count_val:,}"

    for key, formula in rules.get("extra_formulas", {}).items():
        if formula == "start_plus_add_minus_end":
            st = _parse_num(extras.get("start_fmt", "0"))
            raw_ad = _parse_num(extras.get("add_fmt", "0"))
            if raw_ad < 0:
                extras["add_fmt"] = "0.00"
                raw_ad = 0.0
            en = _parse_num(extras.get("end_fmt", "0"))
            extras[key] = f"{(st + raw_ad - en):,.2f}"

    return extras
