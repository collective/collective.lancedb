# Execution providers of the embedding model

What happens when the model is asked to run on a GPU (as `build --provider
cuda` of the vector cache does), and how far the vectors of the GPU and
the CPU differ. The probe is `probes/i_embedding_providers.py`.

## What was measured

- The default model (`intfloat/multilingual-e5-small`, mean pooling,
  normalized afterwards), loaded on the CPU and asking for the GPU.
- 206 paragraphs of this package's documentation (longer than 40
  characters, cut at 1,500), embedded as passages.
- The probe cuts a passage longer than the model takes to fit, since the
  package refuses such a passage; the earlier scripts let the embedding
  library cut it.
- Which execution provider the session runs on, the warnings and errors
  when loading, the passages per second, and the difference between the
  vectors of the GPU and of the CPU.

## Environment

- fastembed 0.9.1. CPU: onnxruntime 1.31.1 (this package's environment),
  4 threads. GPU: onnxruntime-gpu 1.22.0 with its `cuda` and `cudnn`
  extras, in a separate environment, on a consumer GPU of an older
  generation.
- The numbers below were taken on 2026-11-22 with the scripts the probe
  was written from. The probe itself was run again on the CPU with a few
  passages only, to check that it runs to the end; those numbers are not
  given here.

## Result

| Environment and request | Provider of the session | Warnings and errors | Passages per second |
|---|---|---|---|
| GPU build, GPU asked, CUDA libraries loaded first | `CUDAExecutionProvider`, `CPUExecutionProvider` | none | 139.5 (batch 32), 122.7 (batch 256) |
| GPU build, GPU asked, CUDA libraries not found | `CPUExecutionProvider` only | a `RuntimeWarning` that the CUDA provider could not be set; no exception | 11.1 |
| CPU build, GPU asked | - | `ValueError`: the CUDA provider is not available; loading stops | - |
| CPU build, CPU | `CPUExecutionProvider` | none | 11.6 |

- A GPU build whose CUDA libraries are not found falls back to the CPU
  without an exception: only the session's providers show it. The
  package checks them after loading.
- The CUDA libraries that pip installs with the extras were found only
  after `onnxruntime.preload_dlls()`.
- Installing `onnxruntime-gpu` over the `onnxruntime` that fastembed
  depends on replaces the imported module; both remain listed by pip, and
  removing one damages the other. Use a separate environment for the GPU
  build.

Difference between the GPU and the CPU (206 passages, normalized):

| Measure | Value |
|---|---|
| Cosine distance of the same passage, maximum | 1.79e-7 |
| Same, 99th percentile | 1.19e-7 |
| Same, median | 0.0 |
| Largest difference of one component | 9.59e-8 |
| Cosine distance between different passages, minimum | 0.0212 |
| Same, 1st percentile | 0.0784 |

The tolerance of the cache's check (a cosine distance of 1e-4) is about
500 times the largest difference seen, and about 1/200 of the smallest
distance between different passages.

## Not checked

- Other GPU generations and other versions of onnxruntime-gpu.
- Japanese text, and more passages than 206.
- Batch sizes: 32 and 256 gave the same speed on 206 passages.
