import json
import base64, re, tempfile, time
from pathlib import Path
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from google_auth_oauthlib.flow import InstalledAppFlow
from pdf_parser import extract_extras, parse_pdf, safe_extract_text
import calendar
from datetime import datetime, timedelta

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
DIR = Path(__file__).resolve().parent
SECRETS_FILE = DIR / "secrets.json"

DIR = Path(__file__).resolve().parent
CONFIG_FILE = DIR / "bank_configs.json"
SECRETS_FILE = DIR / "secrets.json"
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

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

def save_pdf_bytes(
    pdf_bytes: bytes,
    bank: dict,
    base_dir: Path,
    today_str: str,
    orig_stem: str = "portal",
    downloaded_records: list = None,
) -> Path:
    pdf_bytes = pdf_bytes.lstrip()
    acct_cfg, acct_clean, acct_disp, s_date, e_date, stmt_ym, period, period_human, curr, bal_fmt = parse_pdf(
        pdf_bytes, bank, today_str
    )
    rel_folder = acct_cfg.get("target_folder") if acct_cfg else bank["fallback_folder"]
    tmpl = acct_cfg["filename_template"] if acct_cfg else bank["fallback_template"]
    out_dir = Path(rel_folder) if Path(rel_folder).is_absolute() else base_dir / rel_folder
    extras = extract_extras(safe_extract_text(pdf_bytes), acct_cfg.get("parser_rules", {}) if acct_cfg else {})

    fname = tmpl.format(
        prefix=bank["prefix"],
        holder_initials=acct_cfg.get("holder_initials", "") if acct_cfg else "",
        account_prefix=acct_cfg.get("account_prefix", "") if acct_cfg else "",
        account=acct_clean,
        account_display=acct_disp,
        last4=acct_clean[-4:],
        start_date=s_date,
        end_date=e_date,
        start_ym=s_date[:7],
        end_ym=e_date[:7],
        stmt_date=e_date,
        stmt_ym=stmt_ym,
        period=period,
        period_human=period_human,
        currency=(acct_cfg.get("currency") or curr) if acct_cfg else curr,
        balance_fmt=bal_fmt,
        date=today_str,
        orig=orig_stem,
        **extras
    )
    if not fname.lower().endswith(".pdf"):
        fname += ".pdf"
    fname = re.sub(r'[\\/*?:"<>|]+', "_", fname)
    dest = unique_path(out_dir, fname)
    dest.write_bytes(pdf_bytes)
    print(f"✅ Saved -> {dest}")
    verify_saved_file(dest, bank, acct_cfg)

    if acct_cfg:
        secrets = json.loads(SECRETS_FILE.read_text()) if SECRETS_FILE.exists() else {}
        update_task_sheet(secrets, acct_cfg, e_date, s_date)
        if downloaded_records is not None:
            downloaded_records.append({"dest": dest, "acct_cfg": acct_cfg, "s_date": s_date, "e_date": e_date})

    return dest

def save_downloaded_pdf(
    download,
    bank: dict,
    base_dir: Path,
    today_str: str,
    orig_stem: str = "portal",
    downloaded_records: list = None,
) -> Path:
    tmp_path = Path(download.path())
    pdf_bytes = tmp_path.read_bytes()
    return save_pdf_bytes(
        pdf_bytes,
        bank,
        base_dir,
        today_str,
        orig_stem=orig_stem,
        downloaded_records=downloaded_records,
    )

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

def get_sheets_svc(secrets: dict):
    gs_cfg = secrets.get("google_sheet", {})
    if not gs_cfg or not gs_cfg.get("spreadsheet_id"):
        return None
    creds_p = DIR / gs_cfg.get("credentials_file", "credentials.json")
    token_p = DIR / gs_cfg.get("token_file", "token_sheets.json")
    if not creds_p.exists():
        print(f"⚠️  Missing {creds_p} for Google Sheets")
        return None
    creds = Credentials.from_authorized_user_file(str(token_p), SHEETS_SCOPES) if token_p.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                token_p.unlink(missing_ok=True)
                creds = None
        if not creds or not creds.valid:
            flow = InstalledAppFlow.from_client_secrets_file(str(creds_p), SHEETS_SCOPES)
            creds = flow.run_local_server(port=0)
        token_p.write_text(creds.to_json())
    return build("sheets", "v4", credentials=creds)

