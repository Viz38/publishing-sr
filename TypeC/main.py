import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import aiohttp
from camoufox.async_api import AsyncCamoufox
import camoufox.utils
from browserforge.fingerprints import Screen

# Runtime compatibility patch: strip unmapped fingerprint properties to prevent startup crashes
try:
    _orig_validate_config = camoufox.utils.validate_config
    def _safe_validate_config(config_map, path=None):
        try:
            property_types = camoufox.utils._load_properties(path=path)
            keys_to_remove = [k for k in config_map if k not in property_types]
            for k in keys_to_remove:
                config_map.pop(k, None)
        except Exception:
            pass
        try:
            return _orig_validate_config(config_map, path=path)
        except Exception:
            pass
    camoufox.utils.validate_config = _safe_validate_config
except Exception:
    pass
import gspread_asyncio
from oauth2client.service_account import ServiceAccountCredentials
from bs4 import BeautifulSoup
import logging
import re
import json
import os
import time
import psutil
import signal
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Dict, List, Set, Tuple, Optional, Union, Any
from urllib.parse import urlparse
from dotenv import load_dotenv

from sr_common.config import settings
from sr_common.utils import (
    call_gemini_api, call_tracxn_api, get_dynamic_max_workers, SystemHealthMonitor, 
    GeminiCacheManager, clean_html, is_parked_domain,
    update_manual_curation_date, is_tc_scraper_mode, col_to_index,
    reconcile_sheet_gaps, TrackingCacheManager, get_optimized_tcp_connector, trim_memory
)
from sr_common.nim_client import NIMKeyManager, call_nvidia_nim_api
from sr_common.clients import RateLimiter, MultiTierRateLimiter, GoogleSheetsClient
from sr_common.fetcher import StealthFetcher, BrowserManager
from sr_common.supabase_client import fetch_scraped_content
from sr_common.stealth import get_browser_profile
from TypeC.prompt_typec import PROMPT_TYPE_C_TEMPLATE
from TypeC.staged_scraper import TierCache, fetch_curl_then_scrapling, fetch_camoufox_tab

# Staged pipeline pool sizes (replaces the old 5-worker _DYNAMIC_WORKERS cap)
SCRAPE_WORKERS = 15
CAMOFOX_WORKERS = 3
LLM_WORKERS = 8
UPDATE_WORKERS = 2

gemini_limiter = RateLimiter(2000)

# Configuration
CONFIG = {
    "SHEET_ID": settings.TYPEC_SHEET_ID,
    "PROMPTS_SHEET_ID": settings.PROMPTS_SHEET_ID,
    "FEED_OWNER_SHEET_ID": settings.FEED_OWNER_SHEET_ID,
    "EXTRACTING_SHEET_NAME": "DB",
    "TRACKING_SHEET_ID": "1OvBOAXc_Y5aDLcK-BGCALFUZyJWLYolmFkr3tmo7mj4",
    "CREDENTIALS_FILE": os.path.join(os.path.dirname(os.path.abspath(__file__)), "TypeC.json"),
    "MAX_WORKERS": SCRAPE_WORKERS,
    "MAX_CONCURRENT_BROWSERS": CAMOFOX_WORKERS,
    "NVIDIA_API_URL": settings.NVIDIA_API_URL,
    "NVIDIA_MODEL": settings.NVIDIA_MODEL,
    "NVIDIA_KEYS_SHEET_ID": settings.NVIDIA_KEYS_SHEET_ID,
    "NVIDIA_KEYS_TAB_NAME": settings.NVIDIA_KEYS_TAB_NAME,
    "GEMINI_API_URL": settings.GEMINI_API_URL,
    "GEMINI_API_KEY": settings.TYPEC_GEMINI_API_KEY,
    "MAX_PROMPT_SIZE": settings.MAX_PROMPT_SIZE,
    "BATCH_SIZE": settings.BATCH_SIZE,
    "REQUEST_TIMEOUT": settings.REQUEST_TIMEOUT,
    "MAX_RETRIES": settings.MAX_RETRIES,
    "RETRY_DELAY": settings.RETRY_DELAY
}

HEADERS = {
    "accessToken": settings.TYPEC_TRACXN_ACCESS_TOKEN,
    "Content-Type": "application/json",
    "X-Request-Source": 'rajath.upadhya@tracxn.com | Python | SR-Publishing/TypeC | SR-Publishing-Engine'
}

# Configure logging
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOGS_DIR = os.path.join(BASE_DIR, 'Logs')
PROGRESS_FILE = os.path.join(BASE_DIR, ".progress.json")
STOP_FILE = os.path.join(BASE_DIR, ".stop_requested")
os.makedirs(LOGS_DIR, exist_ok=True)

def setup_logger(name, log_file, level=logging.INFO):
    handler = RotatingFileHandler(log_file, maxBytes=50*1024*1024, backupCount=5, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.addHandler(handler)
    logger.propagate = False
    return logger

# 1. Scrap Logs
scrap_logger = setup_logger('scrap', os.path.join(LOGS_DIR, 'scrap.logs'))
# 2. Pipeline Logs
pipeline_logger = setup_logger('pipeline', os.path.join(LOGS_DIR, 'pipeline.logs'))
# 3. System Integrity Logs
system_logger = setup_logger('system', os.path.join(LOGS_DIR, 'system.logs'))
# 4. Root Logger (API)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        RotatingFileHandler(os.path.join(LOGS_DIR, 'api.logs'), maxBytes=50*1024*1024, backupCount=5, encoding='utf-8')
    ]
)

# Snapshots directory for debug mode
SNAPSHOTS_DIR = os.path.join(LOGS_DIR, 'Snapshots')
os.makedirs(SNAPSHOTS_DIR, exist_ok=True)

async def log_system_metrics():
    """Background task to log system integrity metrics every 60 seconds."""
    while True:
        try:
            cpu = psutil.cpu_percent()
            mem = psutil.virtual_memory().percent
            disk = psutil.disk_usage('/').percent
            load = os.getloadavg() if hasattr(os, 'getloadavg') else (0,0,0)
            system_logger.info(f"HEALTH: CPU: {cpu}% | RAM: {mem}% | DISK: {disk}% | LOAD: {load}")
        except Exception as e:
            system_logger.error(f"HEALTH_ERR: {str(e)}")
        await asyncio.sleep(60)

gemini_limiter = RateLimiter(2000)
tracxn_limiter = MultiTierRateLimiter(os.path.join(LOGS_DIR, 'tracxn_rate_limit.db'), {'second': 95})

async def save_snapshot(domain: str, html: str, reason: str):
    """Saves HTML snapshot for debugging purposes."""
    try:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_domain = re.sub(r'[^\w\-]', '_', domain)
        filename = f"{safe_domain}_{reason}_{ts}.html"
        filepath = os.path.join(SNAPSHOTS_DIR, filename)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(html)
        scrap_logger.info(f"SNAPSHOT: Saved {filename} for debugging")
    except Exception as e:
        scrap_logger.error(f"SNAPSHOT_ERR: Could not save snapshot: {e}")

# Global fetcher instance (kept for direct/legacy helpers)
fetcher = StealthFetcher()


class StageMetrics:
    """Tracks per-stage counts, failures, and average processing durations."""

    def __init__(self):
        self._stats: Dict[str, Dict[str, float]] = {
            "scrape": {"count": 0, "failures": 0, "total_sec": 0.0},
            "camoufox": {"count": 0, "failures": 0, "total_sec": 0.0},
            "llm": {"count": 0, "failures": 0, "total_sec": 0.0},
            "update": {"count": 0, "failures": 0, "total_sec": 0.0},
        }

    def record(self, stage: str, elapsed_sec: float, failed: bool = False) -> None:
        s = self._stats.setdefault(stage, {"count": 0, "failures": 0, "total_sec": 0.0})
        s["count"] += 1
        s["total_sec"] += elapsed_sec
        if failed:
            s["failures"] += 1

    def format_summary(self, queues: Optional[Dict[str, asyncio.Queue]] = None) -> str:
        parts = []
        for stage in ("scrape", "camoufox", "llm", "update"):
            s = self._stats[stage]
            cnt = int(s["count"])
            fails = int(s["failures"])
            avg = (s["total_sec"] / cnt) if cnt else 0.0
            q_info = f" q={queues[stage].qsize()}" if (queues and stage in queues and queues[stage] is not None) else ""
            parts.append(f"{stage}[n={cnt} fail={fails} avg={avg:.2f}s{q_info}]")
        return "METRICS: " + " | ".join(parts)


