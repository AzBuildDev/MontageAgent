# Montage Agent

Montage Agent is a local-first macOS editing application for DaVinci Resolve.
It can turn an idea, a reference video, or a read-only personal-footage index
into a reviewable edit plan and a controlled Resolve timeline operation.

The repository is Mac-first. A separate Windows indexer supplies footage
indexes through the frozen contract in `contracts/CONTRACT_SET.json`.
Windows provides semantic evidence. Mac is the primary editing side and never
rewrites an accepted Windows database.

## Releases

Version 12.2 Beta adds an adjustable source panel, a one-sentence editing form, a production stage strip, and a two-position music control. The Beta is intended for testing the new Mac workspace.

[12.1.1 stable source](https://github.com/AzBuildDev/MontageAgent/releases/tag/v12.1.1) · [12.2 Beta source](https://github.com/AzBuildDev/MontageAgent/releases/tag/v12.2.0-beta.1)

Build the macOS app from the source steps below. Apple Developer ID signing and notarization apply to separately distributed macOS app builds. The Windows footage indexer is developed separately. Its exchange contracts and the Mac-side importer are included here.

[Watch the workspace demo](https://github.com/AzBuildDev/MontageAgent/releases/download/v12.2.0-beta.1/MontageAgent-12.2.0-beta.1-demo.gif) · [Stable documentation](https://github.com/AzBuildDev/MontageAgent/tree/main/docs)

## Current editing routes

- Create: plan from a written idea and the footage that is actually available.
- Discover: propose directions supported by a read-only semantic index.
- Remake: reproduce the structure and rhythm of a reviewed reference with different footage.
- Hybrid: combine an idea, a reference and available footage under explicit priorities.

Production execution is currently open for `story_montage`, `talking_head` and
`clip_factory`. Other profiles may be planned but are not presented as finished
production workflows.

## How the pieces fit

The SwiftUI app owns chat, run state, candidate review and approval boundaries.
Python produces deterministic artifacts and runs the local visual-review jobs.
Claude CLI is the text agent and MCP client. DaVinci Resolve remains the only
production timeline.

The current development policy accepts existing footage semantics and prefers
a genuine Qwen 4B result when available. It does not require a new dual-model
semantic review before editing, and never relabels another model's output as
4B. New reference analysis and task-bound picture checks remain separate.
The optional legacy local review pipeline uses
`mlx-community/Qwen3.5-9B-MLX-4bit` and
`mlx-community/gemma-4-12B-it-4bit`. Model weights, source media, extracted
frames and semantic databases are not included in this repository.

## Requirements

- macOS 14 or later
- Xcode 26 or later (macOS 26 SDK)
- Python 3.11 or later
- Node.js 18.17 or later
- DaVinci Resolve with local scripting enabled
- Claude CLI runtime installed, with the selected API provider configured. The current candidate uses DeepSeek API configuration; this does not imply a separate Claude account sign-in.
- FFmpeg and ffprobe on `PATH`
- Apple Silicon for the current MLX visual pipeline

The app does not use Blackmagic Cloud and does not upload source media to a
DaVinci service.

## Source setup

From a clean checkout:

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/python -m pip install -r requirements-macos-app.txt
npm --prefix vendor/davinci-resolve-mcp ci
./.venv/bin/python scripts/configure_montage_workspace.py --workspace "$PWD"
swift test --package-path macos/MontageAgent
./scripts/build_macos_app.sh
```

The current compatibility target is DaVinci Resolve Studio 21.1. Local
connections use Resolve's normal local discovery and do not set
`RESOLVE_SCRIPT_HOST`.

The configuration command creates `.claude/montage-mcp.json` and
`.claude/settings.local.json` with paths for the current checkout. Both files
are machine-local and ignored by Git. Use `--resolve-script-host` only when the
MCP should connect to an intentional remote Resolve instance.

Open `dist/Montage Agent.app`, then check Settings. The workspace should point
to the checkout, Python to `.venv/bin/python`, the run root to
`.montage-agent-runs`, and Claude CLI to the discovered executable. All four
paths can be changed in the app.

App setup is described in [docs/macos-app.md](docs/macos-app.md). The Windows index format is described in [the retrieval handoff guide](docs/native-video-v9-r2/MAC_HANDOFF_README.md).

The App's primary workflows are idea-driven editing and reference-driven
editing. The workbench connects picture checks, independent style/music
versions, local soundtrack preparation/import and final export/playback. Music
can come from the local recommended library, a user file, or explicitly
authorized audio from the task's bound reference. Reference transfer supports
measured timing, limited SDR palette and optional static matte layouts; uniform
16:9 is the default. Arbitrary transitions, speed ramps and full look equivalence
are not promised. Subtitles and end tags are optional.

Software release acceptance is separate from an editorial approval of a film.
Installing a tested App does not require endorsing a demonstration soundtrack,
and a software release never silently approves an unreviewed output.

## Contracts and Windows integration

Run this before delivering either platform:

```bash
python3 scripts/verify_contract_set.py
```

`montage-cross-platform-contract-1` freezes the database, retrieval and
artifact files used between Mac and Windows. A breaking change requires a new
major contract. Updating a hash without a deliberate contract release is not a
valid fix.

## Privacy and generated data

The repository does not contain footage, model weights, databases or run
receipts. A working checkout creates these local directories:

```text
.montage-agent-runs/
semantic_databases/
work/
dist/
```

Keep those directories out of bug reports. Share a minimal redacted receipt or
synthetic fixture when reporting a contract problem.

## Status

The macOS source can be built locally, and this repository includes Python, Swift and contract tests. Live Resolve acceptance requires a local Resolve installation and footage you can use for testing.

## License

Montage Agent is licensed under Apache-2.0. Modified DaVinci Resolve MCP source
is included under its MIT license. Optional tools and model downloads keep
their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Current App candidates carry the closed license list from
`packaging/app-license-files.txt`; this preserves notices but does not replace
the outstanding public-distribution review of the external OpenMontage
AGPL-3.0 integration. `scripts/montage_distribution_sbom.py` creates a
deterministic CycloneDX 1.6 candidate inventory from a verified release and,
when supplied, that installed version's validated Python and Node receipts. It
keeps unproved runtime, legal, signing, notarization and clean-machine gates
explicit.