def _add_months(dt: datetime, months: int) -> datetime:
    month_idx = dt.month - 1 + months
    year = dt.year + month_idx // 12
    month = month_idx % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)

def _parse_sheet_date(val):
    if isinstance(val, (int, float)):
        return datetime(1899, 12, 30) + timedelta(days=int(val))
    s = str(val or "").replace("\xa0", " ").strip()
    if s.isdigit():
        return datetime(1899, 12, 30) + timedelta(days=int(s))
    s_no_dow = re.sub(r"^[A-Za-z]+,?\s+", "", s).strip()
    for fmt in ("%d%b%y", "%d %b %y", "%d %b %Y", "%d-%b-%Y", "%d-%b-%y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s_no_dow, fmt)
        except ValueError:
            continue
    return None

def update_task_sheet(secrets: dict, acct_cfg: dict, stmt_end_date: str, stmt_start_date: str = ""):
    if not acct_cfg:
        return
    sheet_key = (acct_cfg.get("sheet_key") or "").strip()
    gs_cfg = secrets.get("google_sheet", {})
    if not sheet_key or not gs_cfg.get("spreadsheet_id"):
        return

    svc = get_sheets_svc(secrets)
    if not svc:
        return

    spreadsheet_id = gs_cfg["spreadsheet_id"]
    sheet_name = gs_cfg.get("sheet_name", "Sheet1")
    read_range = f"'{sheet_name}'!A:H"

    res = svc.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=read_range,
        valueRenderOption="UNFORMATTED_VALUE"
    ).execute()
    rows = res.get("values", [])

    try:
        new_stmt_dt = datetime.strptime(stmt_end_date[:10], "%Y-%m-%d")
    except ValueError:
        return

    new_start_dt = None
    if stmt_start_date:
        try:
            new_start_dt = datetime.strptime(stmt_start_date[:10], "%Y-%m-%d")
        except ValueError:
            pass
    if not new_start_dt:
        new_start_dt = _add_months(new_stmt_dt.replace(day=1), -2)

    new_comment_date_str = new_stmt_dt.strftime("%d %b %Y")
    new_qtr_range_str = f"{new_start_dt.strftime('%b%Y')} to {new_stmt_dt.strftime('%b%Y')}"

    updated_any = False
    for r_idx, row in enumerate(rows, start=1):
        row_status = str(row[4]).strip().lower() if len(row) > 4 else ""
        row_key = str(row[6]).strip() if len(row) > 6 else ""
        if row_key != sheet_key or row_status != "scheduled":
            continue

        cur_date_val = row[0] if len(row) > 0 else ""
        cur_comment = str(row[5]).strip() if len(row) > 5 else ""
        freq = (str(row[7]).strip() if len(row) > 7 and str(row[7]).strip() else acct_cfg.get("frequency", "Monthly")).lower()
        months_to_add = 3 if "quarter" in freq else 1

        m_qtr = re.search(r"\b([A-Za-z]{3}\d{4})\s+to\s+([A-Za-z]{3}\d{4})\b", cur_comment)
        m_existing = re.search(r"\b(\d{1,2}\s+[A-Za-z]{3}\s+\d{4})\b", cur_comment)

        existing_ym = ""
        if m_qtr:
            try:
                existing_ym = datetime.strptime(m_qtr.group(2), "%b%Y").strftime("%Y-%m")
            except ValueError:
                pass
        elif m_existing:
            try:
                existing_ym = datetime.strptime(m_existing.group(1), "%d %b %Y").strftime("%Y-%m")
            except ValueError:
                pass

        if existing_ym and existing_ym >= new_stmt_dt.strftime("%Y-%m"):
            print(f"⏭️  Sheet row {r_idx} ({sheet_key}) already updated through {existing_ym}")
            continue

        cur_dt = _parse_sheet_date(cur_date_val)
        next_date_iso = _add_months(cur_dt, months_to_add).strftime("%Y-%m-%d") if cur_dt else str(cur_date_val)

        if m_qtr:
            new_comment = cur_comment[:m_qtr.start()] + new_qtr_range_str + cur_comment[m_qtr.end():]
        elif m_existing:
            new_comment = cur_comment[:m_existing.start()] + new_comment_date_str + cur_comment[m_existing.end():]
        elif "quarter" in freq:
            new_comment = f"Downloaded {new_qtr_range_str} TDS Certificate"
        else:
            new_comment = f"Downloaded {new_comment_date_str} Statement"

        svc.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={
                "valueInputOption": "USER_ENTERED",
                "data": [
                    {"range": f"'{sheet_name}'!A{r_idx}", "values": [[next_date_iso]]},
                    {"range": f"'{sheet_name}'!F{r_idx}", "values": [[new_comment]]},
                ],
            },
        ).execute()
        print(f"📊 Updated Google Sheet row {r_idx} ({sheet_key}): Next Run Date -> {next_date_iso}, Comments -> {new_comment!r}")
        updated_any = True

    if not updated_any:
        print(f"ℹ️  No un-updated Scheduled row matched sheet_key={sheet_key!r} in '{sheet_name}'")

