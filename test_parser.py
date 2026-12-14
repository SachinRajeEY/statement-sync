import json
import logging
import re
import warnings
from pathlib import Path

logging.getLogger("pypdf").setLevel(logging.ERROR)
warnings.filterwarnings("ignore", message=".*Advanced encoding.*")

from pdf_parser import extract_extras, parse_pdf, safe_extract_text

DIR = Path(__file__).resolve().parent
CONFIG_FILE = DIR / "bank_configs.json"
SECRETS_FILE = DIR / "secrets.json"

TOKEN_PATTERNS = {
    "prefix": r"[^/\\]+?",
    "holder_initials": r"[^/\\]+?",
    "account_prefix": r"[^/\\]+?",
    "account": r"[^/\\]+?",
    "account_display": r"[^/\\]+?",
    "last4": r"[A-Za-z0-9]{4}",
    "start_date": r"20\d{2}-\d{2}-\d{2}",
    "end_date": r"20\d{2}-\d{2}-\d{2}",
    "stmt_date": r"20\d{2}-\d{2}-\d{2}",
    "stmt_ym": r"20\d{2}-\d{2}",
    "period": r"20\d{2}-\d{2}-\d{2}\s+to\s+20\d{2}-\d{2}-\d{2}",
    "period_human": r"(?:20\d{2}-\d{2}-\d{2}\s+to\s+20\d{2}-\d{2}-\d{2}|20\d{2}-\d{2})",
    "currency": r"[A-Z]{3}",
    "balance_fmt": r"[-+]?[\d,]+\.\d{2}(?:\s*(?:Cr|Dr))?",
    "installment_fmt": r"[-+]?[\d,]+\.\d{2}",
    "start_fmt": r"[-+]?[\d,]+\.\d{2}",
    "add_fmt": r"[-+]?[\d,]+\.\d{2}",
    "trips_fmt": r"[\d,]+",
    "parking_fmt": r"[-+]?[\d,]+\.\d{2}",
    "used_fmt": r"[-+]?[\d,]+\.\d{2}",
    "total_fmt": r"[-+]?[\d,]+\.\d{2}",
    "tax_fmt": r"[-+]?[\d,]+\.\d{2}",
    "date": r"20\d{2}-\d{2}-\d{2}",
    "orig": r".+?",
}

def template_to_regex(tmpl: str) -> re.Pattern:
    parts = re.split(r"(\{[a-zA-Z0-9_]+\})", tmpl)
    out = "^"
    for part in parts:
        if part.startswith("{") and part.endswith("}"):
            tok = part[1:-1]
            out += TOKEN_PATTERNS.get(tok, r"[^/\\]+?")
        else:
            out += re.escape(part)
    out += r"(?:_\d+)?$"
    return re.compile(out)

def build_expected_filename(bank: dict, all_accts: list, acct_cfg: dict, pdf_bytes: bytes) -> str:
    has_literal_prefix = not acct_cfg["filename_template"].startswith("{")
    target_accts = [acct_cfg] if has_literal_prefix else all_accts
    full_bank = {**bank, "accounts": target_accts}
    matched_cfg, acct_clean, acct_disp, s_date, e_date, stmt_ym, period, period_human, curr, bal_fmt = parse_pdf(
        pdf_bytes, full_bank, "1999-01-01"
    )
    if not has_literal_prefix and matched_cfg and matched_cfg.get("secret_key") != acct_cfg.get("secret_key"):
        return ""
    use_cfg = matched_cfg or acct_cfg
    extras = extract_extras(safe_extract_text(pdf_bytes), use_cfg.get("parser_rules", {}))
    tmpl = use_cfg["filename_template"]
    fname = tmpl.format(
        prefix=bank["prefix"],
        holder_initials=use_cfg.get("holder_initials", ""),
        account_prefix=use_cfg.get("account_prefix", ""),
        account=acct_clean,
        account_display=acct_disp,
        last4=acct_clean[-4:],
        start_date=s_date,
        end_date=e_date,
        stmt_date=e_date,
        stmt_ym=stmt_ym,
        period=period,
        period_human=period_human,
        currency=use_cfg.get("currency") or curr,
        balance_fmt=bal_fmt,
        date="1999-01-01",
        orig="sample",
        **extras
    )
    if not fname.lower().endswith(".pdf"):
        fname += ".pdf"
    return re.sub(r'[\\/*?:"<>|]+', "_", fname)

def main():
    cfg = json.loads(CONFIG_FILE.read_text())
    secrets = json.loads(SECRETS_FILE.read_text()) if SECRETS_FILE.exists() else {}
    base_dir = Path(secrets.get("base_finance_dir", cfg.get("base_finance_dir", "")))
    acct_secrets = secrets.get("accounts", secrets)

    passed = failed = skipped = 0

    for bank in cfg["banks"]:
        if bank.get("disabled"):
            print(f"⏭️  SKIP bank [{bank['prefix']}]: disabled in bank_configs.json")
            skipped += 1
            continue

        all_accts = [{**a, **acct_secrets.get(a.get("secret_key", ""), {})} for a in bank.get("accounts", [])]
        for acct_cfg in all_accts:
            sk = acct_cfg.get("secret_key", "")
            if acct_cfg.get("disabled"):
                print(f"⏭️  SKIP [{sk}]: disabled in bank_configs.json")
                skipped += 1
                continue

            rel_folder = acct_cfg.get("target_folder")
            if not rel_folder:
                print(f"⚠️  SKIP [{sk}]: No target_folder configured")
                skipped += 1
                continue

            folder = Path(rel_folder) if Path(rel_folder).is_absolute() else base_dir / rel_folder
            if not folder.exists():
                print(f"⚠️  SKIP [{sk}]: Folder does not exist ({folder})")
                skipped += 1
                continue

            pat = template_to_regex(acct_cfg["filename_template"])
            matching_files = sorted(
                [p for p in folder.glob("*.pdf") if pat.match(p.name)],
                key=lambda p: p.name,
                reverse=True
            )[:6]

            if not matching_files:
                print(f"⚠️  SKIP [{sk}]: No matching PDFs found in {folder}")
                skipped += 1
                continue

            acct_ok = True
            checked = 0
            failures = []
            for pdf_path in matching_files:
                expected = build_expected_filename(bank, all_accts, acct_cfg, pdf_path.read_bytes())
                if not expected:
                    continue
                checked += 1
                norm_actual = re.sub(r"_\d+(?=\.pdf$)", "", pdf_path.name)
                if expected != norm_actual:
                    acct_ok = False
                    failures.append((pdf_path.name, expected))
                if checked >= 3:
                    break

            if checked == 0:
                print(f"⚠️  SKIP [{sk}]: No matching PDFs parsed for this account")
                skipped += 1
            elif acct_ok:
                print(f"✅ PASS [{sk}] ({checked} file(s) verified)")
                passed += 1
            else:
                print(f"❌ FAIL [{sk}] ({len(failures)}/{checked} failed):")
                for actual, exp in failures:
                    print(f"     Disk file : {actual}")
                    print(f"     Parsed as : {exp}")
                failed += 1

    print(f"\nSummary: {passed} passed, {failed} failed, {skipped} skipped.")

if __name__ == "__main__":
    main()
