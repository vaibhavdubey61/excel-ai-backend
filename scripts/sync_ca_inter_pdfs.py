#!/usr/bin/env python3
"""
scripts/sync_ca_inter_pdfs.py

Audits and downloads missing CA Intermediate study material PDFs from official ICAI BoS:
https://boslive.icai.org/study_material_new_paper_details.php?c=intermediate&language=English&year=Applicable%20for%20May%202026%20Examination%20Onwards

Targets the 6 CA Inter papers:
  - Paper 1: Advanced Accounting -> study_materials/CA_Inter_English/CA_Inter_Advanced_Accounts/
  - Paper 2: Corporate and Other Laws -> study_materials/CA_Inter_English/CA_Inter_Corporate_Law/
  - Paper 3A & 3B: Income-tax Law + GST (including Corrigendum & Statutory Updates) -> study_materials/CA_Inter_English/CA_Inter_Taxation/
  - Paper 4: Cost and Management Accounting -> study_materials/CA_Inter_English/CA_Inter_Costing/
  - Paper 5: Auditing and Ethics -> study_materials/CA_Inter_English/CA_Inter_Auditing/
  - Paper 6A & 6B: Financial Management & Strategic Management -> study_materials/CA_Inter_English/CA_Inter_Financial_Management/
"""

import os
import sys
import re
import time
from urllib.parse import urljoin, unquote
from typing import Dict, List, Set, Tuple, Any
import httpx

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_MATERIALS_DIR = os.path.join(ROOT_DIR, "study_materials", "CA_Inter_English")

ROOT_URL = (
    "https://boslive.icai.org/study_material_new_paper_details.php"
    "?c=intermediate&language=English&year=Applicable%20for%20May%202026%20Examination%20Onwards"
)
BASE_BOS_URL = "https://boslive.icai.org/"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Mapping each CA Inter Paper to target local directory
PAPERS_CONFIG = [
    {
        "id": "paper1",
        "name": "Paper 1: Advanced Accounting",
        "folder": "CA_Inter_Advanced_Accounts",
        "keywords": ["advanced accounting", "paper-1", "paper 1"],
    },
    {
        "id": "paper2",
        "name": "Paper 2: Corporate and Other Laws",
        "folder": "CA_Inter_Corporate_Law",
        "keywords": ["corporate and other laws", "corporate law", "paper-2", "paper 2"],
    },
    {
        "id": "paper3",
        "name": "Paper 3A & 3B: Income-tax Law + GST",
        "folder": "CA_Inter_Taxation",
        "keywords": [
            "taxation", "income-tax", "income tax", "goods and services tax",
            "gst", "paper-3", "paper 3"
        ],
    },
    {
        "id": "paper4",
        "name": "Paper 4: Cost and Management Accounting",
        "folder": "CA_Inter_Costing",
        "keywords": ["cost and management accounting", "costing", "paper-4", "paper 4"],
    },
    {
        "id": "paper5",
        "name": "Paper 5: Auditing and Ethics",
        "folder": "CA_Inter_Auditing",
        "keywords": ["auditing and ethics", "auditing", "paper-5", "paper 5"],
    },
    {
        "id": "paper6",
        "name": "Paper 6A & 6B: Financial Management & Strategic Management",
        "folder": "CA_Inter_Financial_Management",
        "keywords": [
            "financial management", "strategic management", "paper-6", "paper 6"
        ],
    },
]


def is_toc_or_initial_page(filename: str, link_text: str = "") -> bool:
    """Detects initial pages / TOC / syllabus files to skip."""
    fn_lower = filename.lower().strip()
    lt_lower = link_text.lower().strip()

    # Explicit exclusions
    if "schedule_of_bos" in fn_lower:
        return True
    if fn_lower.endswith("-ip.pdf") or fn_lower.endswith("_ip.pdf") or "-ip-" in fn_lower:
        return True
    if any(k in fn_lower for k in ["initial", "index", "syllabus"]):
        return True
    if any(k in lt_lower for k in ["initial pages", "initial page", "preface", "index", "syllabus"]):
        return True

    return False


def get_all_existing_local_pdfs() -> Dict[str, str]:
    """Scans study_materials/CA_Inter_English/ and maps lowercase filename -> full path."""
    existing: Dict[str, str] = {}
    if not os.path.exists(BASE_MATERIALS_DIR):
        os.makedirs(BASE_MATERIALS_DIR, exist_ok=True)
        return existing

    for root, _, files in os.walk(BASE_MATERIALS_DIR):
        for f in files:
            if f.lower().endswith(".pdf"):
                existing[f.lower()] = os.path.join(root, f)
    return existing


