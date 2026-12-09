import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import aiohttp
from camoufox.async_api import AsyncCamoufox
from browserforge.fingerprints import Screen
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
from gspread_formatting import set_frozen
from typing import Dict, List, Set, Tuple, Optional, Union, Any
from urllib.parse import urlparse
from dotenv import load_dotenv

from sr_common.config import settings
from sr_common.utils import (
    call_tracxn_api, extract_descriptions, 
    get_dynamic_max_workers, SystemHealthMonitor, 
    clean_html, is_parked_domain,
    update_manual_curation_date, is_tc_scraper_mode, col_to_index,
    reconcile_sheet_gaps, get_optimized_tcp_connector, trim_memory
)
from sr_common.nim_client import NIMKeyManager, call_nvidia_nim_api
from TypeC.prompt_typec import PROMPT_TYPE_C_TEMPLATE
from sr_common.clients import RateLimiter, MultiTierRateLimiter, GoogleSheetsClient
from sr_common.fetcher import StealthFetcher, BrowserManager
from sr_common.supabase_client import fetch_scraped_content
from sr_common.stealth import get_browser_profile

_DYNAMIC_WORKERS = get_dynamic_max_workers()

# Configuration
CONFIG = {
    "SHEET_ID": settings.TYPEB_SHEET_ID,
    "MASTER_SHEET_ID": settings.MASTER_SHEET_ID,
    "PROMPTS_SHEET_ID": settings.PROMPTS_SHEET_ID,
    "FEED_OWNER_SHEET_ID": settings.FEED_OWNER_SHEET_ID,
    "FEED_DEF_SHEET_ID_1": settings.FEED_DEF_SHEET_ID_1,
    "FEED_DEF_SHEET_ID_2": settings.FEED_DEF_SHEET_ID_2,
    "BM_MAPPING_SHEET_ID": "1kZpQYmsJTjNrNs3COfBPqJ9ne1rC1Lwlaw92YYMpjXo",
    "EXTRACTING_SHEET_NAME": "DB",
    "TRACKING_SHEET_ID": "1OvBOAXc_Y5aDLcK-BGCALFUZyJWLYolmFkr3tmo7mj4",
    "CREDENTIALS_FILE": os.path.join(os.path.dirname(os.path.abspath(__file__)), "TypeB.json"),
    "MAX_WORKERS": _DYNAMIC_WORKERS,
    "MAX_CONCURRENT_BROWSERS": _DYNAMIC_WORKERS,
    "NVIDIA_API_URL": settings.NVIDIA_API_URL,
    "NVIDIA_MODEL": settings.NVIDIA_MODEL,
    "NVIDIA_KEYS_SHEET_ID": settings.NVIDIA_KEYS_SHEET_ID,
    "NVIDIA_KEYS_TAB_NAME": settings.NVIDIA_KEYS_TAB_NAME,
    "MAX_PROMPT_SIZE": settings.MAX_PROMPT_SIZE,
    "BATCH_SIZE": settings.BATCH_SIZE,
    "REQUEST_TIMEOUT": settings.REQUEST_TIMEOUT,
    "MAX_RETRIES": settings.MAX_RETRIES,
    "RETRY_DELAY": settings.RETRY_DELAY
}

HEADERS = {
    "accessToken": settings.TYPEB_TRACXN_ACCESS_TOKEN,
    "Content-Type": "application/json",
    "X-Request-Source": 'rajath.upadhya@tracxn.com | Python | SR-Publishing/TypeB | SR-Publishing-Engine'
}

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

# Global fetcher instance
fetcher = StealthFetcher()

def merge_and_extract_json(input_text, sf_arr=None):
    if isinstance(input_text, list):
        afs_arr = input_text
    else:
        json_patterns = [
            r'```json\s*(\[\s*\{.*?\])\s*```',
            r'JSON:\s*(\[\s*\{.*?\])',
            r'(\[\s*\{.*?\}\s*\])',
            r'(\[\s*\{.*?\])'
        ]
        json_str = None
        for pattern in json_patterns:
            match = re.search(pattern, str(input_text), re.DOTALL)
            if match:
                json_str = match.group(1)
                break
        
        if not json_str:
            return None
            
        try:
            json_str = json_str.replace("'", '"')
            json_str = re.sub(r':\s*(YES|NO)\s*([,}])', r': "\1"\2', json_str)
            json_str = re.sub(r',\s*\]', ']', json_str)
            afs_arr = json.loads(json_str)
        except json.JSONDecodeError:
            return None

    sf_arr = sf_arr or []
    try:
        afs_dict = {item['id']: item['value'] for item in afs_arr if 'id' in item}
        sf_dict = {item['id']: item['value'] for item in sf_arr if 'id' in item}
        merged_dict = {**afs_dict, **sf_dict}
        return [{'id': k, 'value': v} for k, v in merged_dict.items()]
    except (KeyError, TypeError):
        return None

def get_column_mapping(is_shifted: bool, headers: Optional[List[str]] = None) -> Dict[str, Any]:
    """Returns deterministic column mapping based on whether the sheet is shifted."""
    if is_shifted:
        return {
            "domain": 2, "dp_id": 3, "feed": 4, "funnel_id": 5, "tags": 6, "sf": 7,
            "skip": 8, "scrap_stat": 9, "sd": 10, "ld": 11, "feed_id": 16, "output_sf": 17,
            "r1": "I", "r2": "R", "r3": "V", # Shifted Ranges: I-R (10 cols), V-X (3 cols)
            "wapi_start": "S", "wapi_end": "U", # Col S, T, U
            "raw_data": 24, # Col Y
            "raw_data_col": "Y",
            "scraper_col": "Z",
            "scraper_idx": 25
        }
    else:
        # Check if Current SF column exists in standard headers
        sf_col_idx = None
        if headers:
            for i, h in enumerate(headers):
                h_clean = h.strip().lower()
                if h_clean in ["current sf", "sf input", "special flags"]:
                    sf_col_idx = i
                    break
        
        if sf_col_idx is not None:
            # Shifted by 1 due to Current SF
            return {
                "domain": 1, "dp_id": 2, "feed": 3, "funnel_id": 4, "tags": 5, "sf": sf_col_idx,
                "skip": 7, "scrap_stat": 8, "sd": 9, "ld": 10, "feed_id": 16, "output_sf": 17,
                "r1": "I", "r2": "R", "r3": "V",
                "wapi_start": "S", "wapi_end": "U",
                "raw_data": 24,
                "raw_data_col": "Y",
                "scraper_col": "Z",
                "scraper_idx": 25
            }
        else:
            return {
                "domain": 1, "dp_id": 2, "feed": 3, "funnel_id": 4, "tags": 5, "sf": None,
                "skip": 6, "scrap_stat": 7, "sd": 8, "ld": 9, "feed_id": 15, "output_sf": 16,
                "r1": "H", "r2": "Q", "r3": "U", # Standard Ranges: H-Q (10 cols), U-W (3 cols)
                "wapi_start": "R", "wapi_end": "T", # Col R, S, T
                "raw_data": 23, # Col X
                "raw_data_col": "X",
                "scraper_col": "Y",
                "scraper_idx": 24
            }


