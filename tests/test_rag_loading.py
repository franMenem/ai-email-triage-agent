"""
The embedding model takes about 1 GB and the tools run in threads: emails handled
at the same time must share one copy of it, and one index.
"""

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

from agent import rag

THREADS = 8


def test_simultaneous_searches_load_the_model_and_build_the_index_once(monkeypatch):
    loads, encoded = [], []

    class FakeModel:
        def __init__(self, name):
            loads.append(name)
            time.sleep(0.05)  # long enough for every thread to arrive meanwhile

        def encode(self, text):
            encoded.append(text)
            return SimpleNamespace(tolist=lambda: [1.0, 0.0])

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=FakeModel),
    )
    monkeypatch.setattr(rag, "_model", None)
    monkeypatch.setattr(rag, "_faq_index", None)
    start = Barrier(THREADS)

    def search(_):
        start.wait()
        return rag.search_docs("open?", rag.faq_index(), rag.FAQ_DOCS)

    with ThreadPoolExecutor(THREADS) as pool:
        results = list(pool.map(search, range(THREADS)))

    assert loads == [rag.MODEL_NAME]
    assert len(encoded) == len(rag.FAQ_DOCS) + THREADS  # the index once + each query
    assert all(r == results[0] and r for r in results)
