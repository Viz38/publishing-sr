"""
Standalone async curl-only multi-page scraper for Google Sheets.

Reads domains from Col A of the DB tab, scrapes the homepage + matched subpages
(same path-matching logic as TypeA) using curl-cffi only, and writes:
  - Col B: cleaned text up to 45,000 chars (or failure reason)
  - Col C: overflow text beyond 45,000 chars (up to 45,000 chars)
"""

import argparse
import asyncio
import logging
import os
import sys
import time
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from sr_common.clients import GoogleSheetsClient
from sr_common.config import settings
from sr_common.utils import clean_html, is_parked_domain

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("curl_sheet_scraper")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

DEFAULT_PATHS = [
    ["about", "company", "who-we-are", "our-story"],
    ["product", "products", "platform", "solutions", "services"],
    ["pricing", "plans", "features", "customers", "case-studies"],
    ["contact", "team", "careers"],
]

COL_LIMIT = 45000


def extract_links(html: str, base_url: str) -> Set[str]:
    if not html:
        return set()
    soup = BeautifulSoup(html, "lxml")
    links: Set[str] = set()
    base_host = urlparse(base_url).netloc.replace("www.", "")
    for a in soup.find_all("a", href=True):
        full = urljoin(base_url, a["href"])
        if not full.startswith(("http://", "https://")):
            continue
        if urlparse(full).netloc.replace("www.", "") == base_host:
            links.add(full)
    return links


async def curl_fetch(url: str, timeout_sec: float = 12.0) -> Tuple[Optional[str], str, str]:
    """Fetches a URL using curl-cffi only (https:// then http:// fallback)."""
    urls = [url]
    if url.startswith("https://"):
        urls.append(url.replace("https://", "http://", 1))

    last_reason = "Unable To Scrap"
    for attempt_url in urls:
        try:
            async with AsyncSession(impersonate="chrome120") as s:
                resp = await asyncio.wait_for(
                    s.get(attempt_url, headers=HEADERS, timeout=timeout_sec, verify=False),
                    timeout=timeout_sec + 1.0,
                )
            if resp.status_code == 200 and resp.text and len(resp.text) > 200:
                return resp.text, str(resp.url), "Success"
            last_reason = f"HTTP {resp.status_code}"
            if resp.status_code in (403, 429, 503):
                break
        except asyncio.TimeoutError:
            last_reason = "Timeout"
        except Exception as e:
            last_reason = str(e)[:80]
            if "(6)" in last_reason.lower() or "could not resolve host" in last_reason.lower():
                return None, url, "Unable To Scrap (DNS)"
    return None, url, f"Unable To Scrap ({last_reason})"


async def scrape_domain_all_pages(domain: str, paths: List[List[str]]) -> Tuple[str, str]:
    """
    Scrapes homepage + matched sub-pages via curl-cffi, cleans HTML, and returns (col_b, col_c).
    If combined text > 45,000 chars, puts first 45k in col_b and remainder (up to 45k) in col_c.
    """
    html, final_url, reason = await curl_fetch(f"https://{domain}", timeout_sec=12.0)
    if not html:
        return reason, ""

    home_text = await clean_html(html)
    parked, kw = is_parked_domain(html, home_text)
    if parked:
        return f"Parked ({kw})", ""

    links = extract_links(html, final_url)
    target_urls: List[str] = []
    scraped_urls: Set[str] = {final_url}

    for group in paths:
        for p in group:
            p_low = p.lower()
            match = next((l for l in links if p_low in l.lower() and l not in scraped_urls), None)
            if match:
                target_urls.append(match)
                scraped_urls.add(match)
                break

    sub_texts: List[str] = []
    if target_urls:
        sub_sem = asyncio.Semaphore(3)

        async def _fetch_sub(u: str) -> str:
            async with sub_sem:
                sub_html, _, _ = await curl_fetch(u, timeout_sec=10.0)
                if sub_html:
                    return await clean_html(sub_html)
                return ""

        results = await asyncio.gather(*[_fetch_sub(u) for u in target_urls])
        sub_texts = [t for t in results if t and len(t) > 50]

    parts = [t for t in ([home_text] + sub_texts) if t]
    combined = "\n\n".join(parts).strip()

    if len(combined) < 100:
        return "Low Content", ""

    col_b = combined[:COL_LIMIT]
    col_c = combined[COL_LIMIT : COL_LIMIT * 2] if len(combined) > COL_LIMIT else ""
    return col_b, col_c