def _parse_comment_ym(comment: str) -> str:
    m_qtr = re.search(r"\b([A-Za-z]{3}\d{4})\s+to\s+([A-Za-z]{3}\d{4})\b", comment)
    if m_qtr:
        try:
            return datetime.strptime(m_qtr.group(2), "%b%Y").strftime("%Y-%m")
        except ValueError:
            pass
    m_c = re.search(r"\b(\d{1,2}\s+[A-Za-z]{3}\s+\d{4})\b", comment)
    if m_c:
        try:
            return datetime.strptime(m_c.group(1), "%d %b %Y").strftime("%Y-%m")
        except ValueError:
            pass
    return ""

def _file_matches_account(fname: str, acct: dict) -> bool:
    tmpl = acct.get("filename_template", "")
    checks = []
    if "{prefix}" in tmpl and acct.get("_bank_prefix"):
        checks.append(acct["_bank_prefix"])
    if "{account_prefix}" in tmpl and acct.get("account_prefix"):
        checks.append(acct["account_prefix"])
    if "{account_display}" in tmpl and acct.get("account_display"):
        checks.append(acct["account_display"])
    if "{last4}" in tmpl:
        raw_num = acct.get("account_number") or (acct.get("account_numbers") or [""])[0] or (acct.get("masked_numbers") or [""])[0]
        digits = re.sub(r"\D", "", raw_num)
        if len(digits) >= 4:
            checks.append(digits[-4:])
    static_parts = [s.strip(" -_.") for s in re.split(r"\{[^}]+\}", Path(tmpl).stem) if len(s.strip(" -_.")) >= 3]
    for sp in static_parts:
        if sp not in (acct.get("_bank_prefix", ""), "Form 16A", "to"):
            checks.append(sp)
    return all(c.lower() in fname.lower() for c in checks)

def _latest_folder_file(folder: Path, acct: dict):
    if not folder.exists():
        return None, False, "FOLDER MISSING"
    all_pdfs = sorted(folder.glob("*.pdf"))
    pdfs = [p for p in all_pdfs if _file_matches_account(p.name, acct)]
    if not pdfs:
        return None, False, f"NO MATCHING PDFs (total={len(all_pdfs)})"
    best_dt, best_has_day, best_name = None, False, ""
    for p in pdfs:
        full_dates = re.findall(r"\b(20\d{2}-\d{2}-\d{2})\b", p.name)
        ym_dates = re.findall(r"\b(20\d{2}-\d{2})\b", p.name)
        dt, has_day = None, False
        if full_dates:
            try:
                dt = datetime.strptime(full_dates[-1], "%Y-%m-%d")
                has_day = True
            except ValueError:
                pass
        elif ym_dates:
            try:
                dt = datetime.strptime(ym_dates[-1] + "-01", "%Y-%m-%d")
            except ValueError:
                pass
        if dt and (best_dt is None or dt > best_dt):
            best_dt, best_has_day, best_name = dt, has_day, p.name
    return best_dt, best_has_day, best_name or pdfs[-1].name

