import base64
import io
import json
import re, zipfile
from datetime import datetime
from pathlib import Path

import fitz
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from pypdf import PdfReader, PdfWriter

from pdf_parser import extract_extras, parse_pdf, safe_extract_text
from portal_utils import run_post_sync_audit, update_task_sheet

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


def unlock_pdf(pdf_bytes: bytes, passwords: list) -> tuple[bytes, str]:
    pdf_bytes = pdf_bytes.lstrip()
    reader = PdfReader(io.BytesIO(pdf_bytes))
    if not reader.is_encrypted:
        return pdf_bytes, ""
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
                return buf.getvalue(), pw
        except Exception:
            pass
        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            if doc.authenticate(pw):
                out = doc.tobytes()
                doc.close()
                return out, pw
            doc.close()
        except Exception:
            pass
    raise RuntimeError("File has not been decrypted")


def _page_hits_for_account(page_text: str, acct: dict) -> bool:
    norm = re.sub(r"[ \t]+", " ", page_text)
    compact = re.sub(r"[\s-]+", "", page_text)
    raw_unmasked = acct.get("account_numbers") or ([acct["account_number"]] if acct.get("account_number") else [])
    raw_masked = acct.get("masked_numbers") or ([acct["masked_number"]] if acct.get("masked_number") else [])
    return any(re.sub(r"[\s-]+", "", u) in compact for u in raw_unmasked if u) or any(
        re.sub(r"[ \t]+", " ", m).strip() in norm for m in raw_masked if m
    )


