# Native video v7 cross-platform protocol

> Historical v7 protocol record only. The Windows CUDA adapter is implemented,
> and v8 behavior is authoritative in `README.md`, `CLAUDE.md`,
> `config/windows_runtime.json`, and the current Python contract. Do not use
> the v7 defaults below to start a new Windows run.

This document freezes the data contract shared by the accepted Mac MLX backend and the later Windows CUDA backend. The Windows adapter is not implemented in this workspace.

## Shared inputs

Every clip attempt records:

- source root logical ID and relative path
- source SHA-256, byte size and duration
- canonical chunk plan JSON and its SHA-256
- prompt contract SHA-256 and schema SHA-256
- model ID and exact revision for each role
- fps, max tokens, temperature and thinking mode
- decoder policy, model input maximum edge and decoded pixel SHA-256
- backend entrypoint, backend version and Python version

The host root path is a mapping in `source_roots`. It is not part of clip identity. A copied database can therefore map the same logical root to a different host path without changing the clip ID.

## Execution state

The SQLite order is:

```text
source_roots
  -> native_video_attempts
    -> native_video_chunks
      -> native_video_runs
        -> native_video_reports
          -> native_video_segments and native_video_conflicts
```

`native_video_chunks` are source intervals used for execution. `native_video_segments` are semantic intervals returned after model review. They are different records.

An attempt is resumable only when source identity, model revisions, prompt and schema hashes, runtime values, backend version and chunk plan hash all match. Resume inspects the selected attempt only. Historical runs do not affect the cache decision.

The final report also stores a review-policy SHA-256. A policy change reuses valid model runs but recomputes conflicts, aggregation and final status.

## Model passes

The roles are fixed:

1. Qwen reads every chunk as generator A.
2. Gemma reads every chunk as blind reviewer B without A in its prompt.
3. Gemma reads every chunk again as adjudicator C after A and B are committed.

Each pass may use one persistent worker. A worker reads JSONL requests and returns JSONL responses with request ID, clip ID, chunk ID, source SHA-256, plan SHA-256, model revision, runtime config, output and error fields.

The Mac worker reads the requested interval from the original video into memory and passes a numpy video array to MLX-VLM. It does not create JPEG, PNG or derived chunk video files.

The accepted plan uses 2 fps, 10-second chunks, 2-second overlap and midpoint overlap ownership. Mac defaults to a 1280-pixel maximum edge. The Windows 5080 adapter should begin at 1920 and keep it in the run fingerprint.

For each chunk, A, B and C must match on sample count, timestamps, fps, dimensions, sample-plan SHA-256 and decoded-pixel SHA-256. Pixel equality is required within one machine attempt, not between Mac and Windows decoders.

## Status rules

The Python layer owns time conversion, range checks, overlap merging and conflicts. It adds the chunk start time to local model ranges and rejects out-of-bounds values.

The automatic statuses are:

- `unverified` when any required chunk or role is missing or invalid
- `rejected_machine_conflict` when a hard conflict remains
- `needs_review` when a soft conflict or unresolved ambiguity remains
- `machine_reviewed` when all required chunks are complete and no conflict remains
- `verified` is never written by the automatic v7 pipeline

## Platform boundary

Mac owns the MLX-VLM runner and its local model snapshots. Windows must provide a separate CUDA runner. Windows cannot inherit a Mac canary result just because the model ID is the same.

Both platforms must independently pass the v3 canary MP4 2/2 for Qwen and 2/2 for Gemma, plus contract, chunk-plan, migration, blind-review isolation, pixel-receipt and interrupted-resume tests before their backend is used for a production workflow.

Formal v6 tables remain unchanged. The v7 experiment must be selected explicitly, and the v6 startup path remains the default.

The Windows implementation checklist is in `WINDOWS_RTX5080_NATIVE_VIDEO_V7_DEPLOYMENT.md`.
