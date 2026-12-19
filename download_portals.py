import warnings
warnings.filterwarnings("ignore")

import base64
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from playwright.sync_api import sync_playwright

from portal_utils import (
    CONFIG_FILE,
    DIR,
    SECRETS_FILE,
    extract_email_link,
    fetch_recent_otp,
    get_gmail_svc,
    get_latest_saved_ym,
    run_post_sync_audit,
    save_downloaded_pdf,
    save_pdf_bytes,
)


def run_etisalat(page, bank: dict, portal_sec: dict, gmail_svc, base_dir: Path, today_str: str, force: bool = False, downloaded_records: list = None):
    for a in bank.get("accounts", []):
        a_latest = get_latest_saved_ym({**bank, "accounts": [a]}, base_dir) or "None"
        print(f"📂 Latest saved [{a.get('account_display', a.get('secret_key'))}]: {a_latest}")

    notif_msgs = []
    if gmail_svc and not force and bank.get("gmail_label"):
        q = f'in:inbox label:"{bank["gmail_label"]}" {bank.get("keywords", "")}'.strip()
        notif_msgs = gmail_svc.users().messages().list(userId="me", q=q, maxResults=10).execute().get("messages", [])
        if not notif_msgs:
            print("⏭️  No new e&/Etisalat bill notification email in Gmail — skipping portal login & OTP.")
            return
        print(f"📧 Found {len(notif_msgs)} e&/Etisalat bill notification email(s) — logging in...")

    page.goto(portal_sec.get("login_url", "https://eand.ae"), wait_until="domcontentloaded")
    phone_box = page.get_by_role("textbox", name="02 xxx xxxx/04 xxx xxxx/05x")
    phone_box.wait_for(state="visible", timeout=30000)
    phone_box.click()
    phone_box.press_sequentially(portal_sec.get("username", ""), delay=50)

    otp_ts = int(time.time())
    cont_btn = page.get_by_role("button", name="Continue")
    cont_btn.wait_for(state="visible", timeout=10000)
    cont_btn.click()

    otp = fetch_recent_otp(gmail_svc, otp_ts, timeout_sec=60, sender_query="etisalat OR eand")
    if otp:
        verify_btn = page.get_by_role("button", name="Verify OTP")
        verify_btn.wait_for(state="visible", timeout=15000)
        otp_boxes = page.locator('input[type="tel"]:visible, input[inputmode="numeric"]:visible')
        count = otp_boxes.count()
        if count >= len(otp):
            offset = count - len(otp)
            for i, digit in enumerate(otp):
                otp_boxes.nth(offset + i).click()
                otp_boxes.nth(offset + i).press_sequentially(digit, delay=40)
        else:
            otp_boxes.first.click()
            otp_boxes.first.press_sequentially(otp, delay=60)
        verify_btn.click()
        page.wait_for_timeout(3000)
    else:
        print("⚠️ Could not auto-fetch OTP from Gmail — please enter it in the browser.")

    bills_nav = page.get_by_test_id("nav-link-bills")
    bills_nav.wait_for(state="visible", timeout=45000)
    bills_nav.click()

    dl_buttons = page.locator("td.cdk-column-downloadBill .ripple-effect")
    dl_buttons.first.wait_for(state="visible", timeout=45000)
    count = dl_buttons.count()
    print(f"📄 Found {count} bill(s) in e& Bills table.")

    for idx in range(count):
        with page.expect_download(timeout=20000) as dl_info:
            dl_buttons.nth(idx).click()
        save_downloaded_pdf(dl_info.value, bank, base_dir, today_str, "etisalat_bill", downloaded_records=downloaded_records)
        time.sleep(1)

    for stub in notif_msgs:
        gmail_svc.users().messages().modify(
            userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
        ).execute()


