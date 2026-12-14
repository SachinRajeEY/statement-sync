import warnings
warnings.filterwarnings("ignore")

import re, json, sys, time
from datetime import datetime
from pathlib import Path
from playwright.sync_api import sync_playwright
from portal_utils import (
    DIR, extract_email_link, fetch_recent_otp, get_gmail_svc,
    get_latest_saved_ym, save_downloaded_pdf, save_pdf_bytes
)

CONFIG_FILE = DIR / "bank_configs.json"
SECRETS_FILE = DIR / "secrets.json"

def run_etisalat(page, bank: dict, portal_sec: dict, gmail_svc, base_dir: Path, today_str: str, force: bool = False):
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
        save_downloaded_pdf(dl_info.value, bank, base_dir, today_str, "check")
        time.sleep(1)

    for stub in notif_msgs:
        gmail_svc.users().messages().modify(
            userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
        ).execute()

def run_dewa(page, bank: dict, portal_sec: dict, gmail_svc, base_dir: Path, today_str: str, force: bool = False):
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
    save_downloaded_pdf(dl_info.value, bank, base_dir, today_str, "check")

    for stub in notif_msgs:
        gmail_svc.users().messages().modify(
            userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
        ).execute()

def run_dib(page, bank: dict, gmail_svc, base_dir: Path, today_str: str):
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
                    save_pdf_bytes(routed_pdf["bytes"], scoped_bank, base_dir, today_str, "dib_af")
                elif in_iframe:
                    import base64
                    page.wait_for_url("**/L/doc*", timeout=15000)
                    page.wait_for_function("() => window.model && model.ACCOUNTS && model.ACCOUNTS[0] && model.ACCOUNTS[0].newPdfFilePath", timeout=15000)
                    data_uri = page.evaluate("() => model.ACCOUNTS[0].newPdfFilePath")
                    b64_pdf = data_uri.split(",", 1)[1] if "," in data_uri else data_uri
                    save_pdf_bytes(base64.b64decode(b64_pdf), scoped_bank, base_dir, today_str, "dib_hf")
                else:
                    dl_btn = page.locator(dl_sel).first
                    dl_btn.wait_for(state="visible", timeout=10000)
                    with page.expect_download(timeout=20000) as dl_info:
                        dl_btn.click()
                    save_downloaded_pdf(dl_info.value, scoped_bank, base_dir, today_str, "")
            except Exception as e:
                if capture_route:
                    page.unroute(capture_route)
                print(f"❌ Download failed after unlock for {acct.get('secret_key')} -> {meta}: {e}")
                continue

            gmail_svc.users().messages().modify(
                userId="me", id=stub["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}
            ).execute()

def run_salik(page, bank: dict, portal_sec: dict, base_dir: Path, today_str: str):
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
        save_pdf_bytes(pdf_bytes, target_bank, base_dir, today_str, tag, check_latest=False)
        time.sleep(1)

def run_portal(portal_prefix: str):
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
    portal_sec = dict(secrets.get("portals", {}).get(portal_prefix.upper(), {}))
    for acct in bank.get("accounts", []):
        if acct.get("disabled"):
            print(f"⏭️  Skipping account [{acct.get('secret_key')}] — disabled in bank_configs.json")
            continue
        sk = acct.get("secret_key", "")
        sec_data = acct_secrets.get(sk, {})
        merged = {**acct, **sec_data}
        merged_accts.append(merged)
        for k in ("login_url", "username", "portal_password", "gmail_id"):
            if sec_data.get(k) and not portal_sec.get(k):
                portal_sec[k] = sec_data[k]

    if not merged_accts:
        return
    bank = {**bank, "accounts": merged_accts}

    gmail_svc = get_gmail_svc(secrets, portal_sec.get("gmail_id", "sachinvraje")) if portal_prefix in ("ETISALAT", "DEWA", "DIB") else None
    today_str = datetime.now().strftime("%Y-%m-%d")

    with sync_playwright() as p:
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
                run_etisalat(page, bank, portal_sec, gmail_svc, base_dir, today_str, force=force)
            elif portal_prefix == "DEWA":
                run_dewa(page, bank, portal_sec, gmail_svc, base_dir, today_str, force=force)
            elif portal_prefix == "DIB":
                run_dib(page, bank, gmail_svc, base_dir, today_str)
            elif portal_prefix == "SALIK":
                run_salik(page, bank, portal_sec, base_dir, today_str)
            else:
                print(f"❌ No portal runner implemented for '{portal_prefix}'")
        finally:
            browser.close()

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    portals = [args[0]] if args else ["ETISALAT", "DEWA", "DIB", "SALIK"]
    for p_name in portals:
        print(f"\n=== Running Portal: {p_name} ===")
        try:
            run_portal(p_name)
        except Exception as e:
            print(f"❌ Portal {p_name} failed: {e}")