def is_valid_pdf_file(path: str) -> bool:
    """Validates that local PDF file exists, is non-empty (>1KB), and has %PDF header."""
    if not os.path.exists(path):
        return False
    size = os.path.getsize(path)
    if size < 1024:
        return False
    try:
        with open(path, "rb") as f:
            header = f.read(10)
            return header.startswith(b"%PDF")
    except Exception:
        return False


def fetch_html(client: httpx.Client, url: str) -> Tuple[bool, str, str]:
    """Fetches HTML content with error tracking."""
    try:
        resp = client.get(url)
        if resp.status_code == 200:
            return True, resp.text, ""
        return False, "", f"HTTP {resp.status_code}"
    except httpx.ConnectError as ce:
        return False, "", f"ConnectError: {ce}"
    except httpx.TimeoutException as te:
        return False, "", f"Timeout: {te}"
    except Exception as e:
        return False, "", f"Error: {e}"


def crawl_paper_pages(
    client: httpx.Client,
    start_urls: List[str],
    paper_id: str
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], List[str]]:
    """
    Crawls BoS hierarchy recursively for a paper.
    Returns:
      (content_pdfs, skipped_toc_pdfs, failed_urls)
    """
    queue: List[str] = list(start_urls)
    visited: Set[str] = set()
    found_pdfs: Dict[str, Dict[str, str]] = {}  # url -> info dict
    failed_pages: List[str] = []

    subpage_patterns = [
        "sm_module.php",
        "sm_chapter_details.php",
        "sm_unit_details.php",
        "sm_sub_unit_details.php",
        "paper_details"
    ]

    while queue:
        current_url = queue.pop(0)
        if current_url in visited:
            continue
        visited.add(current_url)

        ok, html, err = fetch_html(client, current_url)
        if not ok:
            print(f"      [Blocked/Failed]: {current_url} -> {err}")
            failed_pages.append(f"{current_url} ({err})")
            continue

        # Extract all <a href="..."> links
        links = re.findall(r'<a\s+[^>]*href=["\'](.*?)["\'][^>]*>(.*?)</a>', html, re.IGNORECASE | re.DOTALL)
        for href, text in links:
            href_clean = href.strip()
            text_clean = re.sub(r'<[^>]+>', ' ', text).strip()
            if not href_clean or href_clean.startswith("#") or href_clean.startswith("javascript:"):
                continue

            full_link = urljoin(BASE_BOS_URL, href_clean)

            # Check if this is a PDF link
            if full_link.lower().endswith(".pdf") or "cdn.icai.org" in full_link.lower():
                fn = os.path.basename(unquote(full_link.split("?")[0]))
                if fn and full_link not in found_pdfs:
                    found_pdfs[full_link] = {
                        "url": full_link,
                        "filename": fn,
                        "title": text_clean or fn,
                        "source_page": current_url
                    }
            elif any(pat in href_clean.lower() for pat in subpage_patterns):
                # Avoid leaving BoS domain
                if "boslive.icai.org" in full_link and full_link not in visited and full_link not in queue:
                    queue.append(full_link)

    content_pdfs: List[Dict[str, str]] = []
    skipped_toc: List[Dict[str, str]] = []

    for pdf_info in found_pdfs.values():
        if is_toc_or_initial_page(pdf_info["filename"], pdf_info["title"]):
            skipped_toc.append(pdf_info)
        else:
            content_pdfs.append(pdf_info)

    return content_pdfs, skipped_toc, failed_pages


def download_pdf(
    client: httpx.Client,
    url: str,
    dest_path: str,
    max_retries: int = 3,
    timeout: float = 30.0
) -> Tuple[bool, str]:
    """Downloads a PDF with retries and header verification."""
    temp_path = dest_path + ".tmp"
    last_err = ""

    for attempt in range(1, max_retries + 1):
        try:
            resp = client.get(url, timeout=timeout)
            if resp.status_code == 200:
                content = resp.content
                if len(content) < 1024:
                    last_err = f"Downloaded content too small ({len(content)} bytes)"
                    time.sleep(1.5 * attempt)
                    continue
                if not content[:10].startswith(b"%PDF"):
                    last_err = f"Invalid PDF header: {content[:10]!r}"
                    time.sleep(1.5 * attempt)
                    continue

                # Write to temp file and rename atomically
                with open(temp_path, "wb") as f:
                    f.write(content)
                if os.path.exists(dest_path):
                    os.remove(dest_path)
                os.rename(temp_path, dest_path)
                return True, "OK"
            else:
                last_err = f"HTTP {resp.status_code}"
        except httpx.TimeoutException:
            last_err = "Timeout (30s)"
        except Exception as e:
            last_err = str(e)

        if attempt < max_retries:
            time.sleep(2.0 * attempt)

    if os.path.exists(temp_path):
        try:
            os.remove(temp_path)
        except Exception:
            pass

    return False, last_err