def run_dewa(page, bank: dict, portal_sec: dict, gmail_svc, base_dir: Path, today_str: str, force: bool = False, downloaded_records: list = None):
    latest_ym = get_latest_saved_ym(bank, base_dir)
    if latest_ym:
        print(f"📂 Latest saved DEWA bill on disk: {latest_ym}")

    notif_msgs = []
    if gmail_svc and not force and bank.get("gmail_label"):
        q = f'in:inbox label:"{bank["gmail_label"]}" {bank.get("keywords", "")}'.strip()
        notif_msgs = gmail_svc.users().messages().list(userId="me", q=q, maxResults=10).execute().get("messages", [])
        if not notif_msgs:
            print("⏭️  No new DEWA bill notification email in Gmail — skipping portal login & OTP.")
            return
        print(f"📧 Found {len(notif_msgs)} DEWA bill notification email(s) — logging in...")

    page.goto(portal_sec.get("login_url", "https://dewa.gov.ae"), wait_until="domcontentloaded")
    user_box = page.get_by_role("textbox", name="Username (required)")
    user_box.wait_for(state="visible", timeout=20000)
    user_box.fill(portal_sec.get("username", ""))
    page.get_by_role("textbox", name="Password (required)").fill(portal_sec.get("portal_password", ""))

    otp_ts = int(time.time())
    page.get_by_role("button", name="Log in").click()

    otp = fetch_recent_otp(gmail_svc, otp_ts, timeout_sec=60, sender_query="dewa")
    if otp:
        otp_box = page.get_by_role("textbox", name="Enter 6-digit verification code")
        otp_box.wait_for(state="visible", timeout=20000)
        otp_box.fill(otp)
        page.get_by_role("button", name="Verify").click()
    else:
        print("⚠️ Could not auto-fetch DEWA OTP from Gmail — please enter it in the browser.")

    view_bill = page.get_by_role("link", name="View Bill").first
    view_bill.wait_for(state="visible", timeout=45000)
    view_bill.click()

    dl_link = page.locator('a[href*=".pdf"], button:has-text("Download")').first
    dl_link.wait_for(state="visible", timeout=25000)
    with page.expect_download(timeout=25000) as dl_info:
        dl_link.click()
    save_downloaded_pdf(dl_info.value, bank, base_dir, today_str, "dewa_bill", downloaded_records=downloaded_records)

    for stub in notif_msgs:
        gmail_svc.users().messages().modify(
            userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
        ).execute()