async def process_domain_stage1(browser, session, row, prompts, paths, f_ids, bm_paths, bm_map, f_defs, h_map, nim_key_manager) -> Dict:
    domain = row[h_map["domain"]]
    pipeline_logger.info(f"PROCESS START: {domain}")
    
    raw_data_col = h_map.get("raw_data")
    raw_data = row[raw_data_col] if raw_data_col is not None and len(row) > raw_data_col else ""
    
    if raw_data.strip():
        pipeline_logger.info(f"PROCESS: Found raw data for {domain}, skipping scrape.")
        final_url = f"https://{domain}"
        body = raw_data.strip()
        scraper_used = "Manual"
    else:
        # Check Scraper Type from row (Col X = index 23 standard, or index 24 shifted)
        scraper_idx = h_map.get("scraper_idx")
        if scraper_idx is None:
            scraper_col = h_map.get("scraper_col", "X")
            scraper_idx = col_to_index(scraper_col)
        raw_scraper_type = row[scraper_idx].strip() if len(row) > scraper_idx else ""
        use_tc = is_tc_scraper_mode(raw_scraper_type)

        body = None
        if use_tc:
            # TC Mode: Check Supabase (Tech Crawler)
            supabase_content = await fetch_scraped_content(domain)
            if supabase_content:
                body = supabase_content
                scraper_used = "Tech Crawler"
                pipeline_logger.info(f"DATASOURCE: {domain} → Tech Crawler (Supabase, {len(body)} chars)")
            else:
                pipeline_logger.info(f"DATASOURCE: {domain} → BU (built-in scraper fallback from TC miss)")

        # BU Mode (or TC miss fallback): run built-in StealthFetcher
        if not body:
            scraper_used = "BU"
            if not use_tc:
                pipeline_logger.info(f"DATASOURCE: {domain} → BU (built-in scraper)")
            html, final_url, reason = await fetcher.fetch(browser, f"https://{domain}")

            if html is None:
                pipeline_logger.error(f"PROCESS FAILED: {domain} | Reason: {reason}")
                return {"type": "error", "reason": reason, "scraper_used": scraper_used}
            if len(html) < 300:
                pipeline_logger.error(f"PROCESS FAILED: {domain} | Reason: Low Content ({len(html)} chars)")
                return {"type": "error", "reason": "Low Content", "scraper_used": scraper_used}
            
            body = await clean_html(html)

    pipeline_logger.info(f"PROCESS: Content ready for {domain} | Length: {len(body)} | Source: {scraper_used}")

    # Check for parked (use body for both args — html may not exist for manual content)
    parked, kw = is_parked_domain(body, body)
    if parked:
        pipeline_logger.warning(f"PROCESS FAILED: {domain} | Reason: Parked ({kw})")
        return {"type": "error", "reason": "Parked", "scraper_used": scraper_used}
    
    if len(body) < 100: 
        pipeline_logger.warning(f"PROCESS FAILED: {domain} | Reason: Low content")
        return {"type": "error", "reason": "Low content", "scraper_used": scraper_used}
        
    llm_calls = 0
    llm_rows = 1
    
    user_p1 = (
        f"<domain>{domain}</domain>\n\n<website_extract>\n{body[:20000]}\n</website_extract>\n"
        f"Respond concisely (SD and LD only, or compact JSON {{\"SD\": \"...\", \"LD\": \"...\"}})."
    )
    res_p1_obj = await call_nvidia_nim_api(
        session, user_p1, nim_key_manager,
        model=CONFIG["NVIDIA_MODEL"], endpoint=CONFIG["NVIDIA_API_URL"],
        system_instruction=PROMPT_TYPE_C_TEMPLATE, max_tokens=1024
    )
    
    llm_calls += 1
    res_p1 = res_p1_obj.text
    in1, out1, think1 = res_p1_obj.prompt_tokens, res_p1_obj.candidate_tokens, res_p1_obj.thinking_tokens
    think_text = f"P1:\n{res_p1_obj.thinking_text}\n" if res_p1_obj.thinking_text else ""
    
    tokens = {"in": in1, "out": out1, "think": think1}
    
    sd, ld = extract_descriptions(res_p1)
    if sd == "NO_DATA":
        pipeline_logger.warning(f"PROCESS FAILED: {domain} | Reason: Insufficient content (AI reported NO_DATA)")
        return {"type": "error", "reason": "Low content", "tokens": tokens, "llm_calls": llm_calls, "llm_rows": llm_rows}
    if sd == "PARKED_LLM":
        pipeline_logger.warning(f"PROCESS FAILED: {domain} | Reason: Parked (AI reported PARKED_LLM)")
        return {"type": "error", "reason": "Parked", "tokens": tokens, "llm_calls": llm_calls, "llm_rows": llm_rows}
    
    if not sd or not ld: 
        pipeline_logger.error(f"PROCESS FAILED: {domain} | Reason: LLM failed to generate descriptions")
        return {"type": "error", "reason": "LLM failed - missing descriptions: " + res_p1[:200], "tokens": tokens, "llm_calls": llm_calls, "llm_rows": llm_rows}
    
    feed = row[h_map["feed"]].split(" : ")[1] if " : " in row[h_map["feed"]] else row[h_map["feed"]]
    f_id, f_def = f_ids.get(feed, ""), f_defs.get(feed, "")
    
    pipeline_logger.info(f"PROCESS: Running BM prediction for {domain}")
    bm_res, bm_name, bm_id, f_chk, in2, out2, think2 = "", "", None, "No", 0, 0, 0
    if feed in bm_paths:
        bm_entry = bm_paths[feed]
        bm_paths_str = bm_entry.get("str") or "\n".join([" ".join(map(str, r)) for r in bm_entry.get("data", [])])
        bm_p = prompts[3].replace("XX", ld).replace("BMPathstr", bm_paths_str).replace("YY", f_def)
        res_bm_obj = await call_nvidia_nim_api(
            session, bm_p, nim_key_manager,
            model=CONFIG["NVIDIA_MODEL"], endpoint=CONFIG["NVIDIA_API_URL"],
            max_tokens=1024
        )
            
        llm_calls += 1
        bm_res, in2, out2, think2 = res_bm_obj.text, res_bm_obj.prompt_tokens, res_bm_obj.candidate_tokens, res_bm_obj.thinking_tokens
        if res_bm_obj.thinking_text: think_text += f"BM:\n{res_bm_obj.thinking_text}\n"
        tokens["in"] += in2; tokens["out"] += out2; tokens["think"] += think2
        if bm_res.strip().lower().startswith(("no results", "no_results", "no result", "no")):
            f_chk = "No"
        else:
            m = re.search(r'\b\d+\b', bm_res)
            if m:
                f_chk = "Yes"
                serial_num = int(m.group(0))
                serial_to_bm = bm_entry.get("serial_map") or {int(r[0]): r[1] for r in bm_entry.get("data", [])}
                bm_name = serial_to_bm.get(serial_num, "")
                if bm_name:
                    bm_id = bm_map.get(bm_name)
                else:
                    f_chk = "No"
            else:
                f_chk = "No"

    is_full_success = f_chk == "Yes" and bool(bm_id)

    sf_idx = h_map.get("sf")
    pfsf_raw = row[sf_idx].strip() if sf_idx is not None and len(row) > sf_idx and row[sf_idx] else ""
    try:
        pfsf_arr = json.loads(pfsf_raw) if pfsf_raw and pfsf_raw != "[]" else []
    except json.JSONDecodeError:
        flags = [x.strip() for x in pfsf_raw.split(",") if x.strip()]
        pfsf_arr = [{"specialFlagName": x} for x in flags]

    sfarray = []
    if is_full_success and len(prompts) > 9 and prompts[9]:
        parts_sf = prompts[9].split("XX")
        if len(parts_sf) == 2:
            sys_sf = parts_sf[0].strip() + "\n\n[DATA PROVIDED BY USER BELOW]\n\n" + parts_sf[1].strip()
            user_sf = parts_sf[0].strip() + "\n\n" + ld
            flags_obj = await call_nvidia_nim_api(
                session, user_sf, nim_key_manager,
                model=CONFIG["NVIDIA_MODEL"], endpoint=CONFIG["NVIDIA_API_URL"],
                system_instruction=sys_sf, max_tokens=1024
            )
        else:
            sf_prompt_raw = prompts[9].replace("XX", ld)
            flags_obj = await call_nvidia_nim_api(
                session, sf_prompt_raw, nim_key_manager,
                model=CONFIG["NVIDIA_MODEL"], endpoint=CONFIG["NVIDIA_API_URL"],
                max_tokens=1024
            )
        llm_calls += 1
        flags_text = flags_obj.text

        in_sf, out_sf, think_sf = flags_obj.prompt_tokens, flags_obj.candidate_tokens, flags_obj.thinking_tokens
        tokens["in"] += in_sf; tokens["out"] += out_sf; tokens["think"] += think_sf
        if flags_obj.thinking_text: think_text += f"SF:\n{flags_obj.thinking_text}\n"

        merged_sf = merge_and_extract_json(flags_text, pfsf_arr)
        if merged_sf is not None:
            sfarray = merged_sf

    sf_val = json.dumps(sfarray) if sfarray else ""

    pipeline_logger.info(f"PROCESS SUCCESS: {domain} | FeedCheck: {f_chk} | BM: {bm_name} | Source: {scraper_used}")
    return {
        "type": "success", "dp_id": row[h_map["dp_id"]], "funnel_id": row[h_map["funnel_id"]], "hashtags": [t.strip() for t in row[h_map["tags"]].split(",")] if row[h_map["tags"]] else [],
        "sf": sf_val,
        "sd": sd, "ld": ld[:40000], "bm_res": bm_res[:40000], "bm_name": bm_name, "bm_id": bm_id, "feedcheck": f_chk,
        "tokens": tokens, "think_text": think_text,
        "llm_calls": llm_calls, "llm_rows": llm_rows,
        "feed_id": f_id, "body_len": len(body), "scraper_used": scraper_used,
        "raw_data": body if scraper_used == "Tech Crawler" else ""
    }

