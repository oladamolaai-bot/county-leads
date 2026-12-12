import csv
import io
import os
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Dict, List
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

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


def pick_col(row: pd.Series, candidates: List[str]) -> str:
    """Finds the first matching column regardless of spaces/capitalization."""
    norm_map = {
        str(k).strip().lower().replace(" ", "").replace("_", ""): v
        for k, v in row.items()
    }
    for cand in candidates:
        key = cand.lower().replace(" ", "").replace("_", "")
        if key in norm_map and str(norm_map[key]).strip():
            return str(norm_map[key]).strip().strip('"')
    return ""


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
    """Returns YYYY-MM-DD if parseable, otherwise empty string."""
    val = (raw_val or "").strip()
    if not val:
        return ""
    dt = pd.to_datetime(val, errors="coerce")
    if pd.isna(dt):
        return ""
    return dt.strftime("%Y-%m-%d")


def fetch_allegheny_wprdc(cutoff_date: str, only_upcoming: bool) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    pkg_url = "https://data.wprdc.org/api/3/action/package_show?id=sheriff-sales"

    try:
        resp = requests.get(pkg_url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        resources = resp.json().get("result", {}).get("resources", [])

        csv_resources = [
            r
            for r in resources
            if r.get("datastore_active") or str(r.get("format", "")).upper() == "CSV"
        ]
        csv_resources.sort(
            key=lambda r: str(r.get("last_modified") or r.get("created") or ""),
            reverse=True,
        )

        for res in csv_resources[:2]:
            res_id = res.get("id")
            dump_url = (
                f"https://data.wprdc.org/datastore/dump/{res_id}"
                if res_id
                else res.get("url")
            )
            csv_resp = requests.get(dump_url, headers=HEADERS, timeout=45)
            csv_resp.raise_for_status()

            df = pd.read_csv(io.StringIO(csv_resp.text), dtype=str).fillna("")
            for _, rec in df.iterrows():
                street = pick_col(
                    rec,
                    ["Address", "StreetAddress", "PropertyAddress", "SiteAddress", "Location"],
                )
                city = pick_col(rec, ["Municipality", "City", "Muni", "Borough"])
                zipcode = pick_col(rec, ["Zip", "ZipCode", "PostalCode"])
                full_addr = ", ".join([p for p in [street, city, zipcode] if p])

                case_id = pick_col(
                    rec,
                    ["CaseNumber", "SaleNumber", "DocketNumber", "ParcelID", "BlockLot", "_id"],
                )
                raw_date = pick_col(
                    rec,
                    ["SaleDate", "AuctionDate", "IssueDate", "PostingDate", "FilingDate"],
                )
                clean_date = parse_clean_date(raw_date)
                status = pick_col(rec, ["Status", "Disposition", "SaleStatus"]) or str(
                    res.get("name", "Sheriff Sale")
                )
                amount = pick_col(
                    rec,
                    [
                        "MinimumBid",
                        "JudgmentAmount",
                        "UpsetPrice",
                        "DebtAmount",
                        "SalePrice",
                        "BidAmount",
                    ],
                )
                plaintiff = pick_col(
                    rec, ["Plaintiff", "PlaintiffName", "Buyer", "Purchaser", "Creditor"]
                )

                if only_upcoming and (not clean_date or clean_date < cutoff_date):
                    continue

                if full_addr or case_id:
                    rows.append(
                        normalize_row(
                            address=full_addr,
                            parcel_or_case=case_id,
                            county_state="Allegheny County, PA",
                            filing_type="Sheriff Sale",
                            sale_date=clean_date or raw_date,
                            status=status,
                            amount_owed=amount,
                            buyer_plaintiff=plaintiff,
                        )
                    )

        print(f"[Allegheny PA] Matched {len(rows)} records (cutoff >= {cutoff_date}, only_upcoming={only_upcoming}).")
    except Exception as exc:
        print(f"[Allegheny PA] Warning: {exc}")

    return rows


def fetch_cuyahoga_oh(cutoff_date: str, only_upcoming: bool) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    urls = [
        "https://cuyahoga.sheriffsaleauction.ohio.gov/",
        "https://cpdocket.cp.cuyahogacounty.gov/sheriffsearch/search.aspx",
    ]

    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
            if resp.status_code != 200:
                print(f"[Cuyahoga OH] {url} returned HTTP {resp.status_code}")
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            for tr in soup.select("table tr"):
                cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                if len(cells) >= 4 and not any(
                    h.lower() in cells[0].lower() for h in ["case", "parcel", "property", "batch"]
                ):
                    clean_date = parse_clean_date(cells[2] if len(cells) > 2 else "")
                    if only_upcoming and (not clean_date or clean_date < cutoff_date):
                        continue
                    rows.append(
                        normalize_row(
                            address=cells[1] if len(cells) > 1 else "",
                            parcel_or_case=cells[0],
                            county_state="Cuyahoga County, OH",
                            filing_type="Sheriff Foreclosure Sale",
                            sale_date=clean_date or (cells[2] if len(cells) > 2 else ""),
                            status=cells[3] if len(cells) > 3 else "Scheduled",
                            amount_owed=cells[4] if len(cells) > 4 else "",
                            buyer_plaintiff=cells[5] if len(cells) > 5 else "",
                        )
                    )
            if rows:
                break
        except Exception as exc:
            print(f"[Cuyahoga OH] Note on {url}: {exc}")

    print(f"[Cuyahoga OH] Matched {len(rows)} records.")
    return rows


def fetch_wayne_mi(cutoff_date: str, only_upcoming: bool) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    urls = [
        "https://waynecountytreasurermi.com/batches.html",
        "https://waynecountytreasurermi.com/",
        "https://www.waynecounty.com/elected/treasurer/foreclosure-auction.aspx",
    ]

    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
            if resp.status_code != 200:
                print(f"[Wayne MI] {url} returned HTTP {resp.status_code}")
                continue
            soup = BeautifulSoup(resp.text, "html.parser")

            # Check for property links (e.g., properties.html?batchId=...)
            prop_links = [
                urljoin(url, a.get("href", ""))
                for a in soup.select("a[href*='properties.html']")
            ]
            for p_url in list(dict.fromkeys(prop_links))[:5]:
                try:
                    p_resp = requests.get(p_url, headers=HEADERS, timeout=15)
                    if p_resp.status_code != 200:
                        continue
                    p_soup = BeautifulSoup(p_resp.text, "html.parser")
                    for tr in p_soup.select("table tr"):
                        cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                        if len(cells) >= 3 and cells[0].lower() not in {"auction item id", "item id"}:
                            parcel = cells[1] if len(cells) > 1 else ""
                            addr_parts = [c for c in cells[2:5] if c]
                            addr = ", ".join(addr_parts)
                            status = "Removed" if "removed" in parcel.lower() else "Listed"
                            if only_upcoming:
                                # Batch pages may not list a future sale date column
                                continue
                            rows.append(
                                normalize_row(
                                    address=addr,
                                    parcel_or_case=parcel,
                                    county_state="Wayne County, MI",
                                    filing_type="Tax Foreclosure / Auction",
                                    sale_date="",
                                    status=status,
                                    amount_owed="",
                                    buyer_plaintiff="Wayne County Treasurer",
                                )
                            )
                except Exception as exc:
                    print(f"[Wayne MI] Batch subpage note ({p_url}): {exc}")

            if rows:
                break
        except Exception as exc:
            print(f"[Wayne MI] Note on {url}: {exc}")

    print(f"[Wayne MI] Matched {len(rows)} records.")
    return rows


def build_csv(all_rows: List[Dict[str, Any]], output_path: str) -> pd.DataFrame:
    df = pd.DataFrame(all_rows, columns=OUTPUT_COLUMNS)
    if not df.empty:
        df = df.drop_duplicates(
            subset=["Property Address", "Parcel/Case ID", "County/State", "Sale/Filing Date"],
            keep="first",
        )
    df.to_csv(output_path, index=False, quoting=csv.QUOTE_MINIMAL)
    return df


def send_email_with_csv(csv_path: str, row_count: int, county_summary: str) -> None:
    smtp_user = os.environ.get("GMAIL_ADDRESS", "").strip()
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    recipient = os.environ.get("RECIPIENT_EMAIL", "ryanrealtyy@proton.me").strip()

    if not smtp_user or not app_password:
        raise ValueError("Missing GMAIL_ADDRESS or GMAIL_APP_PASSWORD environment variables.")

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    msg = EmailMessage()
    msg["Subject"] = f"Daily Foreclosure & Sheriff Sale Leads ({today_str}) — {row_count} Records"
    msg["From"] = smtp_user
    msg["To"] = recipient
    msg.set_content(
        f"Hi Ryan,\n\n"
        f"Attached is today's public records CSV ({row_count} deduplicated records) "
        f"for Cuyahoga County (OH), Wayne County (MI), and Allegheny County (PA).\n\n"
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
    combined.extend(fetch_cuyahoga_oh(cutoff_date, only_upcoming))
    combined.extend(fetch_wayne_mi(cutoff_date, only_upcoming))
    combined.extend(fetch_allegheny_wprdc(cutoff_date, only_upcoming))

    df_final = build_csv(combined, csv_filename)
    final_count = len(df_final)

    if final_count > 0:
        counts = df_final["County/State"].value_counts().to_dict()
        county_summary = "\n".join(f"- {k}: {v}" for k, v in counts.items())
    else:
        county_summary = "- No records matched the current date/source filter."

    print(f"Saved {final_count} deduplicated rows -> {csv_filename}")
    print(county_summary)

    if os.environ.get("SEND_EMAIL", "true").lower() == "true":
        send_email_with_csv(csv_filename, final_count, county_summary)
    else:
        print("SEND_EMAIL is false; skipping email delivery.")


if __name__ == "__main__":
    main()
