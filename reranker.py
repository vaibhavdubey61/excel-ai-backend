"""
reranker.py — Multi-Provider Reranker for CA AI Coach
======================================================
Supports:
  1. 'local' (Default): Ultra-lightweight CPU ONNX reranker via FlashRank (TinyBERT/MiniLM, ~4MB, zero paid API).
  2. 'cohere': Cloud reranking via Cohere Rerank API (requires COHERE_API_KEY).
  3. 'jina': Cloud reranking via Jina Reranker API (requires JINA_API_KEY).
  4. 'score-passthrough' / fallback: Pure score-based truncation if reranking is disabled or unavailable.

Controlled via environment variables:
  RERANKER_ENABLED=true|false       (default: true)
  RERANKER_PROVIDER=local|cohere|jina|none (default: local)
  RERANKER_MODEL_NAME=ms-marco-TinyBERT-L-2-v2
"""

import os
import structlog
from typing import List, Dict, Any, Optional

logger = structlog.get_logger("excel_ai.reranker")

RERANKER_ENABLED = os.getenv("RERANKER_ENABLED", "true").strip().lower() in ("true", "1", "yes")
RERANKER_PROVIDER = os.getenv("RERANKER_PROVIDER", "local").strip().lower()
DEFAULT_MODEL_NAME = os.getenv("FLASHRANK_MODEL", os.getenv("RERANKER_MODEL_NAME", "ms-marco-TinyBERT-L-2-v2"))
MIN_RERANK_SCORE = float(os.getenv("MIN_RERANK_SCORE", "0.01"))
FLASHRANK_MAX_LENGTH = int(os.getenv("FLASHRANK_MAX_LENGTH", "512"))


