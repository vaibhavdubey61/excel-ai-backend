"""
reranker.py — Multi-Provider Reranker for CA AI Coach
======================================================
Supports:
  1. 'local' (Default): Ultra-lightweight CPU ONNX reranker via FlashRank (TinyBERT/MiniLM, ~4MB, zero paid API)
     with overlapping sliding-window scoring to eliminate 512-token truncation blind spots.
  2. 'cohere': Cloud reranking via Cohere Rerank API (requires COHERE_API_KEY, COHERE_RERANKER_MODEL).
  3. 'jina': Cloud reranking via Jina Reranker API (requires JINA_API_KEY, JINA_RERANKER_MODEL).
  4. 'score-passthrough' / fallback: Pure score-based truncation if reranking is disabled or unavailable.

Controlled via environment variables:
  RERANKER_ENABLED=true|false       (default: true)
  RERANKER_PROVIDER=local|cohere|jina|none (default: local)
  RERANKER_MODEL_NAME=ms-marco-TinyBERT-L-2-v2
  RERANK_DENSE_FLOOR=0.62
  JINA_RERANKER_MODEL=jina-reranker-v3
  COHERE_RERANKER_MODEL=rerank-v3.5
"""

import os
import sys
import asyncio
import threading
import re
import structlog
from typing import List, Dict, Any, Optional, Tuple

logger = structlog.get_logger("excel_ai.reranker")

RERANKER_ENABLED = os.getenv("RERANKER_ENABLED", "true").strip().lower() in ("true", "1", "yes")
RERANKER_PROVIDER = os.getenv("RERANKER_PROVIDER", "local").strip().lower()
DEFAULT_MODEL_NAME = os.getenv("FLASHRANK_MODEL", os.getenv("RERANKER_MODEL_NAME", "ms-marco-TinyBERT-L-2-v2"))
MIN_RERANK_SCORE = float(os.getenv("MIN_RERANK_SCORE", "0.01"))
FLASHRANK_MAX_LENGTH = int(os.getenv("FLASHRANK_MAX_LENGTH", "512"))
RERANK_DENSE_FLOOR = float(os.getenv("RERANK_DENSE_FLOOR", "0.62"))
JINA_RERANKER_MODEL = os.getenv("JINA_RERANKER_MODEL", "jina-reranker-v3").strip() or "jina-reranker-v3"
COHERE_RERANKER_MODEL = os.getenv("COHERE_RERANKER_MODEL", "rerank-v3.5").strip() or "rerank-v3.5"

# Max concurrent FlashRank inferences (CPU-bound). Extra requests queue instead of thrashing the CPU.
_RERANK_THREAD_SEMAPHORE = threading.BoundedSemaphore(max(1, int(os.getenv("RERANK_CONCURRENCY", "2"))))


def _fusion_weight() -> float:
    try:
        return max(0.0, float(os.getenv("RERANK_FUSION_WEIGHT", "1.0")))
    except ValueError:
        return 1.0


