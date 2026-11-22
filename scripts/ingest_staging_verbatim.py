#!/usr/bin/env python3
"""
scripts/ingest_staging_verbatim.py

Staging Ingestion Script for Phase 2:
Ingests 2 representative ICAI study material PDFs into the staging Pinecone namespace 'v2_verbatim' ONLY.
NEVER writes to the production namespaces.

Target PDFs:
1. CA Inter Corporate Law Ch 4: Share Capital & Debentures (Sec 68 Buy-back, etc.)
2. CA Inter Taxation (GST) Ch 1: Supply Under GST (Sec 7, Schedule I/II/III)
"""
import os
import sys
import time
import asyncio

# Ensure project root is in sys.path
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Force isolated staging DB and staging namespace
STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
if not os.environ.get("DB_PATH"):
    os.environ["DB_PATH"] = STAGING_DB

# Abort safety guard: never run against production data/app.db unless ALLOW_PROD_DB=1
resolved_db = os.path.abspath(os.environ.get("DB_PATH", STAGING_DB))
prod_db = os.path.abspath(os.path.join(ROOT_DIR, "data", "app.db"))
if resolved_db == prod_db and os.environ.get("ALLOW_PROD_DB") != "1":
    sys.exit(f"CRITICAL SAFETY ABORT: Script attempted to run against production database ({resolved_db}). Set ALLOW_PROD_DB=1 to override.")

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

STAGING_NAMESPACE = "v2_verbatim"
os.environ["PINECONE_NAMESPACE"] = STAGING_NAMESPACE

import pdf_parser
from cloud_vector_store import CloudVectorStore, PINECONE_INDEX_HOST
import hybrid_search

# Load keys from .env
env_file = os.path.join(ROOT_DIR, ".env")
if os.path.exists(env_file):
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ[k.strip()] = v.strip().strip('"').strip("'")

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
PINECONE_KEY = os.getenv("PINECONE_API_KEY", "")
PINECONE_HOST = os.getenv("PINECONE_INDEX_HOST", PINECONE_INDEX_HOST)

cloud_store = CloudVectorStore(
    gemini_api_key=GEMINI_KEY,
    pinecone_api_key=PINECONE_KEY,
    index_host=PINECONE_HOST
)

TARGET_PDFS = [
    {
        "path": os.path.join(ROOT_DIR, "study_materials", "CA_Inter_English", "CA_Inter_Corporate_Law", "87772bos-aps2160-ch4.pdf"),
        "doc_name": "87772bos-aps2160-ch4.pdf",
        "subject": "CA_Inter_Corporate_Law",
        "course": "CA",
        "level": "Inter"
    },
    {
        "path": os.path.join(ROOT_DIR, "study_materials", "CA_Inter_English", "CA_Inter_Taxation", "87066bos-aps1530-p2b-m1-may2026-ch1.pdf"),
        "doc_name": "87066bos-aps1530-p2b-m1-may2026-ch1.pdf",
        "subject": "CA_Inter_Taxation",
        "course": "CA",
        "level": "Inter"
    }
]

async def ingest_staging():
    print("=" * 65)
    print("  PHASE 2: STAGING VERBATIM INGESTION PIPELINE")
    print(f"  Target Pinecone Namespace: '{STAGING_NAMESPACE}' (STAGING ONLY)")
    print(f"  Target FTS5 Database:      '{STAGING_DB}'")
    print("=" * 65)

    if not cloud_store.is_ready():
        print("[Error]: CloudVectorStore keys not configured!")
        return

    # Ensure FTS5 is initialized
    hybrid_search.init_fts_index(STAGING_DB)

    total_chunks_indexed = 0

    for item in TARGET_PDFS:
        file_path = item["path"]
        doc_name = item["doc_name"]
        subject = item["subject"]
        course = item["course"]
        level = item["level"]

        if not os.path.exists(file_path):
            print(f"[Warning]: File not found: {file_path}")
            continue

        print(f"\n[1/2] Processing '{doc_name}' ({subject})...")
        t0 = time.time()
        total_pages, chunks, needs_ocr = pdf_parser.extract_chunks_from_pdf_stream(
            file_path, doc_name=doc_name, subject=subject, course=course, level=level
        )
        parse_time = round(time.time() - t0, 2)
        print(f"      Parsed {total_pages} pages into {len(chunks)} structural chunks in {parse_time}s.")

        if not chunks:
            print(f"      No chunks extracted from {doc_name}.")
            continue

        print(f"[2/2] Upserting {len(chunks)} chunks to Pinecone namespace '{STAGING_NAMESPACE}' and SQLite FTS5...")
        t1 = time.time()
        # Batch upsert in groups of 25 to respect Gemini embedding rate limits
        batch_size = 25
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i:i + batch_size]
            print(f"      Upserting batch {i//batch_size + 1}/{(len(chunks) + batch_size - 1)//batch_size} ({len(batch)} chunks)...")
            await cloud_store.upsert_chunks(batch, namespace=STAGING_NAMESPACE)

        upsert_time = round(time.time() - t1, 2)
        print(f"      Successfully indexed {len(chunks)} chunks into '{STAGING_NAMESPACE}' in {upsert_time}s.")
        total_chunks_indexed += len(chunks)

    print("\n" + "=" * 65)
    print(f"  STAGING INGESTION COMPLETE: {total_chunks_indexed} total chunks in '{STAGING_NAMESPACE}'")
    print("=" * 65)

if __name__ == "__main__":
    asyncio.run(ingest_staging())