class CrossEncoderReranker:
    """
    Unified Reranker class maintaining backward compatibility with the existing app.py interface.
    """

    def __init__(self):
        self.enabled = RERANKER_ENABLED
        self.provider = RERANKER_PROVIDER
        self.model_name = DEFAULT_MODEL_NAME
        self.min_rerank_score = MIN_RERANK_SCORE
        self.max_length = FLASHRANK_MAX_LENGTH
        self._local_ranker = None

        if self.enabled and self.provider == "local":
            try:
                from flashrank import Ranker
                self._local_ranker = Ranker(
                    model_name=self.model_name,
                    cache_dir=os.path.join(os.path.expanduser("~"), ".cache", "flashrank"),
                    max_length=self.max_length
                )
                logger.info("FlashRank local CPU reranker loaded successfully", model=self.model_name, max_length=self.max_length)
            except Exception as e:
                logger.warning("FlashRank initialization notice, will use score-passthrough fallback", error=str(e))
                self._local_ranker = None

    def is_available(self) -> bool:
        """Returns True if reranking is enabled and provider is operational."""
        if not self.enabled:
            return False
        if self.provider == "local":
            return self._local_ranker is not None
        if self.provider in ("cohere", "jina"):
            return True
        return False

    async def rerank(
        self,
        query: str,
        chunks: List[Dict[str, Any]],
        top_k: int = 6,
        min_score: Optional[float] = None,
        min_rerank_score: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """
        Reranks retrieved candidate chunks using the configured provider.
        Does NOT pre-filter candidates before reranking so fusion candidates are evaluated.
        Filters by min_rerank_score after reranking.
        """
        if not chunks:
            return []

        # Defensively filter out any junk/TOC chunks from candidate pool
        from hybrid_search import is_toc_or_junk_chunk
        clean_chunks = []
        for c in chunks:
            doc_name = c.get("doc_name") or c.get("source_file") or ""
            content = c.get("content") or c.get("text") or ""
            is_junk, reason = is_toc_or_junk_chunk(doc_name, content)
            if not is_junk:
                clean_chunks.append(c)

        filtered_chunks = clean_chunks
        threshold = min_rerank_score if min_rerank_score is not None else self.min_rerank_score

        if not self.enabled or not query:
            return self._passthrough_sort(filtered_chunks, top_k, threshold)

        # Provider 1: Local FlashRank
        if self.provider == "local" and self._local_ranker is not None:
            try:
                from flashrank import RerankRequest
                passages = []
                for idx, c in enumerate(filtered_chunks):
                    body = c.get("content") or c.get("text") or ""
                    passages.append({"id": idx, "text": body[:2500]})

                req = RerankRequest(query=query, passages=passages)
                ranked_items = self._local_ranker.rerank(req)

                reranked_chunks = []
                for item in ranked_items:
                    orig_chunk = dict(filtered_chunks[item["id"]])
                    orig_chunk["rerank_score"] = float(item["score"])
                    orig_chunk["reranked"] = True
                    reranked_chunks.append(orig_chunk)

                if threshold > 0.0:
                    reranked_chunks = [c for c in reranked_chunks if float(c.get("rerank_score", 0.0)) >= threshold]

                result = reranked_chunks[:top_k]
                logger.info(
                    "Local FlashRank reranker applied",
                    query_preview=query[:60],
                    candidates_in=len(filtered_chunks),
                    chunks_out=len(result),
                    top_rerank_score=float(result[0].get("rerank_score", 0.0)) if result else 0.0,
                )
                return result
            except Exception as e:
                logger.warning("FlashRank rerank error, falling back to vector score ordering", error=str(e))
                return self._passthrough_sort(filtered_chunks, top_k, threshold)

        # Provider 2: Cohere Rerank API
        if self.provider == "cohere":
            cohere_key = os.getenv("COHERE_API_KEY", "")
            if cohere_key:
                try:
                    import httpx
                    url = "https://api.cohere.com/v2/rerank"
                    headers = {
                        "Authorization": f"Bearer {cohere_key}",
                        "Content-Type": "application/json"
                    }
                    docs = [c.get("content") or c.get("text") or "" for c in filtered_chunks]
                    payload = {
                        "model": "rerank-v3.5",
                        "query": query,
                        "documents": docs,
                        "top_n": top_k
                    }
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        resp = await client.post(url, headers=headers, json=payload)
                        if resp.status_code == 200:
                            data = resp.json()
                            reranked_chunks = []
                            for res in data.get("results", []):
                                idx = res["index"]
                                orig_chunk = dict(filtered_chunks[idx])
                                orig_chunk["rerank_score"] = float(res["relevance_score"])
                                orig_chunk["reranked"] = True
                                reranked_chunks.append(orig_chunk)
                            if threshold > 0.0:
                                reranked_chunks = [c for c in reranked_chunks if float(c.get("rerank_score", 0.0)) >= threshold]
                            return reranked_chunks[:top_k]
                except Exception as cohere_err:
                    logger.warning("Cohere API rerank warning, falling back to passthrough", error=str(cohere_err))

        # Provider 3: Jina Rerank API
        if self.provider == "jina":
            jina_key = os.getenv("JINA_API_KEY", "")
            if jina_key:
                try:
                    import httpx
                    url = "https://api.jina.ai/v1/rerank"
                    headers = {
                        "Authorization": f"Bearer {jina_key}",
                        "Content-Type": "application/json"
                    }
                    docs = [c.get("content") or c.get("text") or "" for c in filtered_chunks]
                    payload = {
                        "model": "jina-reranker-v2-base-multilingual",
                        "query": query,
                        "documents": docs,
                        "top_n": top_k
                    }
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        resp = await client.post(url, headers=headers, json=payload)
                        if resp.status_code == 200:
                            data = resp.json()
                            reranked_chunks = []
                            for res in data.get("results", []):
                                idx = res["index"]
                                orig_chunk = dict(filtered_chunks[idx])
                                orig_chunk["rerank_score"] = float(res["relevance_score"])
                                orig_chunk["reranked"] = True
                                reranked_chunks.append(orig_chunk)
                            if threshold > 0.0:
                                reranked_chunks = [c for c in reranked_chunks if float(c.get("rerank_score", 0.0)) >= threshold]
                            return reranked_chunks[:top_k]
                except Exception as jina_err:
                    logger.warning("Jina API rerank warning, falling back to passthrough", error=str(jina_err))

        # Default Fallback: Score Passthrough
        return self._passthrough_sort(filtered_chunks, top_k, threshold)

    def _passthrough_sort(self, chunks: List[Dict[str, Any]], top_k: int, min_rerank_score: Optional[float] = None) -> List[Dict[str, Any]]:
        """Sorts by upstream dense/TF-IDF score."""
        sorted_chunks = sorted(
            chunks,
            key=lambda c: float(c.get("score", c.get("relevance_score", 0.0))),
            reverse=True,
        )
        for c in sorted_chunks:
            if "rerank_score" not in c:
                c["rerank_score"] = float(c.get("score", c.get("relevance_score", 0.0)))
            c["reranked"] = False
        if min_rerank_score is not None and min_rerank_score > 0.0:
            sorted_chunks = [c for c in sorted_chunks if float(c.get("rerank_score", 0.0)) >= min_rerank_score]
        return sorted_chunks[:top_k]


_reranker_instance: Optional[CrossEncoderReranker] = None

def get_reranker() -> CrossEncoderReranker:
    """Returns the global singleton CrossEncoderReranker instance."""
    global _reranker_instance
    if _reranker_instance is None:
        _reranker_instance = CrossEncoderReranker()
    return _reranker_instance

async def rerank(
    query: str,
    chunks: List[Dict[str, Any]],
    top_k: int = 6,
    min_score: Optional[float] = None,
    min_rerank_score: Optional[float] = None
) -> List[Dict[str, Any]]:
    """Module-level convenience function for reranking chunks."""
    return await get_reranker().rerank(
        query=query,
        chunks=chunks,
        top_k=top_k,
        min_score=min_score,
        min_rerank_score=min_rerank_score
    )

def is_available() -> bool:
    """Module-level convenience function for checking reranker readiness."""
    return get_reranker().is_available()