async def run_scraper(
    sheet_id: str,
    tab_name: str,
    start_row: int,
    workers_count: int,
    creds_file: str,
) -> None:
    gc = await GoogleSheetsClient.get_manager(creds_file).authorize()
    sheet = await gc.open_by_key(sheet_id)
    ws = await sheet.worksheet(tab_name)

    # Load Paths worksheet if present (TypeA style), else use DEFAULT_PATHS
    paths = DEFAULT_PATHS
    try:
        ws_paths = await sheet.worksheet("Paths")
        loaded = [[c for c in r if c.strip()] for r in await ws_paths.get_values("A1:T50") if any(r)]
        if loaded:
            paths = loaded
            logger.info(f"Loaded {len(paths)} path groups from 'Paths' tab.")
    except Exception:
        logger.info("No 'Paths' tab found; using default sub-page path groups.")

    col_a = await ws.col_values(1)
    domains: List[Tuple[int, str]] = []
    for idx, val in enumerate(col_a[start_row - 1 :], start=start_row):
        d = val.strip()
        if d and "." in d and " " not in d:
            d = d.replace("https://", "").replace("http://", "").split("/")[0]
            domains.append((idx, d))

    logger.info(f"Found {len(domains)} domains in Col A starting at Row {start_row}.")
    if not domains:
        return

    work_q: asyncio.Queue = asyncio.Queue()
    write_q: asyncio.Queue = asyncio.Queue()
    for item in domains:
        await work_q.put(item)

    async def _worker():
        while True:
            try:
                idx, domain = work_q.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                col_b, col_c = await scrape_domain_all_pages(domain, paths)
                await write_q.put({"range": f"B{idx}:C{idx}", "values": [[col_b, col_c]]})
                logger.info(f"Row {idx} ({domain}): B={len(col_b)} chars, C={len(col_c)} chars")
            except Exception as e:
                logger.error(f"Row {idx} ({domain}) error: {e}")
                await write_q.put({"range": f"B{idx}:C{idx}", "values": [[f"Error: {str(e)[:80]}", ""]]})
            finally:
                work_q.task_done()

    async def _writer():
        batch: List[Dict] = []
        last_flush = time.time()
        while True:
            try:
                item = await asyncio.wait_for(write_q.get(), timeout=1.0)
                if item is None:
                    write_q.task_done()
                    break
                batch.append(item)
                write_q.task_done()
            except asyncio.TimeoutError:
                pass

            if batch and (len(batch) >= 10 or (time.time() - last_flush) >= 3.0):
                await ws.batch_update(batch, value_input_option="RAW")
                logger.info(f"Flushed {len(batch)} rows to Google Sheet.")
                batch.clear()
                last_flush = time.time()

        if batch:
            await ws.batch_update(batch, value_input_option="RAW")
            logger.info(f"Flushed final {len(batch)} rows to Google Sheet.")

    writer_task = asyncio.create_task(_writer())
    worker_tasks = [asyncio.create_task(_worker()) for _ in range(workers_count)]
    await asyncio.gather(*worker_tasks)
    await write_q.put(None)
    await writer_task
    logger.info("All domains scraped and written to Col B / Col C.")


def default_creds_path() -> str:
    for rel in ("TypeA/TypeA.json", "TypeB/TypeB.json", "TypeC/TypeC.json"):
        p = os.path.join(BASE_DIR, rel)
        if os.path.exists(p):
            return p
    return os.path.join(BASE_DIR, "TypeA/TypeA.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Curl-only multi-page scraper (Col A -> Col B/C)")
    parser.add_argument("--sheet_id", default=getattr(settings, "TYPEA_SHEET_ID", ""), help="Google Sheet ID")
    parser.add_argument("--tab", default="DB", help="Worksheet name (default: DB)")
    parser.add_argument("--start_row", type=int, default=2, help="Start row in Col A (default: 2)")
    parser.add_argument("--workers", type=int, default=20, help="Concurrent curl workers (default: 20)")
    parser.add_argument("--creds", default=default_creds_path(), help="Service account JSON path")
    args = parser.parse_args()

    if not args.sheet_id:
        raise SystemExit("Error: pass --sheet_id <GOOGLE_SHEET_ID>")

    asyncio.run(run_scraper(args.sheet_id, args.tab, args.start_row, args.workers, args.creds))

