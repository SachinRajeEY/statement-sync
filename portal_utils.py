import base64, re, tempfile, time
from pathlib import Path
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from pdf_parser import extract_extras, parse_pdf, safe_extract_text

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
DIR = Path(__file__).resolve().parent

def get_gmail_svc(secrets: dict, gmail_id: str = "sachinvraje"):
    g_acct = next((g for g in secrets.get("gmail_accounts", []) if g["id"] == gmail_id), None)
    if not g_acct:
        return None
    token_p = DIR / g_acct["token_file"]
    if not token_p.exists():
        return None
    creds = Credentials.from_authorized_user_file(str(token_p), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_p.write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds)

def _read_payload_text(payload: dict) -> str:
    chunks = []
    def walk(part):
        if "parts" in part:
            for p in part["parts"]:
                walk(p)
        else:
            data = part.get("body", {}).get("data", "")
            if data:
                try:
                    chunks.append(base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore"))
                except Exception:
                    pass
    walk(payload)
    return " ".join(chunks)

def fetch_recent_otp(gmail_svc, after_ts: int, timeout_sec: int = 60, sender_query: str = "etisalat OR eand OR dewa") -> str:
    if not gmail_svc:
        return ""
    print("⏳ Waiting for 6-digit OTP email...")
    deadline = time.time() + timeout_sec
    seen = set()
    while time.time() < deadline:
        q = f'-in:trash ({sender_query}) (OTP OR "verification code" OR "security code" OR "one time" OR "one-time") newer_than:1d'
        msgs = gmail_svc.users().messages().list(userId="me", q=q, maxResults=5).execute().get("messages", [])
        for stub in msgs:
            if stub["id"] in seen:
                continue
            seen.add(stub["id"])
            msg = gmail_svc.users().messages().get(userId="me", id=stub["id"], format="full").execute()
            internal_sec = int(msg.get("internalDate", "0")) // 1000
            if internal_sec < after_ts - 5:
                continue
            snippet = msg.get("snippet", "")
            raw_body = _read_payload_text(msg["payload"])
            clean_body = re.sub(r"<[^>]+>", " ", raw_body)
            m = (
                re.search(r"(?:security\s+code|verification\s+code|one\s+time\s+password|otp)[^\d]{0,30}(\d{6})\b", clean_body, re.I)
                or re.search(r"\b(\d{6})\b", snippet)
                or re.search(r"\b(\d{6})\b", clean_body)
            )
            if m:
                print(f"🔑 Found OTP in Gmail: {m.group(1)} (moving OTP email to Trash)")
                try:
                    gmail_svc.users().messages().trash(userId="me", id=stub["id"]).execute()
                except Exception as e:
                    print(f"⚠️ Could not trash OTP email: {e}")
                return m.group(1)
        time.sleep(3)
    return ""

def get_latest_saved_ym(bank: dict, base_dir: Path) -> str:
    latest = ""
    for a in bank.get("accounts", []):
        rel = a.get("target_folder", "")
        if not rel:
            continue
        folder = Path(rel) if Path(rel).is_absolute() else base_dir / rel
        if not folder.exists():
            continue
        for pdf in folder.iterdir():
            if not pdf.is_file() or pdf.suffix.lower() != ".pdf":
                continue
            m = re.search(r"\b(20\d{2}-\d{2})\b", pdf.name)
            if m and m.group(1) > latest:
                latest = m.group(1)
    return latest

def unique_path(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    p, c = folder / name, 1
    while p.exists():
        p = folder / f"{Path(name).stem}_{c}{Path(name).suffix}"
        c += 1
    return p

def save_pdf_bytes(pdf_bytes: bytes, bank: dict, base_dir: Path, today_str: str, orig_stem: str, latest_ym: str = "", check_latest: bool = False):
    should_split = bank.get("split_pages") or any(a.get("split_pages") for a in bank.get("accounts", []))
    if should_split:
        from io import BytesIO
        from pypdf import PdfReader, PdfWriter
        reader = PdfReader(BytesIO(pdf_bytes))
        if len(reader.pages) >= 3:
            common_page = reader.pages[-1]
            no_split_bank = {
                **bank,
                "split_pages": False,
                "accounts": [{**a, "split_pages": False} for a in bank.get("accounts", [])],
            }
            for idx in range(len(reader.pages) - 1):
                writer = PdfWriter()
                writer.add_page(reader.pages[idx])
                writer.add_page(common_page)
                buf = BytesIO()
                writer.write(buf)
                save_pdf_bytes(buf.getvalue(), no_split_bank, base_dir, today_str, f"{orig_stem}_p{idx+1}", latest_ym, check_latest)
            return

    acct_cfg, acct_clean, acct_disp, s_date, e_date, stmt_ym, period, period_human, curr, bal_fmt = parse_pdf(
        pdf_bytes, bank, today_str
    )

    rel_folder = acct_cfg.get("target_folder") if acct_cfg else bank["fallback_folder"]
    tmpl = acct_cfg["filename_template"] if acct_cfg else bank["fallback_template"]
    out_dir = Path(rel_folder) if Path(rel_folder).is_absolute() else base_dir / rel_folder

    if (check_latest or latest_ym) and acct_cfg:
        acct_latest = get_latest_saved_ym({**bank, "accounts": [acct_cfg]}, base_dir)
        if acct_latest and stmt_ym and stmt_ym <= acct_latest:
            print(f"⏭️  Skipping {acct_disp} ({stmt_ym}) — already up to date (latest: {acct_latest})")
            return

    extras = extract_extras(safe_extract_text(pdf_bytes), acct_cfg.get("parser_rules", {}) if acct_cfg else {})

    fname = tmpl.format(
        prefix=bank["prefix"], holder_initials=acct_cfg.get("holder_initials", "") if acct_cfg else "",
        account_prefix=acct_cfg.get("account_prefix", "") if acct_cfg else "",
        account=acct_clean, account_display=acct_disp, last4=acct_clean[-4:],
        start_date=s_date, end_date=e_date, stmt_date=e_date, stmt_ym=stmt_ym,
        period=period, period_human=period_human,
        currency=(acct_cfg.get("currency") or curr) if acct_cfg else curr,
        balance_fmt=bal_fmt, date=today_str, orig=orig_stem, **extras
    )
    if not fname.lower().endswith(".pdf"):
        fname += ".pdf"
    fname = re.sub(r'[\\/*?:"<>|]+', "_", fname)
    dest = unique_path(out_dir, fname)
    dest.write_bytes(pdf_bytes)
    print(f"✅ Saved -> {dest}")
    verify_saved_file(dest, bank, acct_cfg)

def save_downloaded_pdf(download, bank: dict, base_dir: Path, today_str: str, latest_ym: str):
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    download.save_as(str(tmp_path))
    pdf_bytes = tmp_path.read_bytes()
    tmp_path.unlink(missing_ok=True)
    save_pdf_bytes(pdf_bytes, bank, base_dir, today_str, Path(download.suggested_filename).stem, latest_ym)

def extract_email_link(payload: dict, link_text_regex: str, domain_hint: str = ""):
    html_parts = []
    def walk(part):
        data = part.get("body", {}).get("data", "")
        if data:
            html_parts.append(base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore"))
        for sub in part.get("parts", []) or []:
            walk(sub)
    walk(payload)
    body_html = "\n".join(html_parts)

    if domain_hint:
        m_dom = re.search(rf'href=["\'](https?://[^"\']*{re.escape(domain_hint)}[^"\']*)["\']', body_html, re.I)
        if m_dom:
            return m_dom.group(1).replace("&amp;", "&")

    m = re.search(rf'<a[^>]+href=["\']([^"\']+)["\'][^>]*>[\s\S]{{0,500}}?{link_text_regex}', body_html, re.I)
    if m:
        return m.group(1).replace("&amp;", "&")
    return None

def verify_saved_file(dest: Path, bank: dict, acct_cfg: dict = None, extracted_date_ok: bool = True) -> bool:
    """Independently cross-validates the newly saved file against previous statements & sanity rules."""
    if not acct_cfg:
        print(f"⚠️  VERIFY ALERT: Saved to Unmatched -> {dest.name}")
        return False

    issues = []
    if not extracted_date_ok:
        issues.append("Statement end date missed or >= email receipt date")

    disp = acct_cfg.get("account_display", "")
    last4 = re.sub(r"\D", "", disp or acct_cfg.get("account_number", ""))[-4:]
    siblings = sorted(
        [
            p for p in dest.parent.iterdir()
            if p.is_file() and p.suffix.lower() == ".pdf" and p.name != dest.name
            and (not last4 or last4 in p.name or (disp and disp in p.name))
        ],
        key=lambda f: f.name,
        reverse=True,
    )

    new_ym_m = re.search(r"\b(20\d{2}-\d{2})\b", dest.name)
    new_bal_m = re.search(r"([-+]?[\d,]+\.\d{2})(?:\s*(?:Cr|Dr))?\.pdf$", dest.name, re.I)

    if siblings:
        prev = siblings[0]
        prev_ym_m = re.search(r"\b(20\d{2}-\d{2})\b", prev.name)
        prev_bal_m = re.search(r"([-+]?[\d,]+\.\d{2})(?:\s*(?:Cr|Dr))?\.pdf$", prev.name, re.I)

        if new_ym_m and prev_ym_m and new_ym_m.group(1) <= prev_ym_m.group(1):
            issues.append(f"Period {new_ym_m.group(1)} is not newer than previous file ({prev.name})")

        if prev_bal_m and prev_bal_m.group(1) != "0.00":
            try:
                import fitz
                with fitz.open(str(dest)) as doc:
                    txt = "\n".join(doc[i].get_text("text") for i in range(min(2, len(doc))))
                if prev_bal_m.group(1) not in txt:
                    issues.append(f"Previous balance ({prev_bal_m.group(1)}) not found on pages 1-2 of new PDF")
            except Exception:
                pass

    if not issues:
        return True

    print(f"⚠️  VERIFY WARNING for {dest.name}:")
    for iss in issues:
        print(f"     • {iss}")
    return False