def run_dib(page, bank: dict, gmail_svc, base_dir: Path, today_str: str, downloaded_records: list = None):
    if not gmail_svc:
        print("❌ Gmail service not initialized for DIB.")
        return

    seen_ids = set()
    for acct in bank.get("accounts", []):
        acct_kw = acct.get("keywords") or bank.get("keywords", "")
        pws = acct.get("passwords", [])
        if not acct_kw or not pws:
            continue

        q = f'in:inbox label:"{bank["gmail_label"]}" {acct_kw}'
        msgs = gmail_svc.users().messages().list(userId="me", q=q, maxResults=20).execute().get("messages", [])
        msgs = [m for m in msgs if m["id"] not in seen_ids]
        if not msgs:
            continue

        print(f"📧 Found {len(msgs)} DIB email(s) for {acct.get('secret_key')}.")
        in_iframe = acct.get("download_in_iframe", False)
        dl_sel = acct.get("download_selector", "a >> nth=1")
        capture_route = acct.get("capture_route", "")
        scoped_bank = {**bank, "accounts": [a for a in bank["accounts"] if a.get("split_pages")] if acct.get("split_pages") else [acct]}

        for stub in reversed(msgs):
            seen_ids.add(stub["id"])
            msg = gmail_svc.users().messages().get(userId="me", id=stub["id"], format="full").execute()
            hdrs = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
            meta = f"[{hdrs.get('date', 'Unknown Date')} | {hdrs.get('from', 'Unknown Sender')} | {hdrs.get('subject', 'No Subject')}]"

            stmt_url = extract_email_link(msg["payload"], r"Click\s+here\s+to\s+view\s+your\s+statement", "istatement.dib.ae")
            if not stmt_url:
                print(f"⚠️ Could not find statement link in email {meta}")
                continue

            routed_pdf = {"bytes": None}
            if capture_route:
                def handle_route(route):
                    resp = route.fetch()
                    body = resp.body()
                    if body and body.startswith(b"%PDF"):
                        routed_pdf["bytes"] = body
                    route.fulfill(response=resp)
                page.route(capture_route, handle_route)

            page.goto(stmt_url, wait_until="domcontentloaded")
            pw_box = page.get_by_role("textbox").first
            pw_box.wait_for(state="visible", timeout=15000)

            unlocked = False
            for pw in pws:
                pw_box.fill(pw)
                page.get_by_role("button", name="Continue").click()
                try:
                    pw_box.wait_for(state="hidden", timeout=5000)
                    unlocked = True
                    break
                except Exception:
                    continue

            if not unlocked:
                if capture_route:
                    page.unroute(capture_route)
                print(f"❌ Wrong DIB password for {acct.get('secret_key')} -> {meta}")
                continue

            try:
                if capture_route:
                    deadline = time.time() + 15
                    while time.time() < deadline and not routed_pdf["bytes"]:
                        time.sleep(0.3)
                    page.unroute(capture_route)
                    if not routed_pdf["bytes"]:
                        raise RuntimeError(f"Route {capture_route} did not return %PDF bytes")
                    save_pdf_bytes(routed_pdf["bytes"], scoped_bank, base_dir, today_str, "dib_af", downloaded_records=downloaded_records)
                elif in_iframe:
                    import base64
                    page.wait_for_url("**/L/doc*", timeout=15000)
                    page.wait_for_function("() => window.model && model.ACCOUNTS && model.ACCOUNTS[0] && model.ACCOUNTS[0].newPdfFilePath", timeout=15000)
                    data_uri = page.evaluate("() => model.ACCOUNTS[0].newPdfFilePath")
                    b64_pdf = data_uri.split(",", 1)[1] if "," in data_uri else data_uri
                    save_pdf_bytes(base64.b64decode(b64_pdf), scoped_bank, base_dir, today_str, "dib_stmt", downloaded_records=downloaded_records)
                else:
                    dl_btn = page.locator(dl_sel).first
                    dl_btn.wait_for(state="visible", timeout=10000)
                    with page.expect_download(timeout=20000) as dl_info:
                        dl_btn.click()
                    save_downloaded_pdf(dl_info.value, scoped_bank, base_dir, today_str, "", downloaded_records=downloaded_records)
            except Exception as e:
                if capture_route:
                    page.unroute(capture_route)
                print(f"❌ Download failed after unlock for {acct.get('secret_key')} -> {meta}: {e}")
                continue

            gmail_svc.users().messages().modify(
                userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
            ).execute()