def split_pdf_by_account(pdf_bytes: bytes, candidate_accts: list) -> list[tuple[bytes, list]]:
    """Splits a combined multi-account PDF into per-account PDFs while preserving all common pages."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    num_pages = len(doc)
    page_owners: list[list[int]] = []
    in_common_form = False
    active_owner: list[int] | None = None

    for idx in range(num_pages):
        txt = doc[idx].get_text("text") or ""
        if re.search(r"FORM\s+NO\.?\s*(?:16A|131)|\[See\s+rule\s+(?:31|215)", txt, re.I):
            in_common_form = True
            active_owner = None

        if in_common_form:
            page_owners.append([])
            continue

        hits = [a_idx for a_idx, a in enumerate(candidate_accts) if _page_hits_for_account(txt, a)]
        if len(hits) == 1:
            active_owner = hits
            page_owners.append(hits)
        elif len(hits) > 1:
            active_owner = None
            page_owners.append([])
        else:
            page_owners.append(active_owner if active_owner else [])

    distinct_owners = sorted({owners[0] for owners in page_owners if len(owners) == 1})
    if len(distinct_owners) <= 1:
        doc.close()
        return [(pdf_bytes, candidate_accts)]

    outputs = []
    for a_idx in distinct_owners:
        keep_pages = [p_idx for p_idx, owners in enumerate(page_owners) if not owners or a_idx in owners]
        sub_doc = fitz.open()
        for p_idx in keep_pages:
            sub_doc.insert_pdf(doc, from_page=p_idx, to_page=p_idx)
        sub_bytes = sub_doc.tobytes()
        sub_doc.close()
        outputs.append((sub_bytes, [candidate_accts[a_idx]]))

    doc.close()
    return outputs

def extract_subject_dates(subject: str) -> tuple[str, str]:
    # 1. Axis style: "Q2 OF F.Y. 2026-27" or "Q4 OF F.Y. 2025-26"
    m_q = re.search(r"\bQ([1-4])\s+OF\s+F\.?Y\.?\s*(20\d{2})-(\d{2,4})\b", subject, re.I)
    if m_q:
        q = int(m_q.group(1))
        fy_start = int(m_q.group(2))
        fy_end = fy_start + 1
        q_map = {
            1: (f"{fy_start}-04-01", f"{fy_start}-06-30"),
            2: (f"{fy_start}-07-01", f"{fy_start}-09-30"),
            3: (f"{fy_start}-10-01", f"{fy_start}-12-31"),
            4: (f"{fy_end}-01-01", f"{fy_end}-03-31"),
        }
        return q_map[q]

    # 2. IDFC style: "July - September 2026"
    m_idfc = re.search(r"\b([A-Za-z]+)\s*-\s*([A-Za-z]+)\s+(20\d{2})\b", subject)
    if m_idfc:
        from pdf_parser import normalize_date
        s = normalize_date(f"01 {m_idfc.group(1)} {m_idfc.group(3)}", "")
        e = normalize_date(f"{m_idfc.group(2)} {m_idfc.group(3)}", "")
        if s and e:
            return s, e

    # 3. ICICI style: "July 1 to September 30, 2026"
    m_icici = re.search(r"\b([A-Za-z]+\s+\d{1,2})\s+to\s+([A-Za-z]+\s+\d{1,2}),?\s*(20\d{2})\b", subject, re.I)
    if m_icici:
        from pdf_parser import normalize_date
        s = normalize_date(f"{m_icici.group(1)} {m_icici.group(3)}", "")
        e = normalize_date(f"{m_icici.group(2)} {m_icici.group(3)}", "")
        if s and e:
            return s, e

    return "", ""

def main():
    cfg = json.loads(CONFIG_FILE.read_text())
    secrets = json.loads(SECRETS_FILE.read_text()) if SECRETS_FILE.exists() else {}
    base_dir = Path(secrets.get("base_finance_dir", cfg.get("base_finance_dir", "")))
    gmail_accounts = secrets.get("gmail_accounts", cfg.get("gmail_accounts", []))
    acct_secrets = secrets.get("accounts", secrets)
    today_str = datetime.now().strftime("%Y-%m-%d")
    downloaded_records = []
    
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

        bank_sec = secrets.get("banks", {}).get(bank["prefix"], {})
        gmail_label = bank.get("gmail_label") or bank_sec.get("gmail_label") or next(
            (a.get("gmail_label") for a in merged_accts if a.get("gmail_label")), ""
        )
        bank = {**bank, "gmail_label": gmail_label, "accounts": merged_accts}

        target_gmail_ids = list({a.get("gmail_id") for a in merged_accts if a.get("gmail_id")}) or list(services.keys())

        for gid in target_gmail_ids:
            svc = services.get(gid)
            if not svc:
                continue

            bank_accts = [a for a in merged_accts if a.get("gmail_id", gid) == gid]
            if not bank_accts:
                continue
            scoped_bank = {**bank, "accounts": bank_accts}

            gid_label = next((a.get("gmail_label") for a in bank_accts if a.get("gmail_label")), bank["gmail_label"])
            q = f'in:inbox label:"{gid_label}" has:attachment {bank.get("keywords", "")}'.strip()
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
                    if not fn.lower().endswith((".pdf", ".zip")):
                        continue
                    body = part.get("body", {})
                    raw = body.get("data") or svc.users().messages().attachments().get(
                        userId="me", messageId=stub["id"], id=body["attachmentId"]
                    ).execute()["data"]
                    att_bytes = base64.urlsafe_b64decode(raw)

                    bank_pws = []
                    for a in bank_accts:
                        for p in a.get("passwords", []):
                            if p and p not in bank_pws:
                                bank_pws.append(p)

                    pdf_items = []
                    if fn.lower().endswith(".zip"):
                        try:
                            with zipfile.ZipFile(io.BytesIO(att_bytes)) as zf:
                                for zinfo in zf.infolist():
                                    if zinfo.is_dir() or not zinfo.filename.lower().endswith(".pdf"):
                                        continue
                                    z_bytes = None
                                    for pw in [None] + bank_pws:
                                        try:
                                            z_bytes = zf.read(zinfo.filename, pwd=pw.encode("utf-8") if pw else None)
                                            break
                                        except Exception:
                                            continue
                                    if z_bytes:
                                        pdf_items.append((Path(zinfo.filename).name, z_bytes))
                                    else:
                                        print(f"❌ Failed to extract '{zinfo.filename}' from '{fn}' in {meta}")
                        except Exception as e:
                            print(f"❌ Failed to open zip '{fn}' in {meta}: {e}")
                            continue
                    else:
                        pdf_items.append((fn, att_bytes))

                    for pdf_fn, pdf_bytes in pdf_items:
                        try:
                            pdf_bytes, used_pw = unlock_pdf(pdf_bytes, bank_pws)
                            full_check_txt = safe_extract_text(pdf_bytes)
                            ignore_rx = scoped_bank.get("ignore_text_regex", "")
                            if ignore_rx and re.search(ignore_rx, full_check_txt, re.I):
                                print(f"⏭️  Skipping non-certificate attachment '{pdf_fn}'")
                                continue

                            pw_accts = [a for a in bank_accts if used_pw and used_pw in a.get("passwords", [])]
                            candidate_accts = pw_accts if pw_accts else bank_accts

                            if scoped_bank.get("split_by_account"):
                                chunks = split_pdf_by_account(pdf_bytes, candidate_accts)
                            else:
                                chunks = [(pdf_bytes, candidate_accts)]
                        except Exception as e:
                            print(f"❌ Failed to unlock/parse '{pdf_fn}' in {meta}: {e}")
                            continue

                        for chunk_bytes, scope_accts in chunks:
                            parse_bank = {**scoped_bank, "accounts": scope_accts}
                            acct_cfg, acct_clean, acct_disp, s_date, e_date, stmt_ym, period, period_human, curr, bal_fmt = parse_pdf(
                                chunk_bytes, parse_bank, today_str
                            )
                            if not acct_cfg and len(scope_accts) == 1:
                                acct_cfg = scope_accts[0]
                                acct_disp = acct_cfg.get("account_display") or acct_disp

                            if s_date == today_str or e_date == today_str:
                                sub_s, sub_e = extract_subject_dates(hdrs.get("subject", ""))
                                if sub_s and sub_e:
                                    s_date, e_date, stmt_ym = sub_s, sub_e, sub_e[:7]

                            rel_folder = acct_cfg.get("target_folder") if acct_cfg else scoped_bank["fallback_folder"]
                            tmpl = acct_cfg["filename_template"] if acct_cfg else scoped_bank["fallback_template"]
                            out_dir = Path(rel_folder) if Path(rel_folder).is_absolute() else base_dir / rel_folder
                            extras = extract_extras(safe_extract_text(chunk_bytes), acct_cfg.get("parser_rules", {}) if acct_cfg else {})

                            fname = tmpl.format(
                                prefix=scoped_bank["prefix"],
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
                                orig=Path(pdf_fn).stem,
                                **extras
                            )
                            if not fname.lower().endswith(".pdf"):
                                fname += ".pdf"
                            fname = re.sub(r'[\\/*?:"<>|]+', "_", fname)
                            out_dir.mkdir(parents=True, exist_ok=True)
                            dest = out_dir / fname
                            if dest.exists():
                                print(f"⏭️  Skipping duplicate -> {dest}")
                                saved_any = True
                                continue
                            dest.write_bytes(chunk_bytes)
                            print(f"✅ Saved -> {dest}")
                            verify_saved_file(dest, scoped_bank, acct_cfg)
                            update_task_sheet(secrets, acct_cfg, e_date, s_date)
                            downloaded_records.append({"dest": dest, "acct_cfg": acct_cfg, "s_date": s_date, "e_date": e_date})
                            
                            saved_any = True

                if saved_any:
                    svc.users().messages().modify(
                        userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
                    ).execute()
    run_post_sync_audit(cfg, secrets, base_dir, today_str, downloaded_records, mode="email")

if __name__ == "__main__":
    main()