def _load_malloc_trim():
    """glibc keeps freed heap pages after large ONNX batches; malloc_trim(0) hands them back to the
    OS so RSS does not ratchet up request after request on the 512 MB Render instance."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        return ctypes.CDLL("libc.so.6").malloc_trim
    except Exception:
        return None


_MALLOC_TRIM = _load_malloc_trim()


def _release_memory() -> None:
    if _MALLOC_TRIM is not None:
        try:
            _MALLOC_TRIM(0)
        except Exception:
            pass


def _rerank_batch_size() -> int:
    try:
        return max(1, int(os.getenv("RERANK_BATCH_SIZE", "16")))
    except ValueError:
        return 16


def _run_local_rerank_bounded(ranker, req):
    """Scores passages in small batches. FlashRank otherwise runs every window through ONNX in a
    single batch, and attention memory grows with batch x 512^2: 76 windows peaked at ~330 MB,
    which crashed the 512 MB Render instance. Scores are per-passage, so batching changes nothing."""
    passages = list(req.passages or [])
    size = _rerank_batch_size()
    with _RERANK_THREAD_SEMAPHORE:
        try:
            if len(passages) <= size:
                return ranker.rerank(req)
            out = []
            for i in range(0, len(passages), size):
                out.extend(ranker.rerank(type(req)(query=req.query, passages=passages[i:i + size])))
            return out
        finally:
            _release_memory()


DEFAULT_WINDOW_SIZE = 1000
DEFAULT_WINDOW_OVERLAP = 250


def split_chunk_windows(
    text: str,
    window_size: int = DEFAULT_WINDOW_SIZE,
    overlap: int = DEFAULT_WINDOW_OVERLAP,
) -> List[str]:
    """
    Splits chunks longer than window_size into overlapping windows while preserving any
    leading '[...]' metadata header line on every window so cross-encoder models never
    drop relevant provisions past the 512-token truncation boundary.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= window_size:
        return [cleaned]

    header = ""
    body = cleaned
    header_match = re.match(r"^(\[[^\n\]]+\])(?:\s*\n+|\s+)([\s\S]*)$", cleaned)
    if header_match:
        header = header_match.group(1).strip()
        body = header_match.group(2).strip()

    if not body:
        return [header] if header else []
    if len(body) <= window_size:
        return [f"{header}\n{body}" if header else body]

    step = max(1, window_size - overlap)
    windows: List[str] = []
    pos = 0
    body_len = len(body)
    while pos < body_len:
        end = min(pos + window_size, body_len)
        segment = body[pos:end].strip()
        if segment:
            windows.append(f"{header}\n{segment}" if header else segment)
        if end >= body_len:
            break
        pos += step
    return windows


