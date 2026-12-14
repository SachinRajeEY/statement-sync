import base64
import io
import json
import re
from datetime import datetime
from pathlib import Path

import fitz
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from pypdf import PdfReader, PdfWriter

from pdf_parser import extract_extras, parse_pdf, safe_extract_text

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
DIR = Path(__file__).resolve().parent
CONFIG_FILE = DIR / "bank_configs.json"
SECRETS_FILE = DIR / "secrets.json"

def get_service(creds_path: Path, token_path: Path):
    creds = Credentials.from_authorized_user_file(str(token_path), SCOPES) if token_path.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                token_path.unlink(missing_ok=True)
                creds = None
        if not creds or not creds.valid:
            flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds)

def iter_parts(payload: dict):
    if "parts" in payload:
        for p in payload["parts"]:
            yield from iter_parts(p)
    else:
        yield payload

def unique_path(folder: Path, filename: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / filename
    stem, ext, counter = dest.stem, dest.suffix, 1
    while dest.exists():
        dest = folder / f"{stem}_{counter}{ext}"
        counter += 1
    return dest

def verify_saved_file(dest: Path, bank: dict, acct_cfg: dict):
    if not acct_cfg:
        print(f"⚠️  VERIFY ALERT: Saved to Unmatched -> {dest.name}")
        return
    if not dest.exists() or dest.stat().st_size == 0:
        print(f"❌ VERIFY ALERT: Missing or empty file -> {dest}")
        return
    if "1999-01" in dest.name or "UnknownAccount" in dest.name or "AED 0.00" in dest.name:
        print(f"⚠️  VERIFY ALERT: Fallback value in filename -> {dest.name}")

def unlock_pdf(pdf_bytes: bytes, passwords: list) -> bytes:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    if not reader.is_encrypted:
        return pdf_bytes
    for pw in passwords:
        if not pw:
            continue
        try:
            res = reader.decrypt(pw)
            if res:
                writer = PdfWriter()
                for page in reader.pages:
                    writer.add_page(page)
                buf = io.BytesIO()
                writer.write(buf)
                return buf.getvalue()
        except Exception:
            pass
        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            if doc.authenticate(pw):
                out = doc.tobytes()
                doc.close()
                return out
            doc.close()
        except Exception:
            pass
    raise RuntimeError("File has not been decrypted")

def main():
    cfg = json.loads(CONFIG_FILE.read_text())
    secrets = json.loads(SECRETS_FILE.read_text()) if SECRETS_FILE.exists() else {}
    base_dir = Path(secrets.get("base_finance_dir", cfg.get("base_finance_dir", "")))
    gmail_accounts = secrets.get("gmail_accounts", cfg.get("gmail_accounts", []))
    acct_secrets = secrets.get("accounts", secrets)
    today_str = datetime.now().strftime("%Y-%m-%d")

    services = {}
    for g_acct in gmail_accounts:
        creds_p = DIR / g_acct["credentials_file"]
        if not creds_p.exists():
            print(f"❌ Missing {creds_p}")
            continue
        services[g_acct["id"]] = get_service(creds_p, DIR / g_acct["token_file"])

    for bank in cfg["banks"]:
        if bank.get("disabled"):
            print(f"⏭️  Skipping bank [{bank['prefix']}] — disabled in bank_configs.json")
            continue

        if bank.get("portal_only"):
            continue

        active_accts = []
        for a in bank.get("accounts", []):
            if a.get("disabled"):
                print(f"⏭️  Skipping account [{a.get('secret_key')}] — disabled in bank_configs.json")
            else:
                active_accts.append(a)
        if not active_accts:
            continue

        merged_accts = []
        for acct in active_accts:
            sk = acct.get("secret_key", "")
            merged_accts.append({**acct, **acct_secrets.get(sk, {})})
        bank = {**bank, "accounts": merged_accts}

        target_gmail_ids = list({a.get("gmail_id") for a in merged_accts if a.get("gmail_id")}) or list(services.keys())

        for gid in target_gmail_ids:
            svc = services.get(gid)
            if not svc:
                continue

            bank_accts = [a for a in merged_accts if a.get("gmail_id", gid) == gid]
            if not bank_accts:
                continue
            scoped_bank = {**bank, "accounts": bank_accts}

            q = f'in:inbox label:"{bank["gmail_label"]}" has:attachment {bank.get("keywords", "")}'.strip()
            msgs = svc.users().messages().list(userId="me", q=q, maxResults=100).execute().get("messages", [])
            if not msgs:
                continue

            print(f"📧 Found {len(msgs)} email(s) for {bank['prefix']} ({gid}).")
            for stub in reversed(msgs):
                msg = svc.users().messages().get(userId="me", id=stub["id"], format="full").execute()
                hdrs = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
                meta = f"[{hdrs.get('date', 'Unknown Date')} | {hdrs.get('from', 'Unknown Sender')} | {hdrs.get('subject', 'No Subject')}]"

                saved_any = False
                for part in iter_parts(msg["payload"]):
                    fn = part.get("filename", "")
                    if not fn.lower().endswith(".pdf"):
                        continue
                    body = part.get("body", {})
                    raw = body.get("data") or svc.users().messages().attachments().get(
                        userId="me", messageId=stub["id"], id=body["attachmentId"]
                    ).execute()["data"]
                    pdf_bytes = base64.urlsafe_b64decode(raw)

                    bank_pws = []
                    for a in bank_accts:
                        for p in a.get("passwords", []):
                            if p and p not in bank_pws:
                                bank_pws.append(p)
                    try:
                        pdf_bytes = unlock_pdf(pdf_bytes, bank_pws)
                        acct_cfg, acct_clean, acct_disp, s_date, e_date, stmt_ym, period, period_human, curr, bal_fmt = parse_pdf(
                            pdf_bytes, scoped_bank, today_str
                        )
                    except Exception as e:
                        print(f"❌ Failed to unlock/parse '{fn}' in {meta}: {e}")
                        continue

                    rel_folder = acct_cfg.get("target_folder") if acct_cfg else scoped_bank["fallback_folder"]
                    tmpl = acct_cfg["filename_template"] if acct_cfg else scoped_bank["fallback_template"]
                    out_dir = Path(rel_folder) if Path(rel_folder).is_absolute() else base_dir / rel_folder
                    extras = extract_extras(safe_extract_text(pdf_bytes), acct_cfg.get("parser_rules", {}) if acct_cfg else {})

                    fname = tmpl.format(
                        prefix=scoped_bank["prefix"],
                        holder_initials=acct_cfg.get("holder_initials", "") if acct_cfg else "",
                        account_prefix=acct_cfg.get("account_prefix", "") if acct_cfg else "",
                        account=acct_clean,
                        account_display=acct_disp,
                        last4=acct_clean[-4:],
                        start_date=s_date,
                        end_date=e_date,
                        stmt_date=e_date,
                        stmt_ym=stmt_ym,
                        period=period,
                        period_human=period_human,
                        currency=(acct_cfg.get("currency") or curr) if acct_cfg else curr,
                        balance_fmt=bal_fmt,
                        date=today_str,
                        orig=Path(fn).stem,
                        **extras
                    )
                    if not fname.lower().endswith(".pdf"):
                        fname += ".pdf"
                    fname = re.sub(r'[\\/*?:"<>|]+', "_", fname)
                    dest = unique_path(out_dir, fname)
                    dest.write_bytes(pdf_bytes)
                    print(f"✅ Saved -> {dest}")
                    verify_saved_file(dest, scoped_bank, acct_cfg)
                    saved_any = True

                if saved_any:
                    svc.users().messages().modify(
                        userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
                    ).execute()

if __name__ == "__main__":
    main()