def main():
    print("=" * 80)
    print("ICAI BoS CA Intermediate PDF Sync & Audit Engine (Applicable for May 2026)")
    print(f"Target Root URL: {ROOT_URL}")
    print(f"Base Directory:  {BASE_MATERIALS_DIR}")
    print("=" * 80)

    # 1. Map existing files
    existing_local_map = get_all_existing_local_pdfs()
    print(f"[*] Found {len(existing_local_map)} existing PDF files across {BASE_MATERIALS_DIR}")

    # 2. Fetch root page to find module links and direct update links
    print("\n[*] Fetching CA Inter BoS Root Page...")
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=35.0) as client:
        ok, root_html, err = fetch_html(client, ROOT_URL)
        if not ok:
            print(f"[CRITICAL ERROR]: Could not fetch BoS Root URL: {err}")
            sys.exit(1)

        root_links = re.findall(r'<a\s+[^>]*href=["\'](.*?)["\'][^>]*>(.*?)</a>', root_html, re.IGNORECASE | re.DOTALL)
        print(f"[*] Root page parsed successfully. Total raw links: {len(root_links)}")

        # Assign root links to papers
        paper_start_urls: Dict[str, List[str]] = {p["id"]: [] for p in PAPERS_CONFIG}
        paper_direct_pdfs: Dict[str, List[Dict[str, str]]] = {p["id"]: [] for p in PAPERS_CONFIG}

        for href, text in root_links:
            clean_href = href.strip()
            clean_text = re.sub(r'<[^>]+>', ' ', text).strip()
            full_href = urljoin(BASE_BOS_URL, clean_href)

            if "schedule_of_bos" in full_href.lower():
                continue

            matched_paper_id = None
            combined_desc = (clean_text + " " + clean_href).lower()

            for p in PAPERS_CONFIG:
                if any(kw in combined_desc for kw in p["keywords"]):
                    matched_paper_id = p["id"]
                    break

            if matched_paper_id:
                if full_href.lower().endswith(".pdf") or "cdn.icai.org" in full_href.lower():
                    fn = os.path.basename(unquote(full_href.split("?")[0]))
                    paper_direct_pdfs[matched_paper_id].append({
                        "url": full_href,
                        "filename": fn,
                        "title": clean_text or fn,
                        "source_page": ROOT_URL
                    })
                elif "sm_module.php" in clean_href.lower():
                    if full_href not in paper_start_urls[matched_paper_id]:
                        paper_start_urls[matched_paper_id].append(full_href)

        # Print mapping overview
        print("\n[*] Discovered Paper Module Entry Points:")
        for p in PAPERS_CONFIG:
            pid = p["id"]
            direct_cnt = len(paper_direct_pdfs[pid])
            mod_cnt = len(paper_start_urls[pid])
            print(f"  - {p['name']}: {mod_cnt} module URL(s), {direct_cnt} direct PDF link(s)")

        # 3. Process each paper sequentially
        summary_results = []

        for p in PAPERS_CONFIG:
            pid = p["id"]
            pname = p["name"]
            pfolder = os.path.join(BASE_MATERIALS_DIR, p["folder"])
            os.makedirs(pfolder, exist_ok=True)

            print(f"\n" + "-" * 75)
            print(f"Scanning: {pname}")
            print(f"Target Folder: {pfolder}")

            # Crawl module links
            content_pdfs, skipped_toc, failed_pages = crawl_paper_pages(
                client=client,
                start_urls=paper_start_urls[pid],
                paper_id=pid
            )

            # Add direct PDFs from root (e.g. Corrigenda & Statutory Updates)
            for dpdf in paper_direct_pdfs[pid]:
                if is_toc_or_initial_page(dpdf["filename"], dpdf["title"]):
                    skipped_toc.append(dpdf)
                else:
                    if not any(cp["url"] == dpdf["url"] for cp in content_pdfs):
                        content_pdfs.append(dpdf)

            # De-duplicate by filename (case-insensitive)
            unique_content: Dict[str, Dict[str, str]] = {}
            for cp in content_pdfs:
                fn_key = cp["filename"].lower()
                if fn_key not in unique_content:
                    unique_content[fn_key] = cp

            # Check existing vs missing
            local_existing_for_paper = []
            missing_for_paper = []

            for fn_key, c_info in unique_content.items():
                target_dest = os.path.join(pfolder, c_info["filename"])
                # Check both in target folder and anywhere in CA_Inter_English
                if os.path.exists(target_dest) and is_valid_pdf_file(target_dest):
                    local_existing_for_paper.append(c_info["filename"])
                elif fn_key in existing_local_map and is_valid_pdf_file(existing_local_map[fn_key]):
                    local_existing_for_paper.append(c_info["filename"])
                else:
                    missing_for_paper.append(c_info)

            print(f"  Discovered Content PDFs: {len(unique_content)}")
            print(f"  Already Present Locally: {len(local_existing_for_paper)}")
            print(f"  Missing to Download:     {len(missing_for_paper)}")
            print(f"  Skipped Initial/TOC:     {len(skipped_toc)}")

            # Download missing sequentially
            newly_downloaded = []
            failed_downloads = list(failed_pages)

            for idx, item in enumerate(missing_for_paper, start=1):
                fn = item["filename"]
                url = item["url"]
                dest = os.path.join(pfolder, fn)
                print(f"    [{idx}/{len(missing_for_paper)}] Downloading {fn} ...", end=" ", flush=True)

                ok_dl, dl_err = download_pdf(client, url, dest, max_retries=3, timeout=30.0)
                if ok_dl:
                    sz_kb = round(os.path.getsize(dest) / 1024, 1)
                    print(f"SUCCESS ({sz_kb} KB)")
                    newly_downloaded.append(fn)
                    # Register in local map so subsequent papers don't re-download
                    existing_local_map[fn.lower()] = dest
                else:
                    print(f"FAILED: {dl_err}")
                    failed_downloads.append(f"{url} ({dl_err})")

            summary_results.append({
                "name": pname,
                "folder": p["folder"],
                "existing_count": len(local_existing_for_paper),
                "new_downloaded": newly_downloaded,
                "skipped_toc_count": len(skipped_toc),
                "skipped_toc_files": [s["filename"] for s in skipped_toc],
                "failed_urls": failed_downloads
            })

    # 4. Print clean summary table
    print("\n\n" + "=" * 90)
    print("                    CA INTERMEDIATE PDF AUDIT & SYNC SUMMARY")
    print("=" * 90)
    print(f"{'Subject / Paper':<38} | {'Existing':<8} | {'New DL':<8} | {'TOC Skip':<8} | {'Failed':<6}")
    print("-" * 90)

    total_existing = 0
    total_new = 0
    total_skipped = 0
    total_failed = 0

    for res in summary_results:
        p_name = res["name"][:36]
        e_cnt = res["existing_count"]
        n_cnt = len(res["new_downloaded"])
        s_cnt = res["skipped_toc_count"]
        f_cnt = len(res["failed_urls"])

        total_existing += e_cnt
        total_new += n_cnt
        total_skipped += s_cnt
        total_failed += f_cnt

        print(f"{p_name:<38} | {e_cnt:<8} | {n_cnt:<8} | {s_cnt:<8} | {f_cnt:<6}")

    print("-" * 90)
    print(f"{'TOTAL':<38} | {total_existing:<8} | {total_new:<8} | {total_skipped:<8} | {total_failed:<6}")
    print("=" * 90)

    # Detailed list of newly downloaded PDFs
    print("\n### Detailed Breakdown of Newly Downloaded PDFs:")
    has_any_new = False
    for res in summary_results:
        if res["new_downloaded"]:
            has_any_new = True
            print(f"\n* {res['name']} ({res['folder']}):")
            for fn in res["new_downloaded"]:
                print(f"    - {fn}")

    if not has_any_new:
        print("  None. All content PDFs were already present locally in study_materials/CA_Inter_English/!")

    # Detailed list of failures if any
    if total_failed > 0:
        print("\n### Failed / Blocked URLs:")
        for res in summary_results:
            if res["failed_urls"]:
                print(f"\n* {res['name']}:")
                for u in res["failed_urls"]:
                    print(f"    - {u}")

    print("\n" + "=" * 80)
    print("Sync complete. STOPPING HERE as requested before indexing.")
    print("=" * 80)


if __name__ == "__main__":
    main()
