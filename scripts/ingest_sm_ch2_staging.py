#!/usr/bin/env python3
"""
scripts/ingest_sm_ch2_staging.py

Ingests ONLY CA Inter Strategic Management Chapter 2 PDF into Pinecone namespace 'v2-ca-inter'
and data/app_staging.db chunk_fts.
NEVER touches production data/app.db or production Pinecone namespaces.
"""
import os
import sys
import asyncio

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Force isolated staging DB and staging namespace
STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
os.environ["DB_PATH"] = STAGING_DB

resolved_db = os.path.abspath(os.environ.get("DB_PATH", STAGING_DB))
prod_db = os.path.abspath(os.path.join(ROOT_DIR, "data", "app.db"))
if resolved_db == prod_db:
    sys.exit("CRITICAL SAFETY ABORT: Refusing to run against production database data/app.db!")

STAGING_NAMESPACE = "v2-ca-inter"
os.environ["PINECONE_NAMESPACE"] = STAGING_NAMESPACE

# Load keys from .env
env_file = os.path.join(ROOT_DIR, ".env")
if os.path.exists(env_file):
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ[k.strip()] = v.strip().strip('"').strip("'")

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

import pdf_parser
from cloud_vector_store import CloudVectorStore, PINECONE_INDEX_HOST
import hybrid_search

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
PINECONE_KEY = os.getenv("PINECONE_API_KEY", "")
PINECONE_HOST = os.getenv("PINECONE_INDEX_HOST", PINECONE_INDEX_HOST)

cloud_store = CloudVectorStore(
    gemini_api_key=GEMINI_KEY,
    pinecone_api_key=PINECONE_KEY,
    index_host=PINECONE_HOST
)

TARGET_PDF = {
    "path": os.path.join(ROOT_DIR, "study_materials", "CA_Inter_English", "CA_Inter_Financial_Management", "87996bos-aps2213-ch2.pdf"),
    "doc_name": "87996bos-aps2213-ch2.pdf",
    "subject": "Strategic Management",
    "course": "CA",
    "level": "Inter"
}

async def run_ingest():
    print("=" * 65)
    print("  INGESTING CA INTER STRATEGIC MANAGEMENT CH 2 INTO STAGING")
    print(f"  Target Pinecone Namespace: '{STAGING_NAMESPACE}'")
    print(f"  Target FTS5 Database:      '{STAGING_DB}'")
    print("=" * 65)

    if not cloud_store.is_ready():
        print("[Error]: CloudVectorStore keys not configured!")
        return

    # Ensure FTS5 is initialized
    hybrid_search.init_fts_index(STAGING_DB)

    file_path = TARGET_PDF["path"]
    doc_name = TARGET_PDF["doc_name"]
    subject = TARGET_PDF["subject"]
    course = TARGET_PDF["course"]
    level = TARGET_PDF["level"]

    print(f"\nProcessing {doc_name}...")
    total_pages, chunks, needs_ocr = pdf_parser.extract_chunks_from_pdf_stream(
        pdf_source=file_path,
        doc_name=doc_name,
        subject=subject,
        course=course,
        level=level
    )
    print(f"Extracted {len(chunks)} chunks across {total_pages} pages (needs_ocr={needs_ocr})")

    # Confirm the target global chunk exists and has all 9 bullets
    target_chunks = [c for c in chunks if "Why do businesses go global" in c.get("content", "")]
    if not target_chunks:
        raise Exception("Target chunk 'Why do businesses go global?' not found in extracted chunks!")
    target_chunk = target_chunks[0]
    bullet_count = target_chunk["content"].count("♦")
    print(f"Verified target chunk: section='{target_chunk.get('section_or_standard')}', bullets={bullet_count}, pages={target_chunk.get('page_start')}-{target_chunk.get('page_end')}")
    if bullet_count != 9:
        raise Exception(f"Expected 9 bullets in target chunk, found {bullet_count}!")

    # Upsert to Pinecone staging namespace
    print(f"\nUpserting {len(chunks)} chunks to Pinecone namespace '{STAGING_NAMESPACE}'...")
    res = await cloud_store.upsert_chunks(chunks, namespace=STAGING_NAMESPACE)
    print(f"Pinecone upsert complete: {res}")

    # Index into staging SQLite FTS5
    print(f"\nIndexing into staging SQLite FTS5 table 'chunk_fts' in {STAGING_DB}...")
    hybrid_search.index_chunks(chunks, namespace=STAGING_NAMESPACE, db_path=STAGING_DB)
    print("FTS5 indexing complete!")

    print("\nSUCCESS: SM Chapter 2 ingested into v2-ca-inter staging namespace and app_staging.db!")

if __name__ == "__main__":
    asyncio.run(run_ingest())