def run_salik(page, bank: dict, portal_sec: dict, base_dir: Path, today_str: str, downloaded_records: list = None):
    stmt_acct = next((a for a in bank["accounts"] if "TAX" not in a.get("secret_key", "").upper()), bank["accounts"][0])
    tax_acct = next((a for a in bank["accounts"] if "TAX" in a.get("secret_key", "").upper()), None)

    rel_folder = stmt_acct.get("target_folder") or bank["fallback_folder"]
    out_dir = Path(rel_folder) if Path(rel_folder).is_absolute() else base_dir / rel_folder
    existing_stmt_yms = {
        m.group(1)
        for p in (out_dir.glob("Statement*.pdf") if out_dir.exists() else [])
        if (m := re.search(r"\b(20\d{2}-\d{2})\b", p.name))
    }
    existing_tax_yms = {
        m.group(1)
        for p in (out_dir.glob("Tax Invoice*.pdf") if out_dir.exists() else [])
        if (m := re.search(r"\b(20\d{2}-\d{2})\b", p.name))
    }
    if existing_stmt_yms:
        print(f"📂 Latest saved Salik statement on disk: {max(existing_stmt_yms)}")
    if existing_tax_yms:
        print(f"📂 Latest saved Salik tax invoice on disk: {max(existing_tax_yms)}")

    login_url = portal_sec.get("login_url") or ("https://" + "www.salik.ae/en")
    trips_url = "https://" + "customers.salik.ae/en/account/trips"

    page.goto(login_url, wait_until="domcontentloaded")
    sign_in_btn = page.locator("#login-sidebar > div > a:nth-of-type(1)").first
    sign_in_btn.wait_for(state="visible", timeout=20000)
    sign_in_btn.click()

    user_box = page.locator("#username")
    user_box.wait_for(state="visible", timeout=20000)
    user_box.fill(portal_sec.get("username", ""))
    page.locator("#password").fill(portal_sec.get("portal_password", ""))
    page.locator('form input[type="submit"], div:nth-of-type(4) > input').first.click()

    page.wait_for_url("**/customers.salik.ae/**", wait_until="commit", timeout=30000)
    page.wait_for_timeout(2000)

    page.goto(trips_url, wait_until="domcontentloaded")
    stmt_tab = page.locator("#statement")
    stmt_tab.wait_for(state="visible", timeout=20000)
    stmt_tab.click()

    stmt_links = page.locator("#Statement-View-Statement a")
    stmt_links.first.wait_for(state="visible", timeout=20000)
    items = page.locator("table a").evaluate_all(
        """els => els.map(a => ({txt: (a.innerText || "").trim(), href: a.href}))"""
    )

    for item in items:
        txt, href = item["txt"], item["href"]
        m = re.search(r"date=(20\d{2})(\d{2})", href)
        if not m:
            continue
        link_ym = f"{m.group(1)}-{m.group(2)}"
        is_tax = "downloadtaxinvoice" in href.lower()

        if is_tax and (not tax_acct or link_ym in existing_tax_yms):
            continue
        if not is_tax and link_ym in existing_stmt_yms:
            continue

        resp = page.context.request.get(href)
        pdf_bytes = resp.body()
        if not pdf_bytes.startswith(b"%PDF"):
            print(f"❌ Failed to download valid PDF for '{txt}' (status {resp.status})")
            continue

        target_bank = {**bank, "accounts": [tax_acct if is_tax else stmt_acct]}
        tag = f"salik_tax_{link_ym}" if is_tax else f"salik_{link_ym}"
        save_pdf_bytes(pdf_bytes, target_bank, base_dir, today_str, tag, downloaded_records=downloaded_records)
        time.sleep(1)