class TypeBPipeline:
    def __init__(self, start_row: int, mode: str):
        self.start_row = start_row
        self.mode = mode
        self.config = CONFIG.copy()
        self.apply_formatting = True
        self.stop_requested = False

    async def _stop_monitor(self, w_q=None):
        """Monitors for graceful stop request via SIGTERM or .stop_requested file.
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
                
                pipeline_logger.info(f"Fetching data from Row {self.start_row}...")
                all_rows = await ws.get_values(f"A{self.start_row}:AB")
                
                is_shifted = False
                for r in all_rows:
                    if len(r) > 1 and r[1].strip() in ["TypeA", "TypeB", "TypeC", "Type A", "Type B", "Type C"]:
                        is_shifted = True
                        break
                    elif len(r) > 1 and "." in r[1] and " " not in r[1].strip():
                        is_shifted = False
                        break

                data_rows = []
                for i, r in enumerate(all_rows):
                    if len(r) < 2: continue
                    r.extend([""] * max(0, 40 - len(r)))
                    real_idx = self.start_row + i
                    
                    if is_shifted:
                        if len(r) > 2 and "." in r[2] and " " not in r[2].strip():
                            data_rows.append((real_idx, r))
                    else:
                        if "." in r[1] and " " not in r[1].strip():
                            data_rows.append((real_idx, r))
                
                total = len(data_rows)
                pipeline_logger.info(f"Total rows to process: {total}")
                self.report_progress(0, total, 0, 0)
                max_idx = max((idx for idx, _ in data_rows), default=0)
                if max_idx > ws.row_count:
                    needed = max_idx - ws.row_count + 100
                    pipeline_logger.info(f"Expanding worksheet grid: adding {needed} rows...")
                    await ws.add_rows(needed)
                break
            except Exception as e:
                pipeline_logger.error(f"Startup failed (Sheets Connection/DNS): {e}. Retrying in 10s...")
                await asyncio.sleep(10)
        # Determine mapping based on whether the sheet is shifted and inspect headers
        if data_rows:
            header_row = None
            try:
                h_vals = await ws.get_values("A2:AB2")
                if h_vals:
                    header_row = h_vals[0]
            except Exception as e:
                pipeline_logger.warning(f"Could not fetch headers: {e}")
            h_map = get_column_mapping(is_shifted=is_shifted, headers=header_row)
            h_map["max_cols"] = getattr(ws, "col_count", 999)
            if is_shifted:
                pipeline_logger.info("Detected SHIFTED column mapping (Index 2 for Domain)")
            else:
                pipeline_logger.info("Detected STANDARD column mapping (Index 1 for Domain)")
        else:
            h_map = {}
        
        p_sheet = await gc.open_by_key(self.config["PROMPTS_SHEET_ID"])
        p_values = await (await p_sheet.worksheet("Prompts")).get_values()
        prompts = [r[1] for r in p_values[1:10]]
        # SF prompt from cell B24 (Row 24) in Prompts sheet
        sf_prompt_b = p_values[23][1] if len(p_values) > 23 and len(p_values[23]) > 1 else ""
        prompts.append(sf_prompt_b)  # prompts[9]
        fo_sheet = await gc.open_by_key(self.config["FEED_OWNER_SHEET_ID"])
        f_ids = {r[0]: r[1] for r in (await (await fo_sheet.worksheet("Feed Owner Details")).get_values())}
        bm_sheet = await gc.open_by_key(self.config["BM_MAPPING_SHEET_ID"])
        bm_data = await (await bm_sheet.worksheet("BM's & Definition")).get_values()
        bm_map = {r[1]: r[2] for r in bm_data[1:] if len(r) > 2}
        bm_paths = {}
        for r in bm_data[1:]:
            f = r[1].split(">")[0]
            if f not in bm_paths: bm_paths[f] = {"data": []}
            bm_paths[f]["data"].append([len(bm_paths[f]["data"])+1, r[1], r[3]])
        for f, obj in bm_paths.items():
            obj["str"] = "\n".join([" ".join(map(str, r)) for r in obj["data"]])
            obj["serial_map"] = {int(r[0]): r[1] for r in obj["data"]}
        f_defs = {}
        for sid in [self.config["FEED_DEF_SHEET_ID_1"], self.config["FEED_DEF_SHEET_ID_2"]]:
            try:
                fd_data = await (await (await gc.open_by_key(sid)).worksheet("Feed Definition (Worked)")).get_values()
                for r in fd_data[1:]:
                    if len(r) > 4: f_defs[r[1]] = r[4]
            except: pass
        pipeline_logger.info("Connecting to Paths worksheet...")
        # Optimize: Get only first 20 columns of Paths
        paths = [[c for c in r if c.strip()] for r in (await (await sheet.worksheet("Paths")).get_values("A1:T50")) if any(r)]

        filtered_data_rows = []
        for idx, row in data_rows:
            if len(row) > h_map["skip"] and row[h_map["skip"]] == "Yes": continue
            filtered_data_rows.append((idx, row))

        nim_key_manager = NIMKeyManager(
            sheet_id=CONFIG.get("NVIDIA_KEYS_SHEET_ID"),
            tab_name=CONFIG.get("NVIDIA_KEYS_TAB_NAME", "SS keys"),
            credentials_file=CONFIG["CREDENTIALS_FILE"]
        )
        await nim_key_manager.load_keys_from_sheet()
        pipeline_logger.info(f"NIM: Initialized NIMKeyManager with {nim_key_manager.total_keys} keys from sheet")
        async with aiohttp.ClientSession(connector=get_optimized_tcp_connector()) as session:
            work_queue, result_queue, tracxn_queue = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
            for item in filtered_data_rows:
                await work_queue.put(item)

            stop_monitor_task = asyncio.create_task(self._stop_monitor(work_queue))
            writer_task = asyncio.create_task(self.sheet_writer(result_queue, ws, len(data_rows), gc, "TypeB", tracxn_queue))
            heartbeat_task = asyncio.create_task(self.heartbeat_reporter(tracxn_queue))
            tracxn_workers = [
                asyncio.create_task(self.tracxn_worker(tracxn_queue, result_queue, session))
                for _ in range(5)
            ]

            if self.mode == "phase2":
                tasks = [asyncio.create_task(self.domain_worker(work_queue, result_queue, tracxn_queue, None, session, prompts, paths, f_ids, bm_paths, bm_map, f_defs, h_map, nim_key_manager)) for _ in range(CONFIG["MAX_WORKERS"])]
                await asyncio.gather(*tasks, return_exceptions=True)
            else:
                browser_mgr = BrowserManager(max_navigations=150)
                try:
                    pipeline_logger.info(f"Starting continuous streaming pipeline for {len(filtered_data_rows)} domains with {CONFIG['MAX_WORKERS']} workers")
                    tasks = [asyncio.create_task(self.domain_worker(work_queue, result_queue, tracxn_queue, browser_mgr, session, prompts, paths, f_ids, bm_paths, bm_map, f_defs, h_map, nim_key_manager)) for _ in range(CONFIG["MAX_WORKERS"])]
                    await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    await browser_mgr.close()

            if self.mode != "phase1":
                pipeline_logger.info(f"Draining Tracxn queue ({tracxn_queue.qsize()} pending)...")
                await tracxn_queue.join()
            for t in tracxn_workers:
                t.cancel()

            await result_queue.join()
            writer_task.cancel()
            heartbeat_task.cancel()
            stop_monitor_task.cancel()

            # End-of-run Gap Reconciliation & Recovery Pass
            if not self.stop_requested and not os.path.exists(STOP_FILE):
                pipeline_logger.info("AUDIT: Verifying sheet completion and checking for gaps...")
                try:
                    reconciled, still_missing = await reconcile_sheet_gaps(
                        ws=ws,
                        start_row=self.start_row,
                        data_rows=filtered_data_rows,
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

    async def heartbeat_reporter(self, t_q):
        """Background task updating rate limit sleep countdown and backlog in .progress.json every second."""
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
                
                tmp_file = os.path.join(BASE_DIR, f".progress.json.tmp.{os.getpid()}")
                with open(tmp_file, "w") as f:
                    json.dump(current_data, f)
                os.replace(tmp_file, PROGRESS_FILE)
            except Exception:
                pass
            await asyncio.sleep(1.0)

    async def domain_worker(self, w_q, r_q, t_q, browser, session, prompts, paths, f_ids, bm_paths, bm_map, f_defs, h_map, nim_key_manager):
        monitor = SystemHealthMonitor()
        import random
        # Jitter start to prevent CPU storm
        await asyncio.sleep(random.uniform(0.5, 3.0))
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
            if self.stop_requested or os.path.exists(STOP_FILE):
                w_q.task_done()
                break
            try:
                await monitor.wait_for_resources(logger=pipeline_logger, timeout=300, fast_fail_ram=True)
                date_str = datetime.now().strftime("%d-%b-%Y")
                await r_q.put({'range': f"A{idx}", 'values': [[date_str]]})
                if self.mode == "phase2":
                    sd, ld, dp_id, funnel_id = row[h_map["sd"]], row[h_map["ld"]], row[h_map["dp_id"]], row[h_map["funnel_id"]]
                    r1_idx = ord(h_map["r1"]) - ord('A')
                    scrap_stat = row[r1_idx] if len(row) > r1_idx else ""
                    if not (sd and ld and dp_id and funnel_id and scrap_stat.startswith("Yes")):
                        existing_reason = scrap_stat.strip()
                        if existing_reason and not existing_reason.startswith("Yes"):
                            res = {"type": "failed", "reason": existing_reason}
                        else:
                            res = {"type": "failed", "reason": "Missing Phase 1 inputs"}
                    else:
                        sf_idx = h_map.get("output_sf") or (r1_idx + 9)
                        res = {
                            "type": "success", "dp_id": dp_id, "funnel_id": funnel_id, "sd": sd, "ld": ld,
                            "feedcheck": row[r1_idx + 3] if len(row) > r1_idx + 3 else "", 
                            "bm_res": row[r1_idx + 4] if len(row) > r1_idx + 4 else "", 
                            "bm_name": row[r1_idx + 5] if len(row) > r1_idx + 5 else "", 
                            "bm_id": row[r1_idx + 6] if len(row) > r1_idx + 6 else "",
                            "hash_status": row[r1_idx + 7] if len(row) > r1_idx + 7 else "N/A",
                            "feed_id": row[r1_idx + 8] if len(row) > r1_idx + 8 else "", 
                            "sf": row[sf_idx] if len(row) > sf_idx and row[sf_idx] else (row[h_map["sf"]] if h_map.get("sf") is not None and len(row) > h_map["sf"] else ""),
                            "hashtags": [t.strip() for t in row[h_map["tags"]].split(",")] if row[h_map["tags"]] else [],
                            "tokens": {"in":0, "out":0, "think":0}, "body_len": int(scrap_stat.split(":")[-1]) if ":" in scrap_stat else 0
                        }
                else:
                    try:
                        res = await asyncio.wait_for(
                            process_domain_stage1(browser, session, row, prompts, paths, f_ids, bm_paths, bm_map, f_defs, h_map, nim_key_manager),
                            timeout=85.0
                        )
                    except asyncio.TimeoutError:
                        pipeline_logger.error(f"DOMAIN TIMEOUT: {domain} exceeded 85s Stage 1 budget")
                        res = {"type": "error", "reason": "Timeout", "scraper_used": "BU"}
                
                if "tokens" in res:
                    is_success = res.get("type") == "success"
                    await r_q.put({'type': 'tokens', 'in': res["tokens"]["in"], 'out': res["tokens"]["out"], 'think': res["tokens"].get("think", 0), 'rows': res.get("llm_rows", 0) if is_success else 0, 'calls': res.get("llm_calls", 0) if is_success else 0})

                is_success = res["type"] == "success"
                is_full_success = is_success and res.get("feedcheck") == "Yes" and res.get("bm_id")

                if self.mode != "phase2":
                    if is_success:
                        hash_stat = res.get("hash_status") or ("Yes" if res.get("hash_removed") else "No")
                        r1, r2, r3 = h_map["r1"], h_map["r2"], h_map["r3"]
                        r3_end = "W" if r3 == "U" else "X"
                        
                        await r_q.put({'range': f"{r1}{idx}:{r2}{idx}", 'values': [[f"Yes: {res.get('body_len', 0)}", res["sd"], res["ld"], res["feedcheck"], res["bm_res"], res["bm_name"], res["bm_id"], hash_stat, res["feed_id"], res.get("sf", "")]]})
                        await r_q.put({'range': f"{r3}{idx}:{r3_end}{idx}", 'values': [[res["tokens"]["in"], res["tokens"]["out"], res["tokens"].get("think", 0)]]})

                        scraper_col = h_map.get("scraper_col", "Y")
                        raw_data_col = h_map.get("raw_data_col", "X")
                        max_cols = h_map.get("max_cols", 999)
                        if col_to_index(scraper_col) < max_cols:
                            await r_q.put({'range': f"{scraper_col}{idx}", 'values': [[res.get("scraper_used", "BU")]]})
                        if res.get("scraper_used") == "Tech Crawler" and res.get("raw_data") and col_to_index(raw_data_col) < max_cols:
                            await r_q.put({'range': f"{raw_data_col}{idx}", 'values': [[res.get("raw_data")[:40000]]]})
                    else:
                        reason = res.get('reason', 'Failed')
                        if not reason.startswith("LLM failed") and reason not in ("Low Content", "Low content", "Parked") and not reason.startswith("Missing"):
                            reason = "Unable To Scrap"
                        pipeline_logger.error(f"PIPELINE FAILED: {domain} | {reason}")
                        stat_col = h_map["r1"]
                        await r_q.put({'range': f"{stat_col}{idx}", 'values': [[reason[:500]]]})
                        
                        scraper_col = h_map.get("scraper_col", "Y")
                        if col_to_index(scraper_col) < h_map.get("max_cols", 999):
                            await r_q.put({'range': f"{scraper_col}{idx}", 'values': [[res.get("scraper_used", "BU")]]})

                if self.mode != "phase1":
                    # Decoupled: hand off to async Tracxn queue so scraping & LLM continue uninterrupted
                    res_for_tracxn = dict(res)
                    res_for_tracxn.pop("raw_data", None)
                    await t_q.put({
                        'idx': idx,
                        'row': row,
                        'res': res_for_tracxn,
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
                    pipeline_logger.error(f"FATAL WORKER ERROR for {domain if domain else 'Unknown'}: {e}")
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

                pipeline_logger.info(f"PIPELINE: Updating Tracxn for {domain}")
                dp_id = row[h_map["dp_id"]]
                funnel_id = row[h_map["funnel_id"]]
                
                ht_val_init = res.get("hashtags")
                if ht_val_init is None:
                    initial_hashtags = [t.strip() for t in row[h_map["tags"]].split(",")] if len(row) > h_map["tags"] and row[h_map["tags"]] else []
                elif isinstance(ht_val_init, str):
                    initial_hashtags = [t.strip() for t in ht_val_init.split(",") if t.strip()]
                else:
                    initial_hashtags = list(ht_val_init)
                
                has_incorrect_pred_tag = any(h.lower() == "bu_llm_sr_incorrectprediction" for h in initial_hashtags)

                async def update_dp():
                    sd = res.get("sd") if is_success else None
                    ld = res.get("ld") if is_success else None
                    if sd and ld and sd != "NO_DATA" and sd != "PARKED_LLM":
                        hashtags = list(initial_hashtags)
                        
                        special_flags_raw = res.get("sf")
                        if not special_flags_raw:
                            sf_idx = h_map.get("output_sf") or h_map.get("sf")
                            if sf_idx is not None and len(row) > sf_idx and row[sf_idx]:
                                special_flags_raw = row[sf_idx]
                            else:
                                special_flags_raw = "[]"
                        try:
                            sf_array = json.loads(special_flags_raw) if special_flags_raw else []
                        except json.JSONDecodeError:
                            sf_array = []

                        tags = hashtags + ["bu_llm_sd_ld", "llmbasedpublishing"]
                        tags = [h for h in tags if h.lower() != "bu_internal_srprocess_typeb"]
                        if res.get("feedcheck") == "Yes": tags.append("bu_llm_businessmodel_prediction")
                        
                        if is_full_success:
                            tags = hashtags + ["bu_Internal_SRprocess_TypeB"]
                            tags = [h for h in tags if h.lower() != "bu_llm_sr_incorrectprediction" and h.lower() != "bu_Internal_SRprocess_TypeB"]
                        else:
                            if "bu_llm_sr_incorrectprediction" not in tags:
                                tags.append("bu_llm_sr_incorrectprediction")
                                
                        res["hashtags"] = tags
                        payload = {
                            "id": dp_id, 
                            "description": {"value": ld}, 
                            "shortDescription": {"value": sd}, 
                            "keywords": {"value": {"HASHTAGS": tags}}, 
                            "publishingDepth": {"value": "Pub 2 - Partial"}
                        }
                        if sf_array:
                            payload["specialFlags"] = {"value": sf_array}
                        
                        try:
                            eh_status, eh_res = await call_tracxn_api(
                                session, 
                                f"https://platform.tracxn.com/data/edithistory/edits/DOMAIN_PROFILE/{dp_id}", 
                                tracxn_limiter, method="get", headers=HEADERS
                            )
                            if eh_status == 200 and isinstance(eh_res, list):
                                for item_eh in eh_res:
                                    a_name = item_eh.get("attributeName")
                                    if a_name in ("foundedYear", "companyLocation") and item_eh.get("createdBy") == "publish.edits@tracxn.com":
                                        payload[a_name] = {"value": None}
                                        pipeline_logger.info(f"BOT CLEANUP: Clearing {a_name} for {domain}")
                        except Exception as eh_err:
                            pipeline_logger.error(f"Failed to fetch edit history for {domain}: {eh_err}")
                            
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
                    f_id = res.get("feed_id") or f_ids.get(res.get("bm_name")) or f_ids.get(row[3] if len(row) > 3 else "")
                    if is_full_success and f_id:
                        return await call_tracxn_api(session, "https://platform.tracxn.com/data/entities/3.0/w/theme-company-association", tracxn_limiter, method="put", json_data={"object": {"themeId": f_id, "status": "PUBLISHED", "businessModelId": res["bm_id"], "companyId": dp_id}, "opType": "Update"}, headers=HEADERS)
                    return 200, None
                    
                async def update_funnel(feed_status):
                    if is_full_success:
                        f_id_to_move = "5dc5863a2799a51cc0ff30e2"
                    else:
                        if not is_success:
                            fail_reason = res.get('reason', 'Failed')
                        else:
                            fail_reason = "Missing BM match"
                            
                        sd_check = res.get("sd") if is_success else None
                        is_low_webscrap = (
                            not is_success or sd_check in (None, "", "NO_DATA", "PARKED_LLM")
                        ) and not fail_reason.startswith("Missing")
                        
                        if is_low_webscrap:
                            # Low webscraping/parked issues snooze
                            As, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/force-assign", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "sourceDetails": {"source": "Write API"}, "comment": "This is done by Write API"}, headers=HEADERS)
                            if As in (200, 201):
                                Snooz_noweb, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/snooze", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "snoozeMethod": {"type": "period", "value": "180"}, "sourceDetails": {"source": "Write API"}, "comment": "This is done by Write API"}, headers=HEADERS)
                                if Snooz_noweb in (200,201):
                                    return "Snoozed"
                                else:
                                    return "Snooze Failed"
                            else:
                                return "Assign Failed"
                        else:
                            # Irrelevant / prediction failure cases: only move if hashtag was already present
                            if has_incorrect_pred_tag:
                                As, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/force-assign", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "sourceDetails": {"source": "Write API"}, "comment": "This is done by Write API"}, headers=HEADERS)
                                if As in (200, 201):
                                    Snooz_noweb, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/snooze", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "snoozeMethod": {"type": "period", "value": "180"}, "sourceDetails": {"source": "Write API"}, "comment": "This is done by Write API"}, headers=HEADERS)
                                    if Snooz_noweb in (200,201):
                                        return "Snoozed"
                                    else:
                                        return "Snooze Failed"
                                else:
                                    return "Assign Failed"
                            else:
                                f_id_to_move = "64197f01a6dcff6572453ead"

                    As, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/force-assign", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "sourceDetails": {"source": "Write API"}, "comment": "This is done by Write API"}, headers=HEADERS)
                    if As in (200, 201):
                        ms, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/move", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "movedTo": [f_id_to_move], "sourceDetails": {"source": "Write API"}}, headers=HEADERS)
                        if ms == 400 and f_id_to_move == "5dc5863a2799a51cc0ff30e2":
                            # ms2, _ = await call_tracxn_api(session, "https://platform.tracxn.com/data/funnel-action/move", tracxn_limiter, method="put", json_data={"funnelId": funnel_id, "domainProfileId": dp_id, "movedTo": ["64197f01a6dcff6572453ead"], "sourceDetails": {"source": "Write API"}}, headers=HEADERS)
                            return "Done"
                        return ms
                    return "Assign Failed"
                    
                (s1, _), (s2, _) = await asyncio.gather(update_dp(), update_bm())
                ms = await update_funnel(s2)
                
                if not is_success:
                    fail_reason = res.get('reason', 'Failed')
                elif not is_full_success:
                    fail_reason = "Missing BM match"
                else:
                    fail_reason = ""
                    
                pipeline_logger.info(f"TEST LOG [{domain}]: is_success={is_success} | is_full_success={is_full_success} | fail_reason='{fail_reason}' | has_incorrect_pred_tag={has_incorrect_pred_tag} | funnel_status={ms}")
                
                if is_success:
                    not_updated_text = "Irrelevant"
                elif fail_reason in ("Low Content", "Low content"):
                    not_updated_text = "NoWebscrap"
                elif fail_reason == "Parked":
                    not_updated_text = "NoWebscrap"
                elif fail_reason.startswith("Missing"):
                    not_updated_text = "Irrelevant"
                elif fail_reason.startswith("LLM failed") or fail_reason == "Unable To Scrap":
                    not_updated_text = "NoWebscrap"
                else:
                    not_updated_text = "Irrelevant"
                
                sd = res.get("sd") if is_success else None
                ld = res.get("ld") if is_success else None
                if sd and ld and sd != "NO_DATA" and sd != "PARKED_LLM":
                    sdld = "Done" if s1 in (200, 201) else ("Duplicate/Already Moved" if s1 == 422 else ("Funnel State Conflicts" if s1 == 400 else f"Err {s1}"))
                else:
                    sdld = not_updated_text
                    
                if is_full_success:
                    bm = "Done" if s2 in (200, 201) else ("Duplicate/Already Moved" if s2 == 422 else ("Funnel State Conflicts" if s2 == 400 else str(s2)))
                else:
                    bm = not_updated_text
                    
                if ms in (200, 201):
                    fun = "Sent discovery" if not is_full_success else "Done"
                elif ms == "Snoozed":
                    fun = "Snoozed"
                elif ms == "Snooze Failed":
                    fun = "Snooze Failed"
                else:
                    fun = "Assign Failed" if ms == "Assign Failed" else ("Funnel State Conflicts" if ms == 400 else "Err")
                
                wapi_start = h_map.get("wapi_start", "S" if h_map.get("r1") == "I" else "R")
                wapi_end = h_map.get("wapi_end", "U" if h_map.get("r1") == "I" else "T")
                await r_q.put({'range': f"{wapi_start}{idx}:{wapi_end}{idx}", 'values': [[sdld, bm, fun]]})
                await r_q.put({'type': 'progress', 'is_success': is_success})
            except Exception as e:
                err_domain = domain if 'domain' in locals() else (item.get('row', ['unknown', 'unknown'])[h_map.get('domain', 1)] if isinstance(item.get('row'), list) and len(item.get('row', [])) > h_map.get('domain', 1) else 'unknown')
                pipeline_logger.error(f"TRACXN WORKER ERROR for {err_domain}: {e}")
                if 'h_map' in locals() and 'idx' in locals():
                    wapi_start = h_map.get("wapi_start", "S" if h_map.get("r1") == "I" else "R")
                    wapi_end = h_map.get("wapi_end", "U" if h_map.get("r1") == "I" else "T")
                    await r_q.put({'range': f"{wapi_start}{idx}:{wapi_end}{idx}", 'values': [["Err Tracxn", "Err Tracxn", "Err Tracxn"]]})
                await r_q.put({'type': 'progress', 'is_success': False})
            finally:
                t_q.task_done()
                trim_memory()

    async def sheet_writer(self, r_q, ws, total, gc, pipeline_name, t_q=None):
        processed_indices, success, fail = set(), 0, 0
        batch_in, batch_out, batch_think, batch_rows, batch_calls = 0, 0, 0, 0, 0
        updates = []
        last_flush = time.time()
        _tracking_ws = None

        async def _get_tracking_ws():
            nonlocal _tracking_ws
            if _tracking_ws is None:
                t_sheet = await gc.open_by_key(CONFIG["TRACKING_SHEET_ID"])
                _tracking_ws = await t_sheet.worksheet(pipeline_name)
            return _tracking_ws
        
        # Open CSV backup early so it's always available
        import csv
        csv_path = os.path.join(LOGS_DIR, 'results_backup.csv')
        file_exists = os.path.exists(csv_path)
        if not file_exists:
            with open(csv_path, 'a', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                writer.writerow(["Range", "Value1", "Value2", "Value3", "Value4", "Value5", "Value6", "Value7", "Value8"])

        async def _flush_to_sheets():
            nonlocal batch_in, batch_out, batch_think, batch_rows, batch_calls, updates, last_flush
            if not updates:
                return
            
            system_logger.info(f"SHEET WRITER FLUSHING. Updates: {len(updates)}, Time since flush: {time.time() - last_flush:.1f}s")
            try:
                def get_row_num(u):
                    m = re.search(r'\d+', u.get('range', ''))
                    return int(m.group()) if m else 0
                
                def clean_range(r):
                    return r.split("!")[-1]
                
                def sanitize_val(v):
                    if isinstance(v, str) and len(v) > 45000:
                        return v[:45000]
                    return v

                # Deduplicate updates, keeping latest update for each range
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
                        await asyncio.wait_for(ws.batch_update(clean_payload, value_input_option='USER_ENTERED'), timeout=120)
                        system_logger.info(f"SHEET WRITER FLUSH SUCCESSFUL for {len(updates_to_send)} ranges.")
                        break
                    except Exception as e:
                        if attempt == 3:
                            # Fallback: Attempt chunked updates (batches of 5) to isolate any single rogue update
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
                                        await asyncio.wait_for(ws.batch_update(sub_payload, value_input_option='USER_ENTERED'), timeout=30)
                                    except Exception as sub_e:
                                        pipeline_logger.error(f"Chunk failed ({[u['range'] for u in sub_chunk]}): {sub_e}")
                                system_logger.info(f"SHEET WRITER CHUNKED FLUSH COMPLETED.")
                                break
                            except Exception as chunk_err:
                                pipeline_logger.error(f"Chunked fallback error: {chunk_err}")
                        if attempt == 4:
                            pipeline_logger.critical(f"FATAL: All 5 flush attempts failed. Data saved to CSV backup: {e}")
                            raise e
                        sleep_time = (attempt + 1) * 3
                        pipeline_logger.warning(f"Flush attempt {attempt+1} failed: {e}. Retrying in {sleep_time}s...")
                        await asyncio.sleep(sleep_time)
                
                for u in updates_to_send:
                    match = re.search(r'\d+', u['range'])
                    if match: processed_indices.add(int(match.group()))
                
                if batch_in > 0 or batch_out > 0 or batch_think > 0 or batch_rows > 0:
                    async def _update_tracking(b_in, b_out, b_think, b_rows, b_calls):
                        nonlocal _tracking_ws
                        try:
                            try:
                                t_ws = await _get_tracking_ws()
                                vals = await t_ws.batch_get(["B2", "B3", "B4", "B5", "B6"])
                            except Exception:
                                _tracking_ws = None
                                t_ws = await _get_tracking_ws()
                                vals = await t_ws.batch_get(["B2", "B3", "B4", "B5", "B6"])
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
                            ], value_input_option='USER_ENTERED'), timeout=30)
                        except Exception as e:
                            pipeline_logger.error(f"TRACKING SHEET ERR: {e}")
                    
                    asyncio.create_task(_update_tracking(batch_in, batch_out, batch_think, batch_rows, batch_calls))
                    batch_in, batch_out, batch_think, batch_rows, batch_calls = 0, 0, 0, 0, 0
            except Exception as e:
                pipeline_logger.error(f"SHEET WRITER ERR: {e}")
            finally:
                for _ in updates: r_q.task_done()
                updates = []
                last_flush = time.time()
                trim_memory()
                current_completed = success + fail
                self.report_progress(current_completed, total, success, fail, backlog=(t_q.qsize() if t_q else 0))
                pipeline_logger.info(f"PROGRESS: {current_completed}/{total} | Success: {success} | Fail: {fail}")

        try:
            while True:
                try:
                    # Wait up to 1.0s for an item
                    item = await asyncio.wait_for(r_q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                else:
                    # Process items from queue
                    items_to_process = [item]
                    while not r_q.empty() and len(items_to_process) < 50:
                        items_to_process.append(r_q.get_nowait())
                    
                    csv_rows = []
                    for i in items_to_process:
                        if isinstance(i, dict):
                            if i.get('type') == 'progress':
                                if i.get('is_success'): success += 1
                                else: fail += 1
                                r_q.task_done()
                            elif i.get('type') == 'tokens':
                                batch_in += i.get('in', 0)
                                batch_out += i.get('out', 0)
                                batch_think += i.get('think', 0)
                                batch_rows += i.get('rows', 0)
                                batch_calls += i.get('calls', 0)
                                r_q.task_done()
                            else:
                                updates.append(i)
                                vals = i.get('values', [[]])[0]
                                csv_rows.append([i.get('range', '')] + [str(v)[:1000] for v in vals])
                    
                    if csv_rows:
                        try:
                            with open(csv_path, 'a', newline='', encoding='utf-8') as f:
                                writer = csv.writer(f)
                                writer.writerows(csv_rows)
                        except Exception as e:
                            pipeline_logger.error(f"CSV BACKUP ERR: {e}")
                
                time_since_flush = time.time() - last_flush
                if updates and (len(updates) >= 10 or time_since_flush > 5 or (success + fail) == total or self.stop_requested or r_q.empty()):
                    await _flush_to_sheets()
                else:
                    current_completed = success + fail
                    self.report_progress(current_completed, total, success, fail, backlog=(t_q.qsize() if t_q else 0))
        except asyncio.CancelledError:
            pipeline_logger.info("Sheet writer cancelled, flushing remaining updates...")
            if updates:
                await _flush_to_sheets()
            raise

    def report_progress(self, curr, total, s, f, backlog=0):
        try:
            pause_info = tracxn_limiter.get_pause_status()
            current_data = {
                "current": curr,
                "total": total,
                "success": s,
                "fail": f,
                "backlog": backlog,
                "rate_limit_paused": pause_info["paused"],
                "sleep_remaining_sec": pause_info["remaining"],
                "rate_limit_message": pause_info["message"],
                "is_stopping": getattr(self, "stop_requested", False) or os.path.exists(STOP_FILE)
            }
            tmp_file = os.path.join(BASE_DIR, f".progress.json.tmp.{os.getpid()}")
            with open(tmp_file, "w") as file:
                json.dump(current_data, file)
            os.replace(tmp_file, PROGRESS_FILE)
        except: pass
async def main():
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
        
    pipeline = TypeBPipeline(row, mode)
    if sheet_id:
        pipeline.config["SHEET_ID"] = sheet_id
    pipeline.apply_formatting = apply_formatting
    await pipeline.run()

if __name__ == "__main__": asyncio.run(main())