class RetryTracker:
    """Records every failed domain with its stage and reason to TypeC/Logs/failed_retries.json."""

    def __init__(self, filepath: str):
        self.filepath = filepath
        self.items: List[Dict[str, Any]] = []
        self._lock = asyncio.Lock()

    async def add(self, idx: int, domain: str, stage: str, reason: str) -> None:
        async with self._lock:
            self.items.append({
                "row": idx,
                "domain": domain,
                "stage": stage,
                "reason": str(reason)[:500],
                "ts": datetime.now().isoformat(),
            })

    async def save(self) -> None:
        async with self._lock:
            data = list(self.items)
        if not data:
            return

        def _write():
            os.makedirs(os.path.dirname(self.filepath), exist_ok=True)
            tmp = f"{self.filepath}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self.filepath)

        try:
            await asyncio.to_thread(_write)
        except Exception as e:
            pipeline_logger.warning(f"RETRY_TRACKER: Failed to save {self.filepath}: {e}")


async def scrape_domain_stage1(browser, row, h_map) -> Dict:
    """Stage 1a: Fast Scraper Worker.
    Scrapes the domain, cleans HTML, checks parked status.
    Returns body text and scraper status immediately without blocking on LLM."""
    domain = row[h_map["domain"]]
    pipeline_logger.debug(f"SCRAPE START: {domain}")
    
    raw_data = row[17] if len(row) > 17 else ""
    scraper_used = "Manual"
    
    if raw_data.strip():
        pipeline_logger.debug(f"PROCESS: Found raw data for {domain}, skipping scrape.")
        return {"status": "ok", "domain": domain, "body": raw_data.strip(), "scraper_used": scraper_used}
    
    # Check Scraper Type from row (Col S = index 18)
    scraper_idx = h_map.get("scraper_idx", 18)
    raw_scraper_type = row[scraper_idx].strip() if len(row) > scraper_idx else ""
    use_tc = is_tc_scraper_mode(raw_scraper_type)
    
    body = None
    if use_tc:
        supabase_content = await fetch_scraped_content(domain)
        if supabase_content:
            body = supabase_content
            scraper_used = "Tech Crawler"
            pipeline_logger.debug(f"DATASOURCE: {domain} → Tech Crawler (Supabase, {len(body)} chars)")
        else:
            pipeline_logger.debug(f"DATASOURCE: {domain} → BU (built-in scraper fallback from TC miss)")
    
    if not body:
        scraper_used = "BU"
        if not use_tc:
            pipeline_logger.debug(f"DATASOURCE: {domain} → BU (built-in scraper)")
        html, final_url, reason = await fetcher.fetch(browser, f"https://{domain}")

        if html is None:
            pipeline_logger.error(f"PROCESS FAILED: {domain} | Reason: {reason}")
            return {"status": "error", "domain": domain, "reason": reason, "scraper_used": scraper_used}
        if len(html) < 300:
            pipeline_logger.error(f"PROCESS FAILED: {domain} | Reason: Low Content ({len(html)} chars)")
            return {"status": "error", "domain": domain, "reason": "Low Content", "scraper_used": scraper_used}
            
        body = await clean_html(html)
        pipeline_logger.debug(f"PROCESS: Scraped {domain} | Length: {len(body)}")
        
        # Check for parked
        parked, kw = is_parked_domain(html, body)
        if parked:
            pipeline_logger.warning(f"PROCESS FAILED: {domain} | Reason: Parked ({kw})")
            return {"status": "error", "domain": domain, "reason": "Parked", "scraper_used": scraper_used}
            
    if len(body) < 100:
        pipeline_logger.warning(f"PROCESS FAILED: {domain} | Reason: Low content")
        return {"status": "error", "domain": domain, "reason": "Low content", "scraper_used": scraper_used}
        
    return {"status": "ok", "domain": domain, "body": body, "scraper_used": scraper_used}


async def call_llm_stage1(session, domain: str, body: str, row: list, f_ids: dict, h_map: dict, scraper_used: str, nim_key_manager, nim_semaphore=None) -> Dict:
    """Stage 1c: Dedicated Parallel LLM Worker.
    Calls NVIDIA NIM (25s timeout, 1 in-flight per key, retry once on a different key,
    low max_tokens=600, compact output). Falls back to Gemini if 2 NVIDIA keys fail."""
    llm_calls = 0
    llm_rows = 1

    # Strip HTML if raw HTML slipped through; keep clean text concise for low latency
    clean_text = await clean_html(body) if ("<html" in body.lower() or "<div" in body.lower()) else body
    user_p1 = (
        f"<domain>{domain}</domain>\n\n<website_extract>\n{clean_text}\n</website_extract>\n"
        f"Respond concisely (SD and LD only, or compact JSON {{\"SD\": \"...\", \"LD\": \"...\"}})."
    )

    res_obj = None
    try:
        res_obj = await call_nvidia_nim_api(
            session,
            user_p1,
            nim_key_manager,
            model=CONFIG.get("NVIDIA_MODEL"),
            endpoint=CONFIG.get("NVIDIA_API_URL"),
            system_instruction=PROMPT_TYPE_C_TEMPLATE,
            temperature=0.0,
            max_tokens=600,
            max_retries=2,
            request_timeout=25.0,
            max_in_flight_per_key=1,
        )
    except Exception as e:
        pipeline_logger.warning(f"[LLM] NVIDIA NIM exception for {domain}: {e}")

    # Gemini fallback if two NVIDIA keys fail (or NIM returned failure/empty)
    if res_obj is None or not res_obj.success or not res_obj.text or res_obj.text.startswith("Error"):
        pipeline_logger.warning(f"[LLM] NVIDIA NIM failed for {domain}; falling back to Gemini...")
        try:
            res_obj = await asyncio.wait_for(
                call_gemini_api(
                    session,
                    user_p1,
                    gemini_limiter,
                    api_key=CONFIG.get("GEMINI_API_KEY"),
                    system_instruction=PROMPT_TYPE_C_TEMPLATE,
                ),
                timeout=25.0,
            )
        except asyncio.TimeoutError:
            pipeline_logger.error(f"[LLM] Gemini fallback timeout (25s) for {domain}")
            return {"type": "error", "reason": "LLM failed - timeout (NIM + Gemini)", "scraper_used": scraper_used}
        except Exception as ge:
            pipeline_logger.error(f"[LLM] Gemini fallback error for {domain}: {ge}")
            return {"type": "error", "reason": f"LLM failed - {str(ge)[:150]}", "scraper_used": scraper_used}

    # Release prompt/body text memory immediately while keeping a short preview for error logging
    prompt_preview = user_p1[:1200]
    del clean_text
    del user_p1
    
    llm_calls += 1
    res, in_p, out_p = res_obj.text, res_obj.prompt_tokens, res_obj.candidate_tokens
    think_tokens = res_obj.thinking_tokens
    think_text = res_obj.thinking_text
    
    tokens = {"in": in_p, "out": out_p, "think": think_tokens}

    pipeline_logger.debug(
        f"LLM CALL [{domain}] tokens in={in_p} out={out_p} think={think_tokens} | "
        f"response_preview={str(res)[:120]!r}"
    )
    
    from sr_common.utils import extract_descriptions
    sd, ld = extract_descriptions(res)
    if sd == "NO_DATA":
        pipeline_logger.warning(f"PROCESS FAILED: {domain} | Reason: Insufficient content (AI reported NO_DATA)")
        return {"type": "error", "reason": "Low content", "tokens": tokens, "llm_calls": llm_calls, "llm_rows": llm_rows, "scraper_used": scraper_used}
    if sd == "PARKED_LLM":
        pipeline_logger.warning(f"PROCESS FAILED: {domain} | Reason: Parked (AI reported PARKED_LLM)")
        return {"type": "error", "reason": "Parked", "tokens": tokens, "llm_calls": llm_calls, "llm_rows": llm_rows, "scraper_used": scraper_used}
    if not sd or not ld:
        clean_res = " ".join(str(res).split()) if res else ""
        if clean_res.startswith("<system_role>") or "<output_contract>" in clean_res:
            clean_res = "Prompt echo detected / incomplete output"
        reason = f"LLM failed - missing descriptions: {clean_res[:200]}" if clean_res else "LLM failed - missing descriptions: <EMPTY RESPONSE>"
        pipeline_logger.error(
            f"LLM FAILURE DETAILS [{domain}]\n"
            f"  PROMPT USER (first 1200):\n{prompt_preview}\n"
            f"  RAW THINKING (first 600):\n{str(think_text)[:600]}\n"
            f"  RAW TEXT    (first 1200):\n{str(res)[:1200]}\n"
            f"  TOKENS in={in_p} out={out_p} think={think_tokens}"
        )
        pipeline_logger.error(f"PROCESS FAILED: {domain} | Reason: {reason[:200]}")
        return {"type": "error", "reason": reason, "raw_response": res, "tokens": tokens, "llm_calls": llm_calls, "llm_rows": llm_rows, "scraper_used": scraper_used}

    pipeline_logger.debug(f"PROCESS SUCCESS: {domain}")
    f_id = f_ids.get(row[h_map["funnel_name"]].split(" : ")[1] if " : " in row[h_map["funnel_name"]] else row[h_map["funnel_name"]], "")
    return {
        "type": "success", "dp_id": row[h_map["dp_id"]], "funnel_id": row[h_map["funnel_id"]], "feed_id": f_id,
        "sd": sd, "ld": ld, "tokens": tokens, "llm_calls": llm_calls, "llm_rows": llm_rows,
        "company_name": row[h_map["company_name"]] if len(row) > h_map["company_name"] else "",
        "funnel_name": row[h_map["funnel_name"]] if len(row) > h_map["funnel_name"] else "",
        "body_len": len(body), "scraper_used": scraper_used,
        "raw_data": body if scraper_used == "Tech Crawler" else ""
    }