def ensure_chrome_cdp(cdp_url: str, user_data_dir: str, start_url: str):
    import urllib.request
    try:
        urllib.request.urlopen(f"{cdp_url}/json/version", timeout=1)
        return
    except Exception:
        pass

    chrome_bin = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    profile_path = os.path.expanduser(user_data_dir)
    subprocess.Popen(
        [
            chrome_bin,
            "--remote-debugging-port=9222",
            f"--user-data-dir={profile_path}",
            start_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(20):
        try:
            urllib.request.urlopen(f"{cdp_url}/json/version", timeout=1)
            return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("Timed out waiting for Google Chrome CDP on port 9222.")

def run_hsbc(page, bank: dict, portal_sec: dict, gmail_svc, base_dir: Path, today_str: str, force: bool = False, downloaded_records: list = None):
    latest_ym = get_latest_saved_ym(bank, base_dir)
    if latest_ym:
        print(f"📂 Latest saved HSBC statement on disk: {latest_ym}")

    notif_msgs = []
    if gmail_svc and not force and bank.get("gmail_label"):
        q = f'in:inbox label:"{bank["gmail_label"]}" {bank.get("keywords", "")}'.strip()
        notif_msgs = gmail_svc.users().messages().list(userId="me", q=q, maxResults=10).execute().get("messages", [])
        if not notif_msgs:
            print("⏭️  No new HSBC e-statement notification email in Gmail — skipping portal login.")
            return
        print(f"📧 Found {len(notif_msgs)} HSBC e-statement notification email(s) — proceeding...")

    login_url = portal_sec.get("login_url", "https://hsbc.ae")
    print(f"🌐 Active HSBC tab URL: {page.url}")
    if "hsbc.ae" not in page.url:
        page.goto(login_url, wait_until="domcontentloaded")

    # Step 1: Log in if not already on dashboard or /online/customerstatements/
    if "customerstatements" not in page.url:
        estatements_link = page.locator("#ql-2, a[href*='customerstatements']:visible").first
        if not estatements_link.is_visible():
            cc_method = page.locator("label:visible").filter(
                has_text=re.compile(r"Enter your credit card number and date of birth", re.I)
            ).first
            try:
                cc_method.wait_for(state="visible", timeout=15000)
                print("🔘 Selecting 'Credit card number' login method...")
                cc_method.click()
                page.wait_for_timeout(500)
                method_continue = page.get_by_role("button", name=re.compile(r"^\s*Continue\s*$", re.I)).first
                method_continue.wait_for(state="visible", timeout=10000)
                print("➡️  Clicking Continue on log on method screen...")
                method_continue.click()
            except Exception as e:
                print(f"⚠️  Log on method step note: {e}")

            card_num = re.sub(r"\D", "", portal_sec.get("card_number", ""))
            dob_parts = re.findall(r"\d+", portal_sec.get("dob", ""))  # expects DD/MM/YYYY
            print(f"🔎 HSBC credentials loaded -> card digits: {len(card_num)}, dob parts: {len(dob_parts)}")
            if len(card_num) >= 15 and len(dob_parts) == 3:
                card_box = page.locator("#maskedCardNo")
                card_box.wait_for(state="visible", timeout=20000)
                print("⌨️  Entering credit card number and date of birth...")
                card_box.click()
                card_box.press_sequentially(card_num, delay=30)

                dd_box = page.locator("#dob_dd")
                dd_box.click()
                dd_box.press_sequentially(dob_parts[0].zfill(2), delay=30)

                mm_box = page.locator("#dob_mm")
                mm_box.click()
                mm_box.press_sequentially(dob_parts[1].zfill(2), delay=30)

                yyyy_box = page.locator("#dob_yyyy")
                yyyy_box.click()
                yyyy_box.press_sequentially(dob_parts[2], delay=30)

                reg_btn = page.locator("#registerBtn")
                reg_btn.wait_for(state="visible", timeout=10000)
                page.wait_for_timeout(500)
                print("➡️  Clicking Continue (#registerBtn)...")
                reg_btn.click()
            else:
                print("⚠️  Check card_number (16 digits) and dob (DD/MM/YYYY) under HSBC in secrets.json")

            print("🔐 Complete mobile app approval & QR scan in Chrome...")
            estatements_link.wait_for(state="visible", timeout=180000)

        print("➡️  Clicking eStatements (#ql-2)...")
        pages_before = len(page.context.pages)
        estatements_link.click()
        page.wait_for_timeout(2000)

        if len(page.context.pages) > pages_before:
            page = page.context.pages[-1]
            page.wait_for_load_state("domcontentloaded")
        elif page.is_closed() and page.context.pages:
            page = page.context.pages[-1]

    # Step 2: Select "Credit card statement" in #statementType (enables #accountType)
    stmt_type_div = page.locator("#statementType")
    stmt_type_div.wait_for(state="visible", timeout=25000)
    stmt_type_txt = (stmt_type_div.inner_text() or "").strip()
    print(f"🔽 Statement type (#statementType) text: {stmt_type_txt!r}")

    if "credit card" not in stmt_type_txt.lower():
        stmt_type_div.click()
        cc_stmt_opt = page.locator('[role="option"]:visible, li:visible').filter(
            has_text=re.compile(r"Credit card statement", re.I)
        ).first
        cc_stmt_opt.wait_for(state="visible", timeout=15000)
        print(f"✅ Selecting statement type: {(cc_stmt_opt.inner_text() or '').strip()!r}")
        cc_stmt_opt.click()
        page.wait_for_timeout(1000)

    # Step 3: Wait for #accountType to become enabled and select card ending in 0757
    card_last4 = portal_sec.get("card_number", "0757")[-4:]
    acct_btn = page.locator("#accountType:not([aria-disabled='true'])")
    acct_btn.wait_for(state="visible", timeout=25000)
    btn_txt = (acct_btn.inner_text() or "").strip()
    print(f"🔽 Account selector (#accountType) text: {btn_txt!r}")

    if card_last4 not in btn_txt:
        acct_btn.click()
        card_opt = page.locator('[role="option"]:visible, li:visible').filter(
            has_text=re.compile(rf"{re.escape(card_last4)}")
        ).first
        card_opt.wait_for(state="visible", timeout=15000)
        print(f"✅ Selecting account option: {(card_opt.inner_text() or '').strip()!r}")
        card_opt.click()
        page.wait_for_timeout(1500)

    # Step 4: Expand the year section (e.g. "2026") so #downloadOption_0 becomes visible
    target_year = datetime.now().strftime("%Y")
    if notif_msgs:
        msg = gmail_svc.users().messages().get(
            userId="me", id=notif_msgs[0]["id"], format="metadata", metadataHeaders=["Date"]
        ).execute()
        date_hdr = next((h["value"] for h in msg["payload"].get("headers", []) if h["name"].lower() == "date"), "")
        m_yr = re.search(r"\b(20\d{2})\b", date_hdr)
        if m_yr:
            target_year = m_yr.group(1)

    year_btn = page.locator("button:visible, a:visible, [role='button']:visible, h2:visible, h3:visible, span:visible").filter(
        has_text=re.compile(rf"^\s*{re.escape(target_year)}\s*$")
    ).first
    year_btn.wait_for(state="visible", timeout=15000)
    print(f"📅 Expanding year: {target_year}")
    year_btn.click()
    page.wait_for_timeout(1000)

    # Step 5: Download statements (#downloadOption_0, #downloadOption_1, ...)
    dl_buttons = page.locator('button[id^="downloadOption_"]')
    dl_buttons.first.wait_for(state="visible", timeout=25000)
    total_btns = dl_buttons.count()
    print(f"📄 Found {total_btns} statement button(s) on HSBC Customer Statements page.")

    to_download = min(total_btns, len(notif_msgs) if notif_msgs else 1)
    for idx in range(to_download):
        btn = dl_buttons.nth(idx)
        label = (btn.inner_text() or "").strip()
        print(f"⬇️  Downloading HSBC statement [{idx}]: {label}")
        with page.expect_download(timeout=25000) as dl_info:
            btn.click()
        save_downloaded_pdf(dl_info.value, bank, base_dir, today_str, "check", downloaded_records=downloaded_records)
        time.sleep(1)

    for stub in notif_msgs:
        gmail_svc.users().messages().modify(
            userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
        ).execute()

def run_portal(portal_prefix: str, downloaded_records: list = None):
    cfg = json.loads(CONFIG_FILE.read_text())
    secrets = json.loads(SECRETS_FILE.read_text()) if SECRETS_FILE.exists() else {}
    base_dir = Path(secrets.get("base_finance_dir", cfg.get("base_finance_dir", "")))
    acct_secrets = secrets.get("accounts", secrets)

    bank = next((b for b in cfg["banks"] if b["prefix"].upper() == portal_prefix.upper()), None)
    if not bank:
        print(f"❌ Portal '{portal_prefix}' not found in bank_configs.json")
        return

    if bank.get("disabled"):
        print(f"⏭️  Skipping portal [{portal_prefix}] — disabled in bank_configs.json")
        return

    merged_accts = []
    p_upper = portal_prefix.upper()
    portal_sec = dict(
        secrets.get(f"{p_upper}_PORTAL")
        or secrets.get("portals", {}).get(f"{p_upper}_PORTAL")
        or secrets.get("portals", {}).get(p_upper)
        or {}
    )
    for acct in bank.get("accounts", []):
        if acct.get("disabled"):
            print(f"⏭️  Skipping account [{acct.get('secret_key')}] — disabled in bank_configs.json")
            continue
        sk = acct.get("secret_key", "")
        sec_data = acct_secrets.get(sk, {})
        merged = {**acct, **sec_data}
        merged_accts.append(merged)
        for k in ("login_url", "username", "portal_password", "gmail_id", "card_number", "dob"):
            if sec_data.get(k) and not portal_sec.get(k):
                portal_sec[k] = sec_data[k]

    if not merged_accts:
        return
    bank = {**bank, "accounts": merged_accts}

    gmail_svc = get_gmail_svc(secrets, portal_sec.get("gmail_id", "sachinvraje")) if portal_prefix in ("ETISALAT", "DEWA", "DIB", "HSBC") else None
    today_str = datetime.now().strftime("%Y-%m-%d")

    with sync_playwright() as p:
        is_cdp = portal_prefix == "HSBC"
        if is_cdp:
            cdp_url = portal_sec.get("cdp_url", "http://127.0.0.1:9222")
            user_data_dir = portal_sec.get("chrome_user_data_dir", "~/.chrome-hsbc-profile")
            ensure_chrome_cdp(cdp_url, user_data_dir, portal_sec.get("login_url", "https://hsbc.ae"))
            browser = p.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0]
            page = next((pg for pg in reversed(context.pages) if "hsbc.ae" in pg.url), context.pages[-1] if context.pages else context.new_page())
        else:
            launch_kwargs = {
                "headless": False,
                "args": ["--disable-blink-features=AutomationControlled"]
            }
            if portal_prefix != "DIB":
                launch_kwargs["channel"] = "chrome"
            browser = p.chromium.launch(**launch_kwargs)
            page = browser.new_page()

        try:
            force = "--force" in sys.argv
            if portal_prefix == "ETISALAT":
                run_etisalat(page, bank, portal_sec, gmail_svc, base_dir, today_str, force=force, downloaded_records=downloaded_records)
            elif portal_prefix == "DEWA":
                run_dewa(page, bank, portal_sec, gmail_svc, base_dir, today_str, force=force, downloaded_records=downloaded_records)
            elif portal_prefix == "DIB":
                run_dib(page, bank, gmail_svc, base_dir, today_str, downloaded_records=downloaded_records)
            elif portal_prefix == "SALIK":
                run_salik(page, bank, portal_sec, base_dir, today_str, downloaded_records=downloaded_records)
            elif portal_prefix == "HSBC":
                run_hsbc(page, bank, portal_sec, gmail_svc, base_dir, today_str, force=force, downloaded_records=downloaded_records)
            else:
                print(f"❌ No portal runner implemented for '{portal_prefix}'")
        finally:
            if not is_cdp:
                browser.close()

AUTO_PORTALS = ["ETISALAT", "DEWA", "DIB", "SALIK"]
MANUAL_PORTALS = ["HSBC"]

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args:
        portals = [a.upper() for a in args]
    elif "--manual" in sys.argv:
        portals = MANUAL_PORTALS
    elif "--all" in sys.argv:
        portals = AUTO_PORTALS + MANUAL_PORTALS
    else:
        portals = AUTO_PORTALS
        if "--auto" not in sys.argv:
            print(f"ℹ️  Running unattended portals only: {', '.join(portals)} (use --manual for {', '.join(MANUAL_PORTALS)} or --all for both)")

    portal_downloads = []
    for p_name in portals:
        print(f"\n=== Running Portal: {p_name} ===")
        try:
            run_portal(p_name, portal_downloads)
        except Exception as e:
            print(f"❌ Portal {p_name} failed: {e}")

    cfg = json.loads(CONFIG_FILE.read_text())
    secrets = json.loads(SECRETS_FILE.read_text()) if SECRETS_FILE.exists() else {}
    base_dir = Path(secrets.get("base_finance_dir", cfg.get("base_finance_dir", "")))
    run_post_sync_audit(cfg, secrets, base_dir, datetime.now().strftime("%Y-%m-%d"), portal_downloads, mode="portal")
