"""Probe I: the execution provider of the embedding model, as used to
build the vector cache.

Loads the default model through the package's own provider, on the CPU or
asking for the GPU (``--provider cuda``, as ``build --provider cuda``
does), and embeds paragraphs of the package's documentation:

- which execution provider the loaded model runs on, or why it could not
  be loaded (an ONNX Runtime without a GPU build refuses the GPU; a GPU
  build whose CUDA libraries are not found falls back to the CPU);
- how many passages per second it embeds (passages longer than the model
  takes are cut to fit first, since the package refuses them);
- with ``--compare``, the difference between the vectors of two runs (the
  cosine distance per passage: maximum, 99th percentile, median), and the
  cosine distance between different passages, to compare with.

The vectors of a run are saved with ``--save`` (a ``.npy`` file) for the
comparison. ``--compare`` checks only that the two arrays have the same
shape: compare only two runs made from the same checkout, model,
tokenizer and order of passages. The model files must be there already
(nothing is downloaded): set ``FASTEMBED_CACHE_PATH`` as for
``make test-model``. Run it in the package's environment with the
``vector`` extra; for the GPU, in a separate environment where
``onnxruntime-gpu`` was installed after the package:

    .venv/bin/python probes/i_embedding_providers.py --provider cpu --save cpu.npy
    gpu-env/bin/python probes/i_embedding_providers.py --provider cuda --save gpu.npy
    .venv/bin/python probes/i_embedding_providers.py --compare cpu.npy gpu.npy
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from common import write_result

DOCS = Path(__file__).resolve().parents[1] / "docs"


def passages(limit: int) -> list[str]:
    """Paragraphs of the documentation longer than 40 characters, cut at
    1,500, in a fixed order."""
    found = []
    for path in sorted(DOCS.glob("*.md")):
        for paragraph in path.read_text(encoding="utf-8").split("\n\n"):
            text = " ".join(paragraph.split())
            if len(text) > 40:
                found.append(text[:1500])
    return found[:limit]


def embed(provider_name: str, limit: int, save: Path | None) -> dict[str, Any]:
    from collective.lancedb.embedding.models import DEFAULT_MODEL
    from collective.lancedb.embedding.provider import EmbeddingUnavailable
    from collective.lancedb.embedding.provider import FastEmbedProvider
    from collective.lancedb.embedding.provider import resolve_spec
    from collective.lancedb.embedding.provider import runtime_version

    texts = passages(limit)
    result: dict[str, Any] = {
        "requested": provider_name,
        "model": DEFAULT_MODEL,
        "onnxruntime": runtime_version(),
        "passages": len(texts),
    }
    provider = FastEmbedProvider(
        resolve_spec(DEFAULT_MODEL),
        threads=4,
        allow_download=False,
        gpu=provider_name == "cuda",
    )
    try:
        provider.preload()
    except EmbeddingUnavailable as exc:
        result["loaded"] = False
        result["reason"] = exc.reason
        result["detail"] = exc.detail[:200]
        return result
    result["loaded"] = True
    result["execution"] = provider.execution()
    # The package refuses a passage longer than the model takes: cut the
    # long ones to fit, from the end.
    budget = provider.passage_budget()
    cut = 0
    for index, text in enumerate(texts):
        while provider.count(text) > budget:
            text = text[: int(len(text) * 0.9)]
        if text != texts[index]:
            texts[index] = text
            cut += 1
    result["passages_cut_to_fit"] = cut
    started = time.perf_counter()
    vectors = np.asarray(provider.embed_passages(texts), dtype=np.float32)
    seconds = time.perf_counter() - started
    result["seconds"] = round(seconds, 2)
    result["passages_per_second"] = round(len(texts) / seconds, 1)
    if save is not None:
        np.save(save, vectors)
    return result


def compare(first: Path, second: Path) -> dict[str, Any]:
    a, b = np.load(first), np.load(second)
    if a.shape != b.shape:
        raise SystemExit(f"the runs differ in shape: {a.shape} and {b.shape}")
    same = 1.0 - np.sum(a * b, axis=1)
    between = 1.0 - a @ a.T
    others = between[~np.eye(len(a), dtype=bool)]
    return {
        "passages": len(a),
        "same_passage_cosine_distance": {
            "max": float(same.max()),
            "p99": float(np.quantile(same, 0.99)),
            "median": float(np.median(same)),
        },
        "largest_component_difference": float(np.abs(a - b).max()),
        "different_passages_cosine_distance": {
            "min": float(others.min()),
            "p01": float(np.quantile(others, 0.01)),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--limit", type=int, default=206)
    parser.add_argument("--save", type=Path)
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("FIRST", "SECOND"))
    parser.add_argument("--no-write", action="store_true", help="print only")
    args = parser.parse_args()
    if args.compare:
        result = {"compare": compare(*args.compare)}
        name = "i-embedding-providers-compare"
    else:
        result = embed(args.provider, args.limit, args.save)
        name = f"i-embedding-providers-{args.provider}"
    if args.no_write:
        print(result)
    else:
        write_result(name, result)


if __name__ == "__main__":
    main()
