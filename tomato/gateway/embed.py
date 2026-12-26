"""Turn text into 384 numbers, on our own CPU. No text leaves the server for this."""
import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MAX_CHARS = 400                    # the model reads about 128 tokens and ignores the rest
MAX_WAITING = 16
_pool = ThreadPoolExecutor(2, thread_name_prefix="embed")
_model = None
_waiting = 0
_warming = False


def _run(text: str) -> list[float]:
    global _model
    if _model is None:
        from fastembed import TextEmbedding
        _model = TextEmbedding(MODEL, threads=1, cache_dir=os.environ.get("EMBED_CACHE") or None)
    return next(iter(_model.embed([text]))).tolist()


async def embed(text: str) -> list[float] | None:
    """None when too many are waiting: a slow cache lookup is worse than a miss."""
    global _waiting
    if _warming or _waiting >= MAX_WAITING:
        return None
    _waiting += 1
    try:
        return await asyncio.get_running_loop().run_in_executor(_pool, _run, text)
    finally:
        _waiting -= 1


async def warm() -> None:
    """Load the model at startup. Until it is ready, lookups are plain misses instead of a 10-second wait."""
    global _warming
    _warming = True
    try:
        await asyncio.get_running_loop().run_in_executor(_pool, _run, "warm up")
    finally:
        _warming = False