def _parse_comment_dt(comment: str):
    m_qtr = re.search(r"\b([A-Za-z]{3}\d{4})\s+to\s+([A-Za-z]{3}\d{4})\b", comment)
    if m_qtr:
        try:
            return datetime.strptime(m_qtr.group(2), "%b%Y"), False
        except ValueError:
            pass
    m_c = re.search(r"\b(\d{1,2}\s+[A-Za-z]{3}\s+\d{4})\b", comment)
    if m_c:
        try:
            return datetime.strptime(m_c.group(1), "%d %b %Y"), True
        except ValueError:
            pass
    return None, False

def _load_scheduled_sheet_rows(svc, spreadsheet_id: str, sheet_name: str) -> dict:
    rows = svc.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A:H",
        valueRenderOption="UNFORMATTED_VALUE",
    ).execute().get("values", [])

    sheet_by_key = {}
    for r_idx, row in enumerate(rows[1:], start=2):
        status = str(row[4]).strip() if len(row) > 4 else ""
        skey = str(row[6]).strip() if len(row) > 6 else ""
        if skey and status.lower() == "scheduled":
            dt_a = _parse_sheet_date(row[0]) if len(row) > 0 else None
            sheet_by_key.setdefault(skey, []).append({
                "row_num": r_idx,
                "next_run_dt": dt_a,
                "next_run_str": dt_a.strftime("%Y-%m-%d") if dt_a else "NONE",
                "task": str(row[3]).strip() if len(row) > 3 else "",
                "comment": str(row[5]).strip() if len(row) > 5 else "",
                "freq": str(row[7]).strip() if len(row) > 7 else "Monthly",
            })
    return sheet_by_key