async def process_domain_stage1(browser, session, row, prompts, f_ids, h_map, nim_key_manager, nim_semaphore=None) -> Dict:
    """Unified helper for direct/fallback execution."""
    scrape_res = await scrape_domain_stage1(browser, row, h_map)
    if scrape_res.get("status") == "error":
        return {"type": "error", "reason": scrape_res.get("reason", "Unable To Scrap"), "scraper_used": scrape_res.get("scraper_used", "BU")}
    domain = scrape_res["domain"]
    body = scrape_res["body"]
    scraper_used = scrape_res["scraper_used"]
    return await call_llm_stage1(session, domain, body, row, f_ids, h_map, scraper_used, nim_key_manager, nim_semaphore)

class TypeCPipeline:
    def __init__(self, start_row: int, mode: str):
        self.start_row = start_row
        self.mode = mode
        self.config = CONFIG.copy()
        self.apply_formatting = True
        self.stop_requested = False

    async def _stop_monitor(self, w_q=None):
        """Monitors for graceful stop request via SIGTERM or STOP_FILE.
        When stop is requested, sets stop_requested=True so workers complete current
        work and safely exit without discarding queued items."""
        while not (self.stop_requested or os.path.exists(STOP_FILE)):
            await asyncio.sleep(0.5)
        self.stop_requested = True
        pipeline_logger.warning("GRACEFUL STOP TRIGGERED: Halting domain workers (preserving work_queue)...")

    async def run(self):
        pipeline_logger.info(f"PIPELINE START: Row {self.start_row} | Mode: {self.mode}")
        self.report_progress(0, 0, 0, 0)
        # Start system monitoring
        asyncio.create_task(log_system_metrics())

        loop = asyncio.get_running_loop()
        def _on_sigterm():
            pipeline_logger.warning("SIGTERM RECEIVED: Initiating graceful stop...")
            self.stop_requested = True
        try:
            loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
        except (NotImplementedError, RuntimeError):
            pass
        
        while True:
            try:
                pipeline_logger.info("Connecting to Google Sheets...")
                gc = await GoogleSheetsClient.get_manager(self.config["CREDENTIALS_FILE"]).authorize()
                sheet = await gc.open_by_key(self.config["SHEET_ID"])
                ws = await sheet.worksheet(self.config["EXTRACTING_SHEET_NAME"])
                
                pipeline_logger.info("Determining active data range in worksheet...")
                col_b = await ws.col_values(2)
                last_populated_row = max(len(col_b), self.start_row)
                fetch_end = min(ws.row_count, last_populated_row + 50)

                pipeline_logger.info(f"Fetching data from Row {self.start_row} to {fetch_end}...")
                all_rows = await ws.get_values(f"A{self.start_row}:AB{fetch_end}")
                data_rows = []
                for i, r in enumerate(all_rows):
                    if len(r) < 2: continue
                    r.extend([""] * max(0, 40 - len(r)))
                    real_idx = self.start_row + i
                    # Detect if row is a header or engine label
                    if r[1].strip() in ["TypeA", "TypeB", "TypeC", "Type A", "Type B", "Type C"]:
                        # Shifted sheet detection: Domain is in index 2
                        if len(r) > 2 and "." in r[2] and " " not in r[2].strip():
                            data_rows.append((real_idx, r))
                    elif "." in r[1] and " " not in r[1].strip():
                        # Standard sheet detection: Domain is in index 1
                        data_rows.append((real_idx, r))
                
                total = len(data_rows)
                pipeline_logger.info(f"Total rows to process: {total}")
                self.report_progress(0, total, 0, 0)
                break
            except Exception as e:
                pipeline_logger.error(f"Startup failed (Sheets Connection/DNS): {e}. Retrying in 10s...")
                await asyncio.sleep(10)
        
        h_map = {
            "domain": 1, "dp_id": 2, "funnel_id": 4, "tags": 5, "company_name": 6,
            "sd": 8, "ld": 9, "feed_id": 10, "funnel_name": 3, "r1": "H",
            "scraper_col": "S", "scraper_idx": 18
        }
        
        if data_rows:
            max_idx = max(idx for idx, _ in data_rows)
            if max_idx > ws.row_count:
                needed = max_idx - ws.row_count + 100
                pipeline_logger.info(f"Expanding worksheet grid: adding {needed} rows...")
                await ws.add_rows(needed)
        
        p_sheet = await gc.open_by_key(self.config["PROMPTS_SHEET_ID"])
        prompts = [r[1] for r in (await (await p_sheet.worksheet("Prompts")).get_values())[1:10]]
        fo_sheet = await gc.open_by_key(self.config["FEED_OWNER_SHEET_ID"])
        f_ids = {r[0]: r[1] for r in (await (await fo_sheet.worksheet("Feed Owner Details")).get_values())}

        nim_key_manager = NIMKeyManager(
            sheet_id=self.config.get("NVIDIA_KEYS_SHEET_ID"),
            tab_name=self.config.get("NVIDIA_KEYS_TAB_NAME", "SS keys"),
            credentials_file=self.config["CREDENTIALS_FILE"]
        )
        await nim_key_manager.load_keys_from_sheet()
        pipeline_logger.info(f"NIM: Initialized NIMKeyManager with {nim_key_manager.total_keys} keys from sheet")

        async with aiohttp.ClientSession(connector=get_optimized_tcp_connector()) as session:
            scrape_q = asyncio.Queue()
            camofox_q = asyncio.Queue()
            llm_q = asyncio.Queue()
            update_q = asyncio.Queue()
            tracxn_q = asyncio.Queue()

            for idx, row in data_rows:
                await scrape_q.put((idx, row))

            tier_cache = TierCache(os.path.join(LOGS_DIR, "tier_cache.json"))
            metrics = StageMetrics()
            retry_tracker = RetryTracker(os.path.join(LOGS_DIR, "failed_retries.json"))
            update_lock = asyncio.Lock()
            shared_update_state = {
                "processed_indices": set(),
                "success": 0,
                "fail": 0,
                "batch_in": 0,
                "batch_out": 0,
                "batch_think": 0,
                "batch_rows": 0,
                "batch_calls": 0,
                "tracking_ws": None,
            }

            stop_monitor_task = asyncio.create_task(self._stop_monitor(scrape_q))
            update_workers = [
                asyncio.create_task(
                    self.sheet_writer(
                        update_q, ws, len(data_rows), gc, "TypeC", tracxn_q,
                        shared_state=shared_update_state, state_lock=update_lock, metrics=metrics
                    )
                )
                for _ in range(UPDATE_WORKERS)
            ]
            heartbeat_task = asyncio.create_task(
                self.heartbeat_reporter(
                    tracxn_q,
                    metrics=metrics,
                    queues={"scrape": scrape_q, "camoufox": camofox_q, "llm": llm_q, "update": update_q},
                )
            )
            tracxn_workers = [
                asyncio.create_task(self.tracxn_worker(tracxn_q, update_q, session))
                for _ in range(5)
            ]

            if self.mode == "phase2":
                tasks = [
                    asyncio.create_task(
                        self.domain_worker(
                            scrape_q, update_q, tracxn_q, None, session, prompts, f_ids, h_map, nim_key_manager
                        )
                    )
                    for _ in range(SCRAPE_WORKERS)
                ]
                await asyncio.gather(*tasks, return_exceptions=True)
            else:
                browser_mgr = BrowserManager(max_navigations=150)
                try:
                    pipeline_logger.info(
                        f"Starting STAGED pipeline for {len(data_rows)} domains: "
                        f"scrape={SCRAPE_WORKERS} -> camofox={CAMOFOX_WORKERS} -> llm={LLM_WORKERS} -> update={UPDATE_WORKERS}"
                    )

                    # Stage 1a: 15 Scrape Workers (curl -> Scrapling -> camofox_q)
                    scraper_tasks = [
                        asyncio.create_task(
                            self.scraper_worker(
                                scrape_q, camofox_q, llm_q, update_q, h_map, tier_cache, metrics, retry_tracker
                            )
                        )
                        for _ in range(SCRAPE_WORKERS)
                    ]

                    # Stage 1b: 3 Camoufox Workers (1 dedicated tab each, no semaphore)
                    camofox_tasks = [
                        asyncio.create_task(
                            self.camofox_worker(
                                camofox_q, llm_q, update_q, browser_mgr, h_map, tier_cache, metrics, retry_tracker
                            )
                        )
                        for _ in range(CAMOFOX_WORKERS)
                    ]

                    # Stage 1c: 8 LLM Workers (25s NIM + Gemini fallback)
                    llm_tasks = [
                        asyncio.create_task(
                            self.llm_worker(
                                llm_q, update_q, tracxn_q, session, f_ids, h_map, nim_key_manager, metrics, retry_tracker
                            )
                        )
                        for _ in range(LLM_WORKERS)
                    ]

                    # Drain sequentially: scrape -> camofox -> llm
                    await asyncio.gather(*scraper_tasks, return_exceptions=True)
                    for _ in range(CAMOFOX_WORKERS):
                        await camofox_q.put(None)
                    await asyncio.gather(*camofox_tasks, return_exceptions=True)

                    for _ in range(LLM_WORKERS):
                        await llm_q.put(None)
                    await asyncio.gather(*llm_tasks, return_exceptions=True)
                finally:
                    await browser_mgr.close()
                    await tier_cache.save()
                    await retry_tracker.save()

            if self.mode != "phase1":
                pipeline_logger.info(f"Draining Tracxn queue ({tracxn_q.qsize()} pending)...")
                await tracxn_q.join()
            for t in tracxn_workers:
                t.cancel()

            await update_q.join()
            for w in update_workers:
                w.cancel()
            await asyncio.gather(*update_workers, return_exceptions=True)
            heartbeat_task.cancel()
            stop_monitor_task.cancel()

            pipeline_logger.info(metrics.format_summary())

            # End-of-run Gap Reconciliation & Recovery Pass
            if not self.stop_requested and not os.path.exists(STOP_FILE):
                pipeline_logger.info("AUDIT: Verifying sheet completion and checking for gaps...")
                try:
                    reconciled, still_missing = await reconcile_sheet_gaps(
                        ws=ws,
                        start_row=self.start_row,
                        data_rows=data_rows,
                        csv_records=os.path.join(LOGS_DIR, 'results_backup.csv'),
                        h_map=h_map,
                        stat_col=h_map.get("r1", "H")
                    )
                    if reconciled:
                        pipeline_logger.info(f"AUDIT: Successfully reconciled {len(reconciled)} rows from backup CSV.")
                    if still_missing:
                        pipeline_logger.warning(f"AUDIT: Found {len(still_missing)} unwritten rows. Initiating recovery pass...")
                        recovery_updates = []
                        stat_col = h_map.get("r1", "H")
                        for m_idx in still_missing:
                            recovery_updates.append({
                                'range': f"{stat_col}{m_idx}",
                                'values': [["Failed: Unprocessed in run"]]
                            })
                        if recovery_updates:
                            await ws.batch_update(recovery_updates)
                            pipeline_logger.info(f"AUDIT: Marked {len(recovery_updates)} missing rows to ensure zero blank gaps.")
                    else:
                        pipeline_logger.info("AUDIT: 100% rows verified and complete in Google Sheet.")
                except Exception as audit_err:
                    pipeline_logger.error(f"AUDIT ERROR: {audit_err}")

            if os.path.exists(STOP_FILE):
                try:
                    os.remove(STOP_FILE)
                except Exception:
                    pass

    async def heartbeat_reporter(self, t_q, metrics=None, queues=None):
        """Background task updating rate limit sleep countdown, backlog, and stage metrics."""
        tick = 0
        while True:
            try:
                pause_info = tracxn_limiter.get_pause_status()
                current_data = {"current": 0, "total": 0, "success": 0, "fail": 0}
                if os.path.exists(PROGRESS_FILE):
                    try:
                        with open(PROGRESS_FILE, "r") as f:
                            current_data = json.load(f)
                    except Exception:
                        pass
                
                current_data["backlog"] = t_q.qsize() if t_q else 0
                current_data["rate_limit_paused"] = pause_info["paused"]
                current_data["sleep_remaining_sec"] = pause_info["remaining"]
                current_data["rate_limit_message"] = pause_info["message"]
                current_data["is_stopping"] = self.stop_requested or os.path.exists(STOP_FILE)
                
                tmp_file = f"{PROGRESS_FILE}.tmp.{os.getpid()}"
                with open(tmp_file, "w") as f:
                    json.dump(current_data, f)
                os.replace(tmp_file, PROGRESS_FILE)

                tick += 1
                if metrics and tick % 30 == 0:
                    pipeline_logger.info(metrics.format_summary(queues))
            except Exception:
                pass
            await asyncio.sleep(1.0)

    async def scraper_worker(self, scrape_q, camofox_q, llm_q, update_q, h_map, tier_cache, metrics, retry_tracker):
        """Stage 1a (15 workers): curl (10s) -> Scrapling (10s) -> camofox_q.
        Never blocks waiting for a Camoufox tab or LLM."""
        while True:
            if self.stop_requested or os.path.exists(STOP_FILE):
                break
            try:
                idx, row = await asyncio.wait_for(scrape_q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if scrape_q.empty():
                    break
                continue

            domain = row[h_map["domain"]] if row and "domain" in h_map and len(row) > h_map["domain"] else "Unknown"
            t0 = time.time()
            try:
                date_str = datetime.now().strftime("%d-%b-%Y")
                await update_q.put({'range': f"A{idx}", 'values': [[date_str]]})

                # Fast paths: Manual Col R or Supabase Tech Crawler (Col S)
                raw_data = row[17] if len(row) > 17 else ""
                if raw_data.strip():
                    metrics.record("scrape", time.time() - t0, failed=False)
                    await llm_q.put((idx, row, {"status": "ok", "body": raw_data.strip(), "scraper_used": "Manual"}))
                    continue

                scraper_idx = h_map.get("scraper_idx", 18)
                raw_scraper_type = row[scraper_idx].strip() if len(row) > scraper_idx else ""
                use_tc = is_tc_scraper_mode(raw_scraper_type)
                if use_tc:
                    supabase_content = await fetch_scraped_content(domain)
                    if supabase_content and len(supabase_content) >= 100:
                        metrics.record("scrape", time.time() - t0, failed=False)
                        await llm_q.put((idx, row, {"status": "ok", "body": supabase_content, "scraper_used": "Tech Crawler"}))
                        continue

                # Staged curl -> Scrapling (non-blocking w.r.t. Camoufox)
                scrape_res = await fetch_curl_then_scrapling(domain, tier_cache)
                elapsed = time.time() - t0

                if scrape_res["status"] == "ok":
                    metrics.record("scrape", elapsed, failed=False)
                    await llm_q.put((idx, row, {"status": "ok", "body": scrape_res["body"], "scraper_used": "BU"}))
                elif scrape_res["status"] == "needs_camoufox":
                    metrics.record("scrape", elapsed, failed=False)
                    await camofox_q.put((idx, row, "BU"))
                else:
                    reason = scrape_res.get("reason", "Unable To Scrap")
                    metrics.record("scrape", elapsed, failed=True)
                    pipeline_logger.error(f"[SCRAPE] FAILED: {domain} | {reason}")
                    await retry_tracker.add(idx, domain, "scrape", reason)
                    await llm_q.put((idx, row, {"status": "error", "reason": reason, "scraper_used": "BU"}))
            except Exception as e:
                metrics.record("scrape", time.time() - t0, failed=True)
                pipeline_logger.error(f"[SCRAPE] WORKER ERROR for {domain}: {e}")
                await retry_tracker.add(idx, domain, "scrape", str(e))
                await llm_q.put((idx, row, {"status": "error", "reason": f"Scrape Error: {str(e)[:80]}", "scraper_used": "BU"}))
            finally:
                scrape_q.task_done()

    async def camofox_worker(self, camofox_q, llm_q, update_q, browser_mgr, h_map, tier_cache, metrics, retry_tracker):
        """Stage 1b (3 dedicated workers, 1 tab each, no semaphore):
        Hard 15s timeout starting when navigation begins; blocks images/CSS/fonts/video."""
        while True:
            try:
                item = await asyncio.wait_for(camofox_q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if self.stop_requested or os.path.exists(STOP_FILE):
                    break
                continue

            if item is None:
                camofox_q.task_done()
                break

            idx, row, scraper_used = item
            domain = row[h_map["domain"]] if row and "domain" in h_map and len(row) > h_map["domain"] else "Unknown"
            t0 = time.time()
            try:
                res = await fetch_camoufox_tab(browser_mgr, domain, tier_cache, timeout_sec=15.0)
                elapsed = time.time() - t0
                if res["status"] == "ok":
                    metrics.record("camoufox", elapsed, failed=False)
                    await llm_q.put((idx, row, {"status": "ok", "body": res["body"], "scraper_used": scraper_used}))
                else:
                    reason = res.get("reason", "Unable To Scrap")
                    metrics.record("camoufox", elapsed, failed=True)
                    pipeline_logger.error(f"[CAMOFOX] FAILED: {domain} | {reason}")
                    await retry_tracker.add(idx, domain, "camoufox", reason)
                    await llm_q.put((idx, row, {"status": "error", "reason": reason, "scraper_used": scraper_used}))
            except Exception as e:
                metrics.record("camoufox", time.time() - t0, failed=True)
                pipeline_logger.error(f"[CAMOFOX] WORKER ERROR for {domain}: {e}")
                await retry_tracker.add(idx, domain, "camoufox", str(e))
                await llm_q.put((idx, row, {"status": "error", "reason": f"Camoufox Error: {str(e)[:80]}", "scraper_used": scraper_used}))
            finally:
                camofox_q.task_done()

    async def llm_worker(self, llm_q, r_q, t_q, session, f_ids, h_map, nim_key_manager, metrics, retry_tracker):
        """Stage 1c (8 workers):
        Calls NVIDIA NIM (25s timeout, 1 in-flight per key, retry once on different key)
        with Gemini fallback, deletes body text immediately, and pushes to update_q/tracxn_q."""
        while True:
            try:
                item = await asyncio.wait_for(llm_q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if self.stop_requested or os.path.exists(STOP_FILE):
                    break
                continue

            if item is None:
                llm_q.task_done()
                break

            idx, row, scrape_res = item
            domain = row[h_map["domain"]] if row and "domain" in h_map and len(row) > h_map["domain"] else "Unknown"
            t0 = time.time()
            try:
                if scrape_res.get("status") == "error":
                    res = {
                        "type": "error",
                        "reason": scrape_res.get("reason", "Unable To Scrap"),
                        "scraper_used": scrape_res.get("scraper_used", "BU")
                    }
                else:
                    body = scrape_res.get("body", "")
                    scraper_used = scrape_res.get("scraper_used", "BU")
                    res = await call_llm_stage1(
                        session=session,
                        domain=domain,
                        body=body,
                        row=row,
                        f_ids=f_ids,
                        h_map=h_map,
                        scraper_used=scraper_used,
                        nim_key_manager=nim_key_manager,
                    )
                    del body
                    del scrape_res
                    failed = res.get("type") != "success"
                    metrics.record("llm", time.time() - t0, failed=failed)
                    if failed:
                        await retry_tracker.add(idx, domain, "llm", res.get("reason", "LLM failed"))

                await self._handle_processed_result(idx, row, res, r_q, t_q, f_ids, h_map)
            except Exception as e:
                metrics.record("llm", time.time() - t0, failed=True)
                pipeline_logger.error(f"[LLM] WORKER ERROR for {domain}: {e}")
                await retry_tracker.add(idx, domain, "llm", str(e))
                stat_col = h_map.get("r1", "H")
                await r_q.put({'range': f"{stat_col}{idx}", 'values': [[f"Fatal Error: {str(e)[:50]}"]]})
                await r_q.put({'type': 'progress', 'is_success': False})
            finally:
                llm_q.task_done()
                trim_memory()

    async def _handle_processed_result(self, idx, row, res, r_q, t_q, f_ids, h_map):
        domain = row[h_map["domain"]]
        if "tokens" in res:
            is_success = res.get("type") == "success"
            await r_q.put({
                'type': 'tokens',
                'in': res["tokens"]["in"],
                'out': res["tokens"]["out"],
                'think': res["tokens"].get("think", 0),
                'rows': res.get("llm_rows", 0) if is_success else 0,
                'calls': res.get("llm_calls", 0) if is_success else 0
            })

        if res["type"] == "success":
            if self.mode != "phase2":
                await r_q.put({'range': f"H{idx}:J{idx}", 'values': [[f"Yes: {res.get('body_len', 0)}", res["sd"], res["ld"]]]})
                await r_q.put({'range': f"O{idx}:Q{idx}", 'values': [[res["tokens"]["in"], res["tokens"]["out"], res["tokens"].get("think", 0)]]})
                if self.mode in ("phase1", "full"):
                    funnel_name = res.get("funnel_name") or ""
                    feed = funnel_name.split(" : ")[1] if " : " in funnel_name else funnel_name
                    feed_id = f_ids.get(feed, "")
                    res["feed_id"] = feed_id
                    await r_q.put({'range': f"K{idx}", 'values': [[feed_id]]})

                scraper_used = res.get("scraper_used", "BU")
                await r_q.put({'range': f"S{idx}", 'values': [[scraper_used]]})
                if scraper_used == "Tech Crawler" and res.get("raw_data"):
                    await r_q.put({'range': f"R{idx}", 'values': [[res.get("raw_data")[:40000]]]})

        is_success = res["type"] == "success"
        is_full_success = is_success and res.get("feedcheck") == "Yes" and res.get("bm_id")

        if self.mode != "phase2":
            if not is_success:
                reason = res.get('reason', 'Failed')
                _known_reasons = (
                    "Low Content", "Low content", "Parked",
                    "Unable To Scrap",
                )
                _is_known = (
                    reason.startswith("LLM failed")
                    or reason.startswith("Missing")
                    or reason in _known_reasons
                )
                if not _is_known:
                    pipeline_logger.error(
                        f"PIPELINE FAILED (original reason → Unable To Scrap): {domain} | original='{reason}'"
                    )
                    reason = "Unable To Scrap"
                pipeline_logger.error(f"PIPELINE FAILED: {domain} | {reason}")
                await r_q.put({'range': f"H{idx}", 'values': [[reason[:1000]]]})

                scraper_used = res.get("scraper_used", "BU")
                await r_q.put({'range': f"S{idx}", 'values': [[scraper_used]]})

        if self.mode != "phase1":
            res.pop("raw_data", None)
            await t_q.put({
                'idx': idx,
                'row': row,
                'res': res,
                'is_success': is_success,
                'is_full_success': is_full_success,
                'h_map': h_map,
                'f_ids': f_ids
            })
        else:
            await r_q.put({'type': 'progress', 'is_success': is_success})

    async def domain_worker(self, w_q, r_q, t_q, browser, session, prompts, f_ids, h_map, nim_key_manager, nim_semaphore=None):
        monitor = SystemHealthMonitor()
        import random
        await asyncio.sleep(random.uniform(1.0, 5.0))
        while True:
            if self.stop_requested or os.path.exists(STOP_FILE):
                pipeline_logger.info("STOP INITIATED: Domain worker halting Stage 1.")
                break
            try:
                idx, row = await asyncio.wait_for(w_q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if w_q.empty():
                    break
                continue

            domain = row[h_map["domain"]] if row and "domain" in h_map and len(row) > h_map["domain"] else "Unknown"
            try:
                await monitor.wait_for_resources(logger=pipeline_logger, timeout=300, fast_fail_ram=True)
                domain = row[h_map["domain"]]
                date_str = datetime.now().strftime("%d-%b-%Y")
                await r_q.put({'range': f"A{idx}", 'values': [[date_str]]})
                if self.mode == "phase2":
                    sd, ld, dp_id, funnel_id = row[h_map["sd"]], row[h_map["ld"]], row[h_map["dp_id"]], row[h_map["funnel_id"]]
                    scrap_stat = row[7] if len(row) > 7 else ""
                    if not (sd and ld and dp_id and funnel_id and scrap_stat.startswith("Yes")):
                        existing_reason = scrap_stat.strip()
                        if existing_reason and not existing_reason.startswith("Yes"):
                            res = {"type": "failed", "reason": existing_reason}
                        else:
                            res = {"type": "failed", "reason": "Missing Phase 1 inputs"}
                    else:
                        res = {
                            "type": "success", "sd": sd, "ld": ld, "dp_id": dp_id, "funnel_id": funnel_id,
                            "funnel_name": row[h_map["funnel_name"]] if len(row) > h_map["funnel_name"] else "", 
                            "company_name": row[h_map["company_name"]] if len(row) > h_map["company_name"] else "",
                            "feed_id": row[h_map["feed_id"]] if len(row) > h_map["feed_id"] else "",
                            "tags": [t.strip() for t in row[h_map["tags"]].split(",")] if row[h_map["tags"]] else [],
                            "tokens": {"in":0, "out":0, "think":0}, "body_len": int(scrap_stat.split(":")[-1]) if ":" in scrap_stat else 0
                        }
                else:
                    try:
                        res = await asyncio.wait_for(
                            process_domain_stage1(browser, session, row, prompts, f_ids, h_map, nim_key_manager, nim_semaphore),
                            timeout=1200.0
                        )
                    except asyncio.TimeoutError:
                        pipeline_logger.error(f"DOMAIN TIMEOUT: {domain} exceeded 1200s total budget")
                        res = {"type": "error", "reason": "LLM failed - timeout", "scraper_used": "BU"}
                
                if "tokens" in res:
                    is_success = res.get("type") == "success"
                    await r_q.put({'type': 'tokens', 'in': res["tokens"]["in"], 'out': res["tokens"]["out"], 'think': res["tokens"].get("think", 0), 'rows': res.get("llm_rows", 0) if is_success else 0, 'calls': res.get("llm_calls", 0) if is_success else 0})
                
                if res["type"] == "success":
                    if self.mode != "phase2":
                        await r_q.put({'range': f"H{idx}:J{idx}", 'values': [[f"Yes: {res.get('body_len', 0)}", res["sd"], res["ld"]]]})
                        await r_q.put({'range': f"O{idx}:Q{idx}", 'values': [[res["tokens"]["in"], res["tokens"]["out"], res["tokens"].get("think", 0)]]})
                        if self.mode in ("phase1", "full"):
                            funnel_name = res.get("funnel_name") or ""
                            feed = funnel_name.split(" : ")[1] if " : " in funnel_name else funnel_name
                            feed_id = f_ids.get(feed, "")
                            res["feed_id"] = feed_id
                            await r_q.put({'range': f"K{idx}", 'values': [[feed_id]]})
                        
                        scraper_used = res.get("scraper_used", "BU")
                        await r_q.put({'range': f"S{idx}", 'values': [[scraper_used]]})
                        if scraper_used == "Tech Crawler" and res.get("raw_data"):
                            await r_q.put({'range': f"R{idx}", 'values': [[res.get("raw_data")[:40000]]]})

                is_success = res["type"] == "success"
                is_full_success = is_success and res.get("feedcheck") == "Yes" and res.get("bm_id")

                if self.mode != "phase2":
                    if not is_success:
                        reason = res.get('reason', 'Failed')
                        # Preserve any reason that carries meaningful diagnostic info.
                        # Only collapse truly generic/unknown reasons to "Unable To Scrap".
                        _known_reasons = (
                            "Low Content", "Low content", "Parked",
                            "Unable To Scrap",  # already set by caller
                        )
                        _is_known = (
                            reason.startswith("LLM failed")
                            or reason.startswith("Missing")
                            or reason in _known_reasons
                        )
                        if not _is_known:
                            # Log the original reason before collapsing so it's visible in logs
                            pipeline_logger.error(
                                f"PIPELINE FAILED (original reason → Unable To Scrap): {domain} | original='{reason}'"
                            )
                            reason = "Unable To Scrap"
                        pipeline_logger.error(f"PIPELINE FAILED: {domain} | {reason}")
                        await r_q.put({'range': f"H{idx}", 'values': [[reason[:1000]]]})
                        
                        scraper_used = res.get("scraper_used", "BU")
                        await r_q.put({'range': f"S{idx}", 'values': [[scraper_used]]})

                if self.mode != "phase1":
                    # Memory optimization: release large raw scraped HTML/text before passing to Tracxn queue
                    res.pop("raw_data", None)
                    await t_q.put({
                        'idx': idx,
                        'row': row,
                        'res': res,
                        'is_success': is_success,
                        'is_full_success': is_full_success,
                        'h_map': h_map,
                        'f_ids': f_ids
                    })
                else:
                    await r_q.put({'type': 'progress', 'is_success': is_success})
            except Exception as e:
                if "Resource saturation" in str(e):
                    import gc, random
                    gc.collect()
                    backoff = random.uniform(6.0, 12.0)
                    pipeline_logger.warning(f"Re-queuing row {idx} due to Resource Saturation. Backing off {backoff:.1f}s...")
                    await w_q.put((idx, row))
                    await asyncio.sleep(backoff)
                else:
                    pipeline_logger.error(f"FATAL WORKER ERROR for {row[h_map['domain']] if row else 'Unknown'}: {e}")
                    if self.mode != "phase2":
                        stat_col = h_map.get("r1", "H")
                        await r_q.put({'range': f"{stat_col}{idx}", 'values': [[f"Fatal Error: {str(e)[:50]}"]]})
                    await r_q.put({'type': 'progress', 'is_success': False})
            finally:
                w_q.task_done()
                trim_memory()

    async def tracxn_worker(self, t_q, r_q, session):
        """Asynchronous worker dedicated to Tracxn API updates.
        Pulls from t_q, processes updates, and handles rate limit cooldowns
        without blocking web scraping or LLM operations."""
        while True:
            item = await t_q.get()
            try:
                idx = item['idx']
                row = item['row']
                res = item['res']
                is_success = item['is_success']
                is_full_success = item['is_full_success']
                h_map = item['h_map']
                f_ids = item['f_ids']
                domain = row[h_map["domain"]]

                pipeline_logger.debug(f"PIPELINE: Updating Tracxn for {domain}")
                dp_id = row[h_map["dp_id"]]
                funnel_id = row[h_map["funnel_id"]]
                
                ht_val_init = res.get("hashtags")
                if ht_val_init is None:
                    initial_hashtags = [t.strip() for t in row[h_map["tags"]].split(",")] if row and "tags" in h_map and len(row) > h_map["tags"] and row[h_map["tags"]] else []
                elif isinstance(ht_val_init, str):
                    initial_hashtags = [t.strip() for t in ht_val_init.split(",") if t.strip()]
                else:
                    initial_hashtags = list(ht_val_init)
                
                has_incorrect_pred_tag = any(h.lower() == "bu_llm_sr_incorrectprediction" for h in initial_hashtags)

                async def update_dp():
                    feed_id = res.get("feed_id") or (row[h_map["feed_id"]] if len(row) > h_map["feed_id"] else "")
                    sd = res.get("sd") if is_success else None
                    ld = res.get("ld") if is_success else None
                    if sd and ld and sd != "NO_DATA" and sd != "PARKED_LLM":
                        hashtags = list(initial_hashtags)
                        tags = hashtags + ["bu_llm_typec_autopublish", "bu_llm_sd_ld"]
                        
                        if feed_id:
                            tags = [h for h in tags if h.lower() != "bu_llm_sr_incorrectprediction"]
                        else:
                            if "bu_llm_sr_incorrectprediction" not in tags:
                                tags.append("bu_llm_sr_incorrectprediction")
                                
                        res["hashtags"] = tags
                        payload = {"id": dp_id, "description": {"value": ld}, "shortDescription": {"value": sd}, "keywords": {"value": {"HASHTAGS": tags}}, "publishingDepth": {"value": "Pub 2 - Partial"}}
                        
                        company_name = res.get("company_name", "").strip()
                        # if company_name:
                        #     payload["companyName"] = {"value": company_name}
                            
                        # try:
                        #     eh_status, eh_res = await call_tracxn_api(
                        #         session, 
                        #         f"https://platform.tracxn.com/data/edithistory/edits/DOMAIN_PROFILE/{dp_id}", 
                        #         tracxn_limiter, method="get", headers=HEADERS
                        #     )
                        #     if eh_status == 200 and isinstance(eh_res, list):
                        #         for item_eh in eh_res:
                        #             a_name = item_eh.get("attributeName")
                        #             if a_name in ("foundedYear", "companyLocation") and item_eh.get("createdBy") == "publish.edits@tracxn.com":
                        #                 payload[a_name] = {"value": None}
                        #                 pipeline_logger.info(f"BOT CLEANUP: Clearing {a_name} for {domain}")
                        # except Exception as eh_err:
                        #     pipeline_logger.error(f"Failed to fetch edit history for {domain}: {eh_err}")
                            
                        return await call_tracxn_api(session, "https://platform.tracxn.com/data/entities/2.0/domain-profile", tracxn_limiter, method="put", json_data=payload, headers=HEADERS)
                    else:
                        hashtags = list(initial_hashtags)
                        fail_reason = res.get('reason', 'Failed') if not is_success else ''

                        if fail_reason.startswith("Missing"):
                            if "bu_llm_sr_incorrectprediction" not in hashtags:
                                hashtags.append("bu_llm_sr_incorrectprediction")
                        else:
                            if "bu_llm_sr_lowwebscrap" not in hashtags:
                                hashtags.append("bu_llm_sr_lowwebscrap")

                        res["hashtags"] = hashtags

                        payload = {
                            "id": dp_id, 
                            "keywords": {"value": {"HASHTAGS": hashtags}}
                        }
                        return await call_tracxn_api(session, "https://platform.tracxn.com/data/entities/2.0/domain-profile", tracxn_limiter, method="put", json_data=payload, headers=HEADERS)
                    
                async def update_bm():
                    feed_id = res.get("feed_id") or (row[h_map["feed_id"]] if len(row) > h_map["feed_id"] else "")
                    if feed_id:
                        return await call_tracxn_api(session, "https://platform.tracxn.com/data/entities/3.0/w/theme-company-association", tracxn_limiter, method="put", json_data={"object": {"themeId": feed_id, "status": "PUBLISHED", "companyId": dp_id}, "opType": "Update"}, headers=HEADERS)
                    return 200, None
                    
                async def update_funnel(feed_status):
                    feed_id = res.get("feed_id") or (row[h_map["feed_id"]] if len(row) > h_map["feed_id"] else "")
                    is_full_success_typec = bool(feed_id and is_success)
                    
                    As, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/force-assign", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "sourceDetails": {"source": "Write API"}, "comment": "This is done by Write API"}, headers=HEADERS)
                    if As not in (200, 201):
                        return "Assign Failed"
                        
                    if is_full_success_typec:
                        f_id_to_move = "5dc5863a2799a51cc0ff30e2"
                        if feed_status != 422:
                            await update_manual_curation_date(session, dp_id, tracxn_limiter, HEADERS)
                        ms, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/move", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "movedTo": [f_id_to_move], "sourceDetails": {"source": "Write API"}}, headers=HEADERS)
                        return ms
                    else:
                        Snooz_noweb, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/snooze", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "snoozeMethod": {"type": "period", "value": "180"}, "sourceDetails": {"source": "Write API"}, "comment": "This is done by Write API"}, headers=HEADERS)
                        if Snooz_noweb in (200, 201):
                            return "Snoozed"
                        else:
                            return "Snooze Failed"

                    
                (s1, _), (s_f, _) = await asyncio.gather(update_dp(), update_bm())
                ms = await update_funnel(s_f)
                
                feed_id_check = res.get("feed_id") or (row[h_map["feed_id"]] if len(row) > h_map["feed_id"] else "")
                is_full_success_check = bool(feed_id_check and is_success)
                if not is_success:
                    fail_reason = res.get('reason', 'Failed')
                elif not is_full_success_check:
                    fail_reason = "Missing BM match"
                else:
                    fail_reason = ""
                    
                if not is_success:
                    pipeline_logger.info(f"TEST LOG [{domain}]: is_success={is_success} | is_full_success={is_full_success_check} | fail_reason='{fail_reason}' | has_incorrect_pred_tag={has_incorrect_pred_tag} | funnel_status={ms}")
                else:
                    pipeline_logger.debug(f"TEST LOG [{domain}]: is_success={is_success} | is_full_success={is_full_success_check} | funnel_status={ms}")
                
                if is_success:
                    not_updated_text = "NotUpdated"
                elif fail_reason in ("Low Content", "Low content"):
                    not_updated_text = "Low Content"
                elif fail_reason == "Parked":
                    not_updated_text = "Parked"
                elif fail_reason.startswith("Missing"):
                    not_updated_text = "Irrelevant"
                elif fail_reason.startswith("LLM failed") or fail_reason == "Unable To Scrap":
                    not_updated_text = "NotUpdated"
                else:
                    not_updated_text = "Irrelevant"
                
                sd = res.get("sd") if is_success else None
                ld = res.get("ld") if is_success else None
                if sd and ld and sd != "NO_DATA" and sd != "PARKED_LLM":
                    sdld = "Done" if s1 in (200, 201) else ("Duplicate/Already Moved" if s1 == 422 else ("Funnel State Conflicts" if s1 == 400 else f"Err {s1}"))
                else:
                    sdld = not_updated_text
                    
                feed_id = res.get("feed_id") or (row[h_map["feed_id"]] if len(row) > h_map["feed_id"] else "")
                if feed_id:
                    f_stat = "Done" if s_f in (200, 201) else ("Duplicate/Already Moved" if s_f == 422 else ("Funnel State Conflicts" if s_f == 400 else str(s_f)))
                    fun = "Done" if ms in (200, 201) else ("Assign Failed" if ms == "Assign Failed" else ("Funnel State Conflicts" if ms == 400 else "Err"))
                else:
                    f_stat = "NoWebScrap"
                    if ms in (200, 201):
                        fun = "Sent discovery"
                    elif ms == "Snoozed":
                        fun = "Snoozed"
                    elif ms == "Snooze Failed":
                        fun = "Snooze Failed"
                    else:
                        fun = "Assign Failed" if ms == "Assign Failed" else ("Funnel State Conflicts" if ms == 400 else "Err")
                
                await r_q.put({'range': f"K{idx}:N{idx}", 'values': [[feed_id, sdld, f_stat, fun]]})
                await r_q.put({'type': 'progress', 'is_success': is_success})
            except Exception as e:
                d_idx = h_map.get('domain', 0) if isinstance(h_map, dict) else 0
                row_data = item.get('row')
                err_domain = row_data[d_idx] if isinstance(row_data, list) and len(row_data) > d_idx else 'unknown'
                pipeline_logger.error(f"TRACXN WORKER ERROR for {err_domain}: {e}")
                if 'idx' in item:
                    await r_q.put({'range': f"K{item['idx']}:N{item['idx']}", 'values': [["", "Err Tracxn", "Err Tracxn", "Err Tracxn"]]})
                await r_q.put({'type': 'progress', 'is_success': False})
            finally:
                t_q.task_done()
                trim_memory()

    async def sheet_writer(self, r_q, ws, total, gc, pipeline_name, t_q=None, shared_state=None, state_lock=None, metrics=None):
        """Update Worker (2 workers):
        Collects up to 10 items or waits 3s, then sends one batched Sheets write (15s timeout)."""
        if shared_state is None:
            shared_state = {
                "processed_indices": set(),
                "success": 0,
                "fail": 0,
                "batch_in": 0,
                "batch_out": 0,
                "batch_think": 0,
                "batch_rows": 0,
                "batch_calls": 0,
                "tracking_ws": None,
            }
        if state_lock is None:
            state_lock = asyncio.Lock()

        updates = []
        last_flush = time.time()

        async def _get_tracking_ws():
            if shared_state["tracking_ws"] is None:
                t_sheet = await gc.open_by_key(CONFIG["TRACKING_SHEET_ID"])
                shared_state["tracking_ws"] = await t_sheet.worksheet(pipeline_name)
            return shared_state["tracking_ws"]

        import csv
        csv_path = os.path.join(LOGS_DIR, 'results_backup.csv')

        def _ensure_csv_header():
            if not os.path.exists(csv_path):
                with open(csv_path, 'a', newline='', encoding='utf-8') as f:
                    csv.writer(f).writerow(["Range", "Value1", "Value2", "Value3", "Value4", "Value5", "Value6", "Value7", "Value8"])

        await asyncio.to_thread(_ensure_csv_header)

        async def _flush_to_sheets():
            nonlocal updates, last_flush
            if not updates:
                return

            t_flush = time.time()
            flush_failed = False
            system_logger.info(f"SHEET WRITER FLUSHING. Updates: {len(updates)}, Time since flush: {time.time() - last_flush:.1f}s")
            try:
                def get_row_num(u):
                    m = re.search(r'\d+', u.get('range', ''))
                    return int(m.group(0)) if m else 0

                def clean_range(r):
                    return r.split("!")[-1]

                def sanitize_val(v):
                    if isinstance(v, str) and len(v) > 45000:
                        return v[:45000]
                    return v

                latest_updates = {}
                for u in updates:
                    latest_updates[u['range']] = u
                updates_to_send = list(latest_updates.values())
                updates_to_send.sort(key=get_row_num)

                for attempt in range(5):
                    try:
                        clean_payload = [
                            {
                                'range': clean_range(u['range']),
                                'values': [[sanitize_val(val) for val in row] for row in u.get('values', [[]])]
                            }
                            for u in updates_to_send
                        ]
                        await asyncio.wait_for(ws.batch_update(clean_payload, value_input_option='USER_ENTERED'), timeout=15.0)
                        system_logger.info(f"SHEET WRITER FLUSH SUCCESSFUL for {len(updates_to_send)} ranges.")
                        break
                    except Exception as e:
                        if attempt == 3:
                            pipeline_logger.warning(f"Batch flush failed on attempt {attempt+1}: {e}. Falling back to chunked updates...")
                            try:
                                chunk_size = 5
                                for ci in range(0, len(updates_to_send), chunk_size):
                                    sub_chunk = updates_to_send[ci:ci + chunk_size]
                                    sub_payload = [
                                        {
                                            'range': clean_range(u['range']),
                                            'values': [[sanitize_val(val) for val in row] for row in u.get('values', [[]])]
                                        }
                                        for u in sub_chunk
                                    ]
                                    try:
                                        await asyncio.wait_for(ws.batch_update(sub_payload, value_input_option='USER_ENTERED'), timeout=15.0)
                                    except Exception as sub_e:
                                        pipeline_logger.error(f"Chunk failed ({[u['range'] for u in sub_chunk]}): {sub_e}")
                                system_logger.info("SHEET WRITER CHUNKED FLUSH COMPLETED.")
                                break
                            except Exception as chunk_err:
                                pipeline_logger.error(f"Chunked fallback error: {chunk_err}")
                        if attempt == 4:
                            flush_failed = True
                            pipeline_logger.critical(f"FATAL: All 5 flush attempts failed. Data saved to CSV backup: {e}")
                            raise e
                        sleep_time = (attempt + 1) * 3
                        pipeline_logger.warning(f"Flush attempt {attempt+1} failed: {e}. Retrying in {sleep_time}s...")
                        await asyncio.sleep(sleep_time)

                async with state_lock:
                    for u in updates_to_send:
                        match = re.search(r'\d+', u['range'])
                        if match:
                            shared_state["processed_indices"].add(int(match.group()))

                    b_in = shared_state["batch_in"]
                    b_out = shared_state["batch_out"]
                    b_think = shared_state["batch_think"]
                    b_rows = shared_state["batch_rows"]
                    b_calls = shared_state["batch_calls"]
                    if b_in or b_out or b_calls:
                        shared_state["batch_in"] = 0
                        shared_state["batch_out"] = 0
                        shared_state["batch_think"] = 0
                        shared_state["batch_rows"] = 0
                        shared_state["batch_calls"] = 0
                    else:
                        b_in = b_out = b_think = b_rows = b_calls = 0

                if b_in or b_out or b_calls:
                    async def _update_tracking(b_in, b_out, b_think, b_rows, b_calls):
                        try:
                            try:
                                t_ws = await _get_tracking_ws()
                                vals = await asyncio.wait_for(t_ws.batch_get(["B2", "B3", "B4", "B5", "B6"]), timeout=15.0)
                            except Exception:
                                shared_state["tracking_ws"] = None
                                t_ws = await _get_tracking_ws()
                                vals = await asyncio.wait_for(t_ws.batch_get(["B2", "B3", "B4", "B5", "B6"]), timeout=15.0)
                            curr_in = int(vals[0][0][0]) if vals and vals[0] and vals[0][0] else 0
                            curr_out = int(vals[1][0][0]) if len(vals) > 1 and vals[1] and vals[1][0] else 0
                            curr_think = int(vals[2][0][0]) if len(vals) > 2 and vals[2] and vals[2][0] else 0
                            curr_rows = int(vals[3][0][0]) if len(vals) > 3 and vals[3] and vals[3][0] else 0
                            curr_calls = int(vals[4][0][0]) if len(vals) > 4 and vals[4] and vals[4][0] else 0
                            await asyncio.wait_for(t_ws.batch_update([
                                {'range': 'B2', 'values': [[curr_in + b_in]]},
                                {'range': 'B3', 'values': [[curr_out + b_out]]},
                                {'range': 'B4', 'values': [[curr_think + b_think]]},
                                {'range': 'B5', 'values': [[curr_rows + b_rows]]},
                                {'range': 'B6', 'values': [[curr_calls + b_calls]]}
                            ], value_input_option='USER_ENTERED'), timeout=15.0)
                        except Exception as e:
                            pipeline_logger.error(f"TRACKING SHEET ERR: {e}")

                    asyncio.create_task(_update_tracking(b_in, b_out, b_think, b_rows, b_calls))
            except Exception as e:
                flush_failed = True
                pipeline_logger.error(f"SHEET WRITER ERR: {e}")
            finally:
                if metrics:
                    metrics.record("update", time.time() - t_flush, failed=flush_failed)
                for _ in updates:
                    r_q.task_done()
                updates = []
                last_flush = time.time()
                trim_memory()
                async with state_lock:
                    s_cnt = shared_state["success"]
                    f_cnt = shared_state["fail"]
                current_completed = s_cnt + f_cnt
                self.report_progress(current_completed, total, s_cnt, f_cnt, backlog=(t_q.qsize() if t_q else 0))
                pipeline_logger.info(f"PROGRESS: {current_completed}/{total} | Success: {s_cnt} | Fail: {f_cnt}")

        def _append_csv(rows_to_write):
            with open(csv_path, 'a', newline='', encoding='utf-8') as f:
                csv.writer(f).writerows(rows_to_write)

        try:
            while True:
                try:
                    item = await asyncio.wait_for(r_q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                else:
                    items_to_process = [item]
                    while not r_q.empty() and len(items_to_process) < 25:
                        items_to_process.append(r_q.get_nowait())

                    csv_rows = []
                    async with state_lock:
                        for i in items_to_process:
                            if isinstance(i, dict):
                                if i.get('type') == 'progress':
                                    if i.get('is_success'):
                                        shared_state["success"] += 1
                                    else:
                                        shared_state["fail"] += 1
                                    r_q.task_done()
                                elif i.get('type') == 'tokens':
                                    shared_state["batch_in"] += i.get('in', 0)
                                    shared_state["batch_out"] += i.get('out', 0)
                                    shared_state["batch_think"] += i.get('think', 0)
                                    shared_state["batch_rows"] += i.get('rows', 0)
                                    shared_state["batch_calls"] += i.get('calls', 0)
                                    r_q.task_done()
                                else:
                                    updates.append(i)
                                    vals = i.get('values', [[]])[0]
                                    csv_rows.append([i.get('range', '')] + [str(v)[:1000] for v in vals])

                    if csv_rows:
                        try:
                            await asyncio.to_thread(_append_csv, csv_rows)
                        except Exception as e:
                            pipeline_logger.error(f"CSV BACKUP ERR: {e}")

                time_since_flush = time.time() - last_flush
                async with state_lock:
                    completed_now = shared_state["success"] + shared_state["fail"]
                if updates and (len(updates) >= 25 or time_since_flush >= 3.0 or completed_now == total or self.stop_requested or r_q.empty()):
                    await _flush_to_sheets()
                else:
                    self.report_progress(completed_now, total, shared_state["success"], shared_state["fail"], backlog=(t_q.qsize() if t_q else 0))
        except asyncio.CancelledError:
            pipeline_logger.info("Sheet writer cancelled, flushing remaining updates...")
            if updates:
                await _flush_to_sheets()
            raise

    def report_progress(self, curr, total, s, f, backlog=0):
        try:
            pause_info = tracxn_limiter.get_pause_status()
            data = {
                "current": curr,
                "total": total,
                "success": s,
                "fail": f,
                "backlog": backlog,
                "rate_limit_paused": pause_info["paused"],
                "sleep_remaining_sec": pause_info["remaining"],
                "rate_limit_message": pause_info["message"],
                "is_stopping": self.stop_requested or os.path.exists(STOP_FILE)
            }
            tmp_file = f"{PROGRESS_FILE}.tmp.{os.getpid()}"
            with open(tmp_file, "w") as file:
                json.dump(data, file)
            os.replace(tmp_file, PROGRESS_FILE)
        except: pass

async def main():
    try:
        import sys
        row = int(sys.argv[1]) if len(sys.argv) > 1 else 3
        mode = sys.argv[2] if len(sys.argv) > 2 else "full"
        
        # Check for sheet_id and no-format
        sheet_id = None
        if "--sheet_id" in sys.argv:
            idx = sys.argv.index("--sheet_id")
            if idx + 1 < len(sys.argv):
                sheet_id = sys.argv[idx + 1]
        
        apply_formatting = True
        if "--no-format" in sys.argv:
            apply_formatting = False
            
        pipeline = TypeCPipeline(row, mode)
        if sheet_id:
            pipeline.config["SHEET_ID"] = sheet_id
        pipeline.apply_formatting = apply_formatting
        await pipeline.run()
    except Exception as e:
        import traceback
        pipeline_logger.critical(f"FATAL PIPELINE CRASH: {e}\n{traceback.format_exc()}")
        sys.exit(1)

if __name__ == "__main__": asyncio.run(main())
