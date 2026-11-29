---
name: resolve-agent-editor
description: Run the local evidence-bound Montage Agent workflow for reference remakes, idea-driven edits, indexed-footage discovery, hybrid edits, candidate review, and guarded DaVinci Resolve execution. Use whenever the user asks to understand footage, plan or edit a video, reproduce a reference style, recommend a story from the Windows semantic index, or inspect/control Resolve.
---

# Resolve Agent Editor

Read the canonical skill at
`../../../.agents/skills/resolve-agent-editor/SKILL.md` completely before taking
action. Resolve every relative reference from that canonical skill's directory,
and follow its evidence, approval, source-media, database, cloud, and Resolve
safety boundaries.

## Product routing

Route through the four Montage Agent entries: `create`, `discover`, `remake`,
and `hybrid`. Only `story_montage`, `talking_head`, and `clip_factory` are
production-open; the other five profiles are planning-only/future. Windows is
the read-only producer of semantic evidence and this Mac is the primary
editing side. Building a local semantic index is an explicit maintenance
request, not a default entry for ambiguous editing requests.

Before any live Resolve call, also read the canonical
`../../../.agents/skills/resolve-agent-editor/references/resolve-safety.md`.

## Reference main path (remake/hybrid)

For `remake` and `hybrid`, the main path is the closed commit loop in the
canonical skill's "Reference analysis (remake/hybrid)" section:
`montage_analyze_reference_video` -> do not call the advanced-recovery
`montage_commit_reference_frame_review` on the normal App route -> stop the
current turn while Montage Agent runs fixed local Qwen frame batches and a
fixed Gemma blind review -> read the next turn's canonical `reference_vision`
summary -> when and only when it says `completed` plus
`canonical_review_ready=true`, pass its exact mechanical and frame-review paths
to `montage_create_reference_run`, which must stop at `await_approval:intake`.

While the status is running, report phase/progress and stop. On `conflict`, do
not adjudicate or hand-write a replacement. On `failed`/`cancelled`, offer the
App retry action. `montage_prepare_reference_vision_job` only prepares a plan;
it does not run the model. The direct frame-review commit is explicit advanced
recovery, not the normal DeepSeek/App route. Its
`structure_coverage_hash_gate_only` receipt checks structure, coverage and
hashes; it is not visual review. The legacy `montage_preview_phase17_review` /
`montage_attach_phase17_review` review-bundle path is recovery-compatibility only.

Treat this file only as the Claude Code discovery entry. Do not duplicate or
weaken the canonical workflow here.
