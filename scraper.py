import csv
import os
import re
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Dict, List
from urllib.parse import urljoin

import pandas as pd
import requests
import urllib3
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
load_dotenv()

OUTPUT_COLUMNS = [
    "Property Address",
    "Parcel/Case ID",
    "County/State",
    "Filing/Auction Type",
    "Sale/Filing Date",
    "Status",
    "Amount/Owed",
    "Buyer/Plaintiff",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


def normalize_row(
    address: str = "",
    parcel_or_case: str = "",
    county_state: str = "",
    filing_type: str = "",
    sale_date: str = "",
    status: str = "",
    amount_owed: str = "",
    buyer_plaintiff: str = "",
) -> Dict[str, str]:
    return {
        "Property Address": str(address or "").strip().strip('"'),
        "Parcel/Case ID": str(parcel_or_case or "").strip().strip('"'),
        "County/State": str(county_state or "").strip().strip('"'),
        "Filing/Auction Type": str(filing_type or "").strip().strip('"'),
        "Sale/Filing Date": str(sale_date or "").strip().strip('"'),
        "Status": str(status or "").strip().strip('"'),
        "Amount/Owed": str(amount_owed or "").strip().strip('"'),
        "Buyer/Plaintiff": str(buyer_plaintiff or "").strip().strip('"'),
    }


def parse_clean_date(raw_val: str) -> str:
    val = (raw_val or "").strip()
    if not val:
        return ""
    dt = pd.to_datetime(val, errors="coerce")
    if pd.isna(dt):
        return ""
    return dt.strftime("%Y-%m-%d")


def dismiss_modals(page) -> None:
    """Clicks OK / Continue / Agree buttons if RealAuction shows a disclaimer popup."""
    for label in ["OK", "Continue", "I Agree", "Accept", "Close"]:
        btn = page.locator(f"button:has-text('{label}'), input[value='{label}'], a:has-text('{label}')").first
        if btn.count() > 0:
            try:
                btn.click(timeout=2000)
                page.wait_for_timeout(1000)
            except Exception:
                pass


def extract_dates_from_realauction_html(html: str, base_url: str, cutoff_date: str, only_upcoming: bool) -> List[tuple[str, str]]:
    """Extracts upcoming auction dates from RealAuction calendar HTML (attributes, JS, aria-labels, links)."""
    soup = BeautifulSoup(html, "html.parser")
    targets: List[tuple[str, str]] = []
    seen = set()

    # 1. Scan all MM/DD/YYYY occurrences inside calendar cells, links, onclicks, and aria-labels
    for el in soup.select("td, a, div, span"):
        attrs_blob = " ".join(str(v) for v in el.attrs.values())
        text_blob = el.get_text(" ", strip=True)
        combined_blob = f"{attrs_blob} {text_blob}"

        for m in re.finditer(r"\b(\d{1,2}/\d{1,2}/20\d{2})\b", combined_blob):
            raw_mdy = m.group(1)
            clean_dt = parse_clean_date(raw_mdy)
            if not clean_dt:
                continue
            if only_upcoming and clean_dt < cutoff_date:
                continue
            if clean_dt in seen:
                continue

            # Only treat as an auction day if element looks clickable or mentions auction/sale/items
            cls_str = " ".join(el.get("class", [])).lower()
            is_auction_cell = (
                el.name == "a"
                or "calsel" in cls_str
                or "calbox" in cls_str
                or "onclick" in el.attrs
                or "aria-label" in el.attrs
                or re.search(r"auction|sale|item|foreclos|sheriff|\b\d+\b", text_blob, re.I)
            )
            if not is_auction_cell:
                continue

            seen.add(clean_dt)
            href = el.get("href", "") if el.name == "a" else ""
            if href and not href.startswith("javascript"):
                target_url = urljoin(base_url, href)
            else:
                target_url = (
                    f"{base_url.rstrip('/')}/index.cfm?"
                    f"zaction=AUCTION&zmethod=PREVIEW&AUCTIONDATE={raw_mdy}"
                )
            targets.append((clean_dt, target_url))

    return targets


def scrape_realauction_calendar(
    base_url: str,
    county_state: str,
    filing_type: str,
    cutoff_date: str,
    only_upcoming: bool,
) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    cal_url = f"{base_url.rstrip('/')}/index.cfm?zaction=USER&zmethod=CALENDAR"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()
            page.goto(cal_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(3000)
            dismiss_modals(page)

            title = page.title()
            print(f"[{county_state}] Loaded page title: {title!r} | URL: {page.url}")

            date_targets: List[tuple[str, str]] = []
            seen_dates = set()

            # Check current month + next 2 months
            for step in range(3):
                if step > 0:
                    next_btn = page.locator(
                        "a[title*='Next'], .CALNEXT, td.CALNEXT, a:has-text('Next'), span:has-text('>')"
                    ).first
                    if next_btn.count() > 0:
                        try:
                            next_btn.click(timeout=3000)
                            page.wait_for_timeout(2000)
                        except Exception:
                            pass

                html = page.content()
                found = extract_dates_from_realauction_html(html, base_url, cutoff_date, only_upcoming)
                for clean_dt, t_url in found:
                    if clean_dt not in seen_dates:
                        seen_dates.add(clean_dt)
                        date_targets.append((clean_dt, t_url))

            date_targets.sort(key=lambda x: x[0])
            print(f"[{county_state}] Found {len(date_targets)} upcoming auction date(s): {[d for d, _ in date_targets[:10]]}")

            if not date_targets:
                # Print short diagnostic snippet so we can see what the page rendered
                body_text = re.sub(r"\s+", " ", BeautifulSoup(page.content(), "html.parser").get_text(" ", strip=True))
                print(f"[{county_state}] Page snippet: {body_text[:280]!r}")

            for clean_dt, target_url in date_targets[:8]:
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(2500)
                    dismiss_modals(page)

                    for page_num in range(4):
                        soup = BeautifulSoup(page.content(), "html.parser")
                        items = soup.select(".AUCTION_ITEM, div[id^='AITEM_'], tr.AUCTION_ITEM, .AUCTION_STATS")
                        if items:
                            for item in items:
                                lines = [ln.strip() for ln in item.get_text("\n", strip=True).split("\n") if ln.strip()]
                                case_id = ""
                                address = ""
                                amount = ""
                                status = "Upcoming Auction"
                                plaintiff = ""

                                for idx, ln in enumerate(lines):
                                    low = ln.lower()
                                    if ("case #" in low or "parcel" in low or "docket" in low) and idx + 1 < len(lines):
                                        case_id = lines[idx + 1]
                                    elif ("property address" in low or "address:" in low) and idx + 1 < len(lines):
                                        address = lines[idx + 1]
                                    elif ("opening bid" in low or "judgment" in low or "minimum bid" in low) and idx + 1 < len(lines):
                                        amount = lines[idx + 1]
                                    elif "plaintiff" in low and idx + 1 < len(lines):
                                        plaintiff = lines[idx + 1]
                                    elif "canceled" in low or "cancelled" in low:
                                        status = "Canceled"

                                if not address:
                                    for ln in lines:
                                        if re.match(r"^\d+\s+[A-Za-z0-9\s\.\-#]+", ln) and len(ln) > 8:
                                            address = ln
                                            break

                                if not case_id:
                                    for ln in lines:
                                        if re.search(r"\b(?:CV|GD|MG|20\d{2})\s*-?\s*\d+", ln, re.I):
                                            case_id = ln
                                            break

                                if address or case_id:
                                    rows.append(
                                        normalize_row(
                                            address=address,
                                            parcel_or_case=case_id,
                                            county_state=county_state,
                                            filing_type=filing_type,
                                            sale_date=clean_dt,
                                            status=status,
                                            amount_owed=amount,
                                            buyer_plaintiff=plaintiff,
                                        )
                                    )
                        else:
                            for tr in soup.select("table tr"):
                                cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                                if len(cells) >= 3 and any(re.search(r"\d+\s+[A-Za-z]+", c) for c in cells):
                                    rows.append(
                                        normalize_row(
                                            address=cells[1] if len(cells) > 1 else cells[0],
                                            parcel_or_case=cells[0],
                                            county_state=county_state,
                                            filing_type=filing_type,
                                            sale_date=clean_dt,
                                            status="Upcoming Auction",
                                            amount_owed=cells[2] if len(cells) > 2 else "",
                                            buyer_plaintiff=cells[3] if len(cells) > 3 else "",
                                        )
                                    )

                        next_page = page.locator("span.PageRight, a:has-text('Next Page'), input[title*='Next']").first
                        if next_page.count() > 0:
                            try:
                                next_page.click(timeout=2000)
                                page.wait_for_timeout(1500)
                            except Exception:
                                break
                        else:
                            break
                except Exception as inner_exc:
                    print(f"[{county_state}] Date {clean_dt} note: {inner_exc}")

            browser.close()
    except Exception as exc:
        print(f"[{county_state}] RealAuction error: {exc}")

    print(f"[{county_state}] Total extracted rows: {len(rows)}")
    return rows


def fetch_wayne_mi(cutoff_date: str, only_upcoming: bool) -> List[Dict[str, str]]:
    """Checks Wayne County Treasurer auction batch pages with verify=False due to broken intermediate SSL cert."""
    rows: List[Dict[str, str]] = []
    urls = [
        "https://waynecountytreasurermi.com/batches.html",
        "https://waynecountytreasurermi.com/",
    ]

    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15, verify=False)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            prop_links = [
                urljoin(url, a.get("href", ""))
                for a in soup.select("a[href*='properties.html']")
            ]
            print(f"[Wayne County, MI] Found {len(prop_links)} batch property link(s) on {url}")
            for p_url in list(dict.fromkeys(prop_links))[:5]:
                p_resp = requests.get(p_url, headers=HEADERS, timeout=15, verify=False)
                if p_resp.status_code != 200:
                    continue
                p_soup = BeautifulSoup(p_resp.text, "html.parser")
                for tr in p_soup.select("table tr"):
                    cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                    if len(cells) >= 3 and cells[0].lower() not in {"auction item id", "item id"}:
                        parcel = cells[1] if len(cells) > 1 else ""
                        addr = ", ".join([c for c in cells[2:5] if c])
                        if "removed" in parcel.lower():
                            continue
                        if only_upcoming:
                            continue
                        rows.append(
                            normalize_row(
                                address=addr,
                                parcel_or_case=parcel,
                                county_state="Wayne County, MI",
                                filing_type="Tax Foreclosure / Auction",
                                sale_date="",
                                status="Listed",
                                amount_owed="",
                                buyer_plaintiff="Wayne County Treasurer",
                            )
                        )
            if rows:
                break
        except Exception as exc:
            print(f"[Wayne County, MI] Note on {url}: {exc}")

    print(f"[Wayne County, MI] Total extracted rows: {len(rows)}")
    return rows


def build_csv(all_rows: List[Dict[str, Any]], output_path: str) -> pd.DataFrame:
    df = pd.DataFrame(all_rows, columns=OUTPUT_COLUMNS)
    if not df.empty:
        df = df.drop_duplicates(
            subset=["Property Address", "Parcel/Case ID", "County/State", "Sale/Filing Date"],
            keep="first",
        )
        df = df.sort_values(by=["Sale/Filing Date", "County/State"], ascending=[True, True])
    df.to_csv(output_path, index=False, quoting=csv.QUOTE_MINIMAL)
    return df


def send_email_with_csv(csv_path: str, row_count: int, county_summary: str, date_range: str) -> None:
    smtp_user = os.environ.get("GMAIL_ADDRESS", "").strip()
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    recipient = os.environ.get("RECIPIENT_EMAIL", "ryanrealtyy@proton.me").strip()

    if not smtp_user or not app_password:
        raise ValueError("Missing GMAIL_ADDRESS or GMAIL_APP_PASSWORD environment variables.")

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    msg = EmailMessage()
    msg["Subject"] = f"Daily Foreclosure & Sheriff Sale Leads ({today_str}) — {row_count} Upcoming Records"
    msg["From"] = smtp_user
    msg["To"] = recipient
    msg.set_content(
        f"Hi Ryan,\n\n"
        f"Attached is today's upcoming foreclosure & sheriff sale CSV ({row_count} deduplicated records).\n\n"
        f"Sale Date Range: {date_range}\n"
        f"Breakdown:\n{county_summary}\n\n"
        f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
    )

    with open(csv_path, "rb") as f:
        file_bytes = f.read()

    msg.add_attachment(
        file_bytes,
        maintype="text",
        subtype="csv",
        filename=os.path.basename(csv_path),
    )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(smtp_user, app_password)
        server.send_message(msg)

    print(f"Email sent successfully to {recipient}.")


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    date_tag = now_utc.strftime("%Y-%m-%d")
    csv_filename = f"county_leads_{date_tag}.csv"

    only_upcoming = os.environ.get("ONLY_UPCOMING", "true").lower() == "true"
    cutoff_date = os.environ.get("MIN_SALE_DATE", date_tag).strip() or date_tag

    combined: List[Dict[str, Any]] = []
    combined.extend(
        scrape_realauction_calendar(
            base_url="https://cuyahoga.sheriffsaleauction.ohio.gov",
            county_state="Cuyahoga County, OH",
            filing_type="Sheriff Foreclosure Sale",
            cutoff_date=cutoff_date,
            only_upcoming=only_upcoming,
        )
    )
    combined.extend(
        scrape_realauction_calendar(
            base_url="https://allegheny.pa.realforeclose.com",
            county_state="Allegheny County, PA",
            filing_type="Sheriff Sale",
            cutoff_date=cutoff_date,
            only_upcoming=only_upcoming,
        )
    )
    combined.extend(fetch_wayne_mi(cutoff_date, only_upcoming))

    df_final = build_csv(combined, csv_filename)
    final_count = len(df_final)

    if final_count > 0:
        counts = df_final["County/State"].value_counts().to_dict()
        county_summary = "\n".join(f"- {k}: {v}" for k, v in counts.items())
        valid_dates = df_final["Sale/Filing Date"][df_final["Sale/Filing Date"] != ""]
        date_range = f"{valid_dates.min()} to {valid_dates.max()}" if not valid_dates.empty else "Upcoming"
    else:
        county_summary = "- No records matched the current date/source filter."
        date_range = "N/A"

    print(f"Saved {final_count} deduplicated rows -> {csv_filename}")
    print(f"Sale Date Range: {date_range}")
    print(county_summary)

    if final_count == 0:
        print("Skipping email send because 0 upcoming records were found.")
        return

    if os.environ.get("SEND_EMAIL", "true").lower() == "true":
        send_email_with_csv(csv_filename, final_count, county_summary, date_range)
    else:
        print("SEND_EMAIL is false; skipping email delivery.")


if __name__ == "__main__":
    main()