class CrossEncoderReranker:
    """
    Unified Reranker class maintaining backward compatibility with the existing app.py interface.
    """

    def __init__(
        self,
        enabled: Optional[bool] = None,
        provider: Optional[str] = None,
        model_name: Optional[str] = None,
    ):
        self.enabled = (
            enabled
            if enabled is not None
            else os.getenv("RERANKER_ENABLED", "true").strip().lower() in ("true", "1", "yes")
        )
        self.provider = (
            provider.strip().lower()
            if provider is not None
            else os.getenv("RERANKER_PROVIDER", "local").strip().lower()
        )
        self.min_rerank_score = float(os.getenv("MIN_RERANK_SCORE", str(MIN_RERANK_SCORE)))
        self.max_length = int(os.getenv("FLASHRANK_MAX_LENGTH", str(FLASHRANK_MAX_LENGTH)))
        self.dense_floor = float(os.getenv("RERANK_DENSE_FLOOR", str(RERANK_DENSE_FLOOR)))
        self.cohere_model = os.getenv("COHERE_RERANKER_MODEL", COHERE_RERANKER_MODEL).strip() or "rerank-v3.5"
        self.jina_model = os.getenv("JINA_RERANKER_MODEL", JINA_RERANKER_MODEL).strip() or "jina-reranker-v3"
        if model_name is not None:
            self.model_name = model_name
        elif self.provider == "cohere":
            self.model_name = self.cohere_model
        elif self.provider == "jina":
            self.model_name = self.jina_model
        else:
            self.model_name = os.getenv("FLASHRANK_MODEL", os.getenv("RERANKER_MODEL_NAME", DEFAULT_MODEL_NAME))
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

    def _effective_dense_floor(self) -> float:
        env_val = os.getenv("RERANK_DENSE_FLOOR")
        if env_val is not None and env_val.strip() != "":
            try:
                return float(env_val.strip())
            except ValueError:
                pass
        return self.dense_floor

    def _apply_threshold_with_dense_rescue(
        self,
        reranked_chunks: List[Dict[str, Any]],
        threshold: float,
        top_k: int,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """
        Applies threshold filtering. If all candidates fall below threshold despite strong
        Pinecone dense cosine matches (>= RERANK_DENSE_FLOOR), rescues the top dense candidates
        with a conservative synthetic rerank_score above threshold.
        """
        if threshold <= 0.0:
            return reranked_chunks[:top_k], False

        surviving = [c for c in reranked_chunks if float(c.get("rerank_score", 0.0)) >= threshold]
        if surviving:
            return surviving[:top_k], False

        dense_floor = self._effective_dense_floor()
        dense_candidates = [
            c for c in reranked_chunks
            if (not c.get("fts_rank")) and float(c.get("score", 0.0) or 0.0) >= dense_floor
        ]
        if not dense_candidates:
            return [], False

        dense_candidates.sort(
            key=lambda c: (float(c.get("score", 0.0) or 0.0), float(c.get("rerank_score", 0.0) or 0.0)),
            reverse=True,
        )
        rescued: List[Dict[str, Any]] = []
        for c in dense_candidates[:top_k]:
            copy_c = dict(c)
            dense_s = float(copy_c.get("score", 0.0) or 0.0)
            copy_c["flashrank_raw_score"] = float(copy_c.get("rerank_score", 0.0) or 0.0)
            copy_c["rerank_score"] = round(max(threshold + 0.05, min(0.30, dense_s * 0.28)), 4)
            copy_c["dense_floor_rescue"] = True
            copy_c["reranked"] = True
            rescued.append(copy_c)

        logger.warning(
            "Dense floor safety net rescued candidates dropped by reranker",
            dense_floor_rescue=True,
            dense_floor=dense_floor,
            rescued_count=len(rescued),
            top_dense_score=float(rescued[0].get("score", 0.0)),
            synthetic_rerank_score=float(rescued[0].get("rerank_score", 0.0)),
        )
        return rescued, True

    async def _rerank_via_http(
        self,
        provider_label: str,
        url: str,
        api_key: str,
        model: str,
        query: str,
        filtered_chunks: List[Dict[str, Any]],
        threshold: float,
        top_k: int,
    ) -> Optional[List[Dict[str, Any]]]:
        """Shared HTTP cloud reranker helper for Cohere and Jina endpoints."""
        if not api_key:
            return None
        try:
            import httpx  # noqa: F401
            from http_pool import pooled_client
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            docs = [c.get("content") or c.get("text") or "" for c in filtered_chunks]
            payload = {
                "model": model,
                "query": query,
                "documents": docs,
                "top_n": len(docs),
            }
            async with pooled_client(timeout=10.0) as client:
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
                    result, _ = self._apply_threshold_with_dense_rescue(reranked_chunks, threshold, top_k)
                    return result
                logger.warning(
                    f"{provider_label} API returned non-200 status, falling back to passthrough",
                    status_code=resp.status_code,
                )
        except Exception as err:
            logger.warning(f"{provider_label} API rerank warning, falling back to passthrough", error=str(err))
        return None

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
        Filters by min_rerank_score after reranking, with a dense-score safety net.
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
        if not filtered_chunks:
            return []
        if min_rerank_score is not None:
            threshold = min_rerank_score
        elif min_score is not None:
            threshold = min_score
        else:
            threshold = self.min_rerank_score

        if not self.enabled or not query:
            return self._passthrough_sort(filtered_chunks, top_k, threshold)

        # Provider 1: Local FlashRank with overlapping sliding windows
        if self.provider == "local" and self._local_ranker is not None:
            try:
                from flashrank import RerankRequest
                passages: List[Dict[str, Any]] = []
                win_to_parent: Dict[int, int] = {}
                win_idx = 0
                for parent_idx, c in enumerate(filtered_chunks):
                    body = c.get("content") or c.get("text") or ""
                    windows = split_chunk_windows(body, window_size=DEFAULT_WINDOW_SIZE, overlap=DEFAULT_WINDOW_OVERLAP)
                    for win_text in windows:
                        passages.append({"id": win_idx, "text": win_text})
                        win_to_parent[win_idx] = parent_idx
                        win_idx += 1

                if not passages:
                    return []

                req = RerankRequest(query=query, passages=passages)
                # CPU-bound ONNX inference: run off the event loop so other students' requests keep flowing.
                ranked_items = await asyncio.to_thread(_run_local_rerank_bounded, self._local_ranker, req)

                max_scores: Dict[int, float] = {}
                for item in ranked_items:
                    wid = int(item["id"])
                    parent_idx = win_to_parent.get(wid)
                    if parent_idx is None:
                        continue
                    score_val = float(item["score"])
                    if parent_idx not in max_scores or score_val > max_scores[parent_idx]:
                        max_scores[parent_idx] = score_val

                # Rank-level blend of the cross-encoder order with the upstream (dense + BM25 RRF) order.
                # The small CPU cross-encoder alone confuses look-alike topics across subjects
                # (e.g. "deferred tax" vs Income-tax chunks); upstream fusion order carries that signal.
                fusion_w = _fusion_weight()
                ce_order = sorted(max_scores.items(), key=lambda kv: kv[1], reverse=True)
                ce_rank = {pidx: r for r, (pidx, _) in enumerate(ce_order, start=1)}
                k_rrf = 60.0

                def _blended(pidx: int) -> float:
                    return 1.0 / (k_rrf + ce_rank[pidx]) + fusion_w * (1.0 / (k_rrf + pidx + 1))

                reranked_chunks: List[Dict[str, Any]] = []
                for parent_idx in sorted(max_scores.keys(), key=_blended, reverse=True):
                    orig_chunk = dict(filtered_chunks[parent_idx])
                    orig_chunk["rerank_score"] = max_scores[parent_idx]
                    orig_chunk["blended_rank_score"] = round(_blended(parent_idx), 6)
                    orig_chunk["reranked"] = True
                    reranked_chunks.append(orig_chunk)

                result, rescued_flag = self._apply_threshold_with_dense_rescue(reranked_chunks, threshold, top_k)
                logger.info(
                    "Local FlashRank reranker applied",
                    query_preview=query[:60],
                    candidates_in=len(filtered_chunks),
                    windows_scored=len(passages),
                    chunks_out=len(result),
                    top_rerank_score=float(result[0].get("rerank_score", 0.0)) if result else 0.0,
                    dense_floor_rescue=rescued_flag,
                )
                return result
            except Exception as e:
                logger.warning("FlashRank rerank error, falling back to vector score ordering", error=str(e))
                return self._passthrough_sort(filtered_chunks, top_k, threshold)

        # Providers 2 & 3: Cloud Rerank APIs (Cohere / Jina)
        cloud_configs = {
            "cohere": (
                "Cohere",
                "https://api.cohere.com/v2/rerank",
                os.getenv("COHERE_API_KEY", ""),
                os.getenv("COHERE_RERANKER_MODEL", self.cohere_model).strip() or self.cohere_model,
            ),
            "jina": (
                "Jina",
                "https://api.jina.ai/v1/rerank",
                os.getenv("JINA_API_KEY", ""),
                os.getenv("JINA_RERANKER_MODEL", self.jina_model).strip() or self.jina_model,
            ),
        }
        if self.provider in cloud_configs:
            label, url, api_key, model = cloud_configs[self.provider]
            cloud_res = await self._rerank_via_http(
                provider_label=label,
                url=url,
                api_key=api_key,
                model=model,
                query=query,
                filtered_chunks=filtered_chunks,
                threshold=threshold,
                top_k=top_k,
            )
            if cloud_res is not None:
                return cloud_res

        # Default Fallback: Score Passthrough
        return self._passthrough_sort(filtered_chunks, top_k, threshold)

    def _passthrough_sort(self, chunks: List[Dict[str, Any]], top_k: int, min_rerank_score: Optional[float] = None) -> List[Dict[str, Any]]:
        """Sorts by upstream dense/TF-IDF score."""
        sorted_chunks = sorted(
            [dict(c) for c in chunks],
            key=lambda c: float(c.get("score", c.get("relevance_score", 0.0))),
            reverse=True,
        )
        for c in sorted_chunks:
            c.setdefault("original_score", float(c.get("score", c.get("relevance_score", 0.0))))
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