def run_post_sync_audit(
    cfg: dict,
    secrets: dict,
    base_dir: Path,
    today_str: str,
    downloaded_records: list = None,
    mode: str = "all",
):
    downloaded_records = downloaded_records or []
    gs_cfg = secrets.get("google_sheet", {})
    if not gs_cfg.get("spreadsheet_id"):
        print("ℹ️  Skipping Google Sheet post-sync audit (no spreadsheet_id configured).")
        return

    svc = get_sheets_svc(secrets)
    if not svc:
        return

    spreadsheet_id = gs_cfg["spreadsheet_id"]
    sname = gs_cfg.get("sheet_name", "Sheet1")
    sheet_by_key = _load_scheduled_sheet_rows(svc, spreadsheet_id, sname)

    print("\n" + "=" * 70)
    print("📋 POST-SYNC VERIFICATION & PENDING STATEMENT REPORT")
    print("=" * 70)

    # --- PART 1: Verify files downloaded during this run ---
    if not downloaded_records:
        print("1️⃣  Downloads in this run: 0 new files downloaded.")
    else:
        print(f"1️⃣  Verifying {len(downloaded_records)} downloaded file(s) against Google Sheet:")
        for rec in downloaded_records:
            dest: Path = rec["dest"]
            acct_cfg: dict = rec.get("acct_cfg") or {}
            e_date: str = rec.get("e_date", "")
            file_ym = e_date[:7] if len(e_date) >= 7 else ""
            skey = (acct_cfg.get("sheet_key") or "").strip()

            issues = []
            if not dest.exists() or dest.stat().st_size == 0:
                issues.append("File missing or empty on disk")
            if any(bad in dest.name for bad in ("1999-01", "UnknownAccount", "AED 0.00")):
                issues.append("Fallback placeholder in filename")

            if not skey:
                issues.append("No sheet_key configured for account")
            elif skey not in sheet_by_key:
                issues.append(f"sheet_key {skey!r} not found as Scheduled in Sheet")
            else:
                for srow in sheet_by_key[skey]:
                    c_ym = _parse_comment_ym(srow["comment"])
                    if file_ym and c_ym < file_ym:
                        issues.append(f"Row {srow['row_num']} Comment ({srow['comment']!r}) behind file period ({file_ym})")
                    if srow["next_run_str"] == "NONE" or (file_ym and srow["next_run_str"][:7] <= file_ym):
                        issues.append(f"Row {srow['row_num']} Next Run Date ({srow['next_run_str']}) not after {file_ym}")
            if issues:
                print(f"   ⚠️  VERIFY ALERT [{dest.name}]: {' | '.join(issues)}")
            else:
                srow = sheet_by_key[skey][0]
                print(f"   ✅ Verified [{dest.name}] -> Row {srow['row_num']} ({skey}): NextRun={srow['next_run_str']}, Comment={srow['comment']!r}")

    # --- RECONCILE: Sync Google Sheet from latest PDFs on disk if Sheet is behind ---
    acct_secrets = secrets.get("accounts", secrets)
    reconciled_any = False
    for bank in cfg.get("banks", []):
        if bank.get("disabled"):
            continue
        channel = "Portal" if bank.get("portal_only") else "Email"
        if mode == "email" and channel != "Email":
            continue
        if mode == "portal" and channel != "Portal":
            continue
        for acct in bank.get("accounts", []):
            if acct.get("disabled"):
                continue
            sk = acct.get("secret_key", "")
            merged = {"_bank_prefix": bank["prefix"], **acct, **acct_secrets.get(sk, {})}
            skey = (merged.get("sheet_key") or "").strip()
            if not skey or skey not in sheet_by_key:
                continue
            rel = merged.get("target_folder", "")
            f_path = Path(rel) if Path(rel).is_absolute() else base_dir / rel
            newest_dt, _, _ = _latest_folder_file(f_path, merged)
            if not newest_dt:
                continue
            file_ym = newest_dt.strftime("%Y-%m")
            for srow in sheet_by_key[skey]:
                c_dt, _ = _parse_comment_dt(srow["comment"])
                c_ym = c_dt.strftime("%Y-%m") if c_dt else ""
                if not c_ym or file_ym > c_ym:
                    update_task_sheet(secrets, merged, newest_dt.strftime("%Y-%m-%d"))
                    reconciled_any = True
                elif file_ym == c_ym and srow["next_run_dt"] and srow["next_run_str"] <= today_str:
                    months_to_add = 3 if "quarter" in srow["freq"].lower() else 1
                    fixed_next = _add_months(srow["next_run_dt"], months_to_add).strftime("%Y-%m-%d")
                    svc.spreadsheets().values().update(
                        spreadsheetId=spreadsheet_id,
                        range=f"'{sname}'!A{srow['row_num']}",
                        valueInputOption="USER_ENTERED",
                        body={"values": [[fixed_next]]},
                    ).execute()
                    print(f"📊 Reconciled Google Sheet row {srow['row_num']} ({skey}): Next Run Date -> {fixed_next}")
                    reconciled_any = True

    if reconciled_any:
        sheet_by_key = _load_scheduled_sheet_rows(svc, spreadsheet_id, sname)

    # --- PART 2: Full 3-way alignment check across all active accounts ---
    cfg_by_key = {}
    key_channel = {}
    for bank in cfg.get("banks", []):
        if bank.get("disabled"):
            continue
        channel = "Portal" if bank.get("portal_only") else "Email"
        for acct in bank.get("accounts", []):
            if acct.get("disabled"):
                continue
            sk = acct.get("secret_key", "")
            merged = {"_bank_prefix": bank["prefix"], **acct, **acct_secrets.get(sk, {})}
            skey = (merged.get("sheet_key") or "").strip()
            if skey:
                key_channel[skey] = (channel, bank["prefix"])
                if mode == "email" and channel != "Email":
                    continue
                if mode == "portal" and channel != "Portal":
                    continue
                cfg_by_key.setdefault(skey, []).append(merged)

    ok_3way, exceptions_3way = 0, []
    for skey, acct_list in sorted(cfg_by_key.items()):
        if skey not in sheet_by_key:
            exceptions_3way.append(f"Key={skey} missing from Scheduled rows in Sheet")
            continue
        newest_dt, newest_has_day, newest_name = None, False, ""
        for a in acct_list:
            rel = a.get("target_folder", "")
            f_path = Path(rel) if Path(rel).is_absolute() else base_dir / rel
            dt, has_day, fname = _latest_folder_file(f_path, a)
            if dt and (newest_dt is None or dt > newest_dt):
                newest_dt, newest_has_day, newest_name = dt, has_day, fname
            elif not newest_dt and not newest_name:
                newest_name = fname

        for srow in sheet_by_key[skey]:
            reasons = []
            c_dt, c_has_day = _parse_comment_dt(srow["comment"])
            f_disp = newest_dt.strftime("%Y-%m-%d" if newest_has_day else "%Y-%m") if newest_dt else newest_name
            c_disp = c_dt.strftime("%Y-%m-%d" if c_has_day else "%Y-%m") if c_dt else "NONE"
            a_disp = srow["next_run_str"]

            if not newest_dt:
                reasons.append(f"Folder issue: {newest_name}")
            if not c_dt:
                reasons.append(f"Unparseable comment: {srow['comment']!r}")
            if newest_dt and c_dt:
                if newest_dt.strftime("%Y-%m") != c_dt.strftime("%Y-%m"):
                    reasons.append(f"Month mismatch: Folder={f_disp} vs Comment={c_disp}")
                elif newest_has_day and c_has_day and newest_dt.day != c_dt.day:
                    reasons.append(f"Day mismatch: Folder={f_disp} vs Comment={c_disp}")
            if a_disp == "NONE":
                reasons.append("Missing NextRun date in Col A")
            elif newest_dt and a_disp[:7] <= newest_dt.strftime("%Y-%m"):
                reasons.append(f"NextRun ({a_disp}) not after latest file ({f_disp})")

            if reasons:
                exceptions_3way.append(f"Row {srow['row_num']:03d} | {skey} | {' | '.join(reasons)} [File: {newest_name}]")
            else:
                ok_3way += 1

    total_3way = ok_3way + len(exceptions_3way)
    print(f"\n2️⃣  Full 3-Way Disk/Sheet Alignment ({mode.upper()} scope): {ok_3way}/{total_3way} in sync")
    for exc in exceptions_3way:
        print(f"   ⚠️  3-WAY EXCEPTION: {exc}")

    # --- PART 3: Unconditional check of overdue / pending expected statements ---
    today_dt = datetime.strptime(today_str[:10], "%Y-%m-%d")
    overdue_email, overdue_portal = [], []
    for skey, srows in sorted(sheet_by_key.items()):
        channel, _ = key_channel.get(skey, ("Other", ""))
        if mode == "email" and channel != "Email":
            continue
        if mode == "portal" and channel != "Portal":
            continue
        for srow in srows:
            n_dt = srow["next_run_dt"]
            if n_dt and n_dt <= today_dt:
                days_late = (today_dt - n_dt).days
                entry = f"Row {srow['row_num']:03d} | {skey:<34} | Due={srow['next_run_str']} ({days_late}d ago) | {srow['task']} | Last={srow['comment']!r}"
                if channel == "Portal":
                    overdue_portal.append(entry)
                else:
                    overdue_email.append(entry)

    print(f"\n3️⃣  Pending / Overdue Expected Statements as of {today_str}:")
    if mode in ("all", "email"):
        print(f"   📧 Expected via Email but NOT yet received ({len(overdue_email)}):")
        for line in overdue_email:
            print(f"      ⚠️  {line}")
    if mode in ("all", "portal"):
        print(f"   🌐 Expected via Portal but NOT yet downloaded ({len(overdue_portal)}):")
        for line in overdue_portal:
            print(f"      ⚠️  {line}")
    if not overdue_email and not overdue_portal:
        print("   🎉 None — all scheduled statements up to today have been received/downloaded!")
    print("=" * 70 + "\n")
