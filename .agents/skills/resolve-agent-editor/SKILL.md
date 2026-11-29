---
name: resolve-agent-editor
description: Direct local, evidence-bound video editing in DaVinci Resolve from a reference video, a user idea, or a Windows v9-r2 indexed personal-footage library. Use for reference-style remakes, story discovery from existing footage, idea-driven edits, talking-head or clip-factory cuts, candidate shot review, deterministic edit planning, Resolve timeline execution, local captions/audio/style/HDR passes, and delivery verification.
---

# Resolve Agent Editor

Use one Mac editing kernel for `remake`, `discover`, `create`, and `hybrid`.
Treat Windows as a read-only producer of semantic evidence and Resolve as the
only production timeline.

## Load only what the request needs

- Read [contracts.md](references/contracts.md) before compiling or validating artifacts.
- Read [profiles.md](references/profiles.md) when selecting or specializing a production profile.
- Read [resolve-safety.md](references/resolve-safety.md) before any live Resolve call.
- Read `../../../full_story_hdr_workflow_prompt.md` for story/HDR execution.
- Read `../../../style_and_repair_workflow.md` for picture repair or look work.

## Choose the entry and profile

Classify the creative entry independently from the output profile:

- `remake`: derive structure, pacing, visual grammar, text and sound timing from
  a verified local reference; substitute all concrete content.
- `discover`: propose only stories supported by the indexed material inventory.
- `create`: normalize the user idea, then run coverage before promising an edit.
- `hybrid`: combine reference, idea and material scope; apply user constraints,
  local/authorized media, reference grammar and Agent suggestions in that order.

Select one profile supported by the router. Do not silently change mode,
profile, delivery promise, provider, cost or media-export boundary.

## Run the workflow

1. Validate the input contract and capability policy. Keep external generation
   disabled unless a matching human approval record exists.
2. Build the material inventory only through the v9-r2 read-only adapter.
   Bind its full SHA and the semantic database SHA.
3. Compile the canonical editing blueprint. Reject missing required coverage or
   expose it as an explicit blocking gap.
4. Build the deterministic candidate set. Candidate and disputed facts may
   recall footage but never establish automatic eligibility.
5. For an actual edit, launch Resolve, identify the project/timeline, create and
   switch to a clearly named duplicate, then finish picture repair before any
   editorial visual judgment.
6. At `attach_phase17_strict_review`, call
   `montage_preview_candidate_review_plan(run_id=...)`, then review its batches
   in order. Normal batches contain 8-15 candidates; only the final tail may
   contain fewer than 8. Use Resolve-rendered repaired frames, read every
   supplied frame, and preserve frame path/time/bytes SHA and strict quality
   receipts. Semantic retrieval and ranking are recall only. Keep audio at
   `audio_not_reviewed` unless separately heard or analyzed. Preview and attach
   the completed single- or multi-batch Phase 17 bundle with
   `montage_preview_phase17_review` and `montage_attach_phase17_review` only
   after every planned batch is represented.
7. Compile the slot map only from validated candidate and frame-review
   artifacts. Required unfilled slots become `blocking_gap`; never invent an
   accepted binding.
8. Build the deterministic logical edit plan in seconds. Bind source frames
   only after Resolve media-pool identity, source FPS and timecode are verified.
   Use half-open frame ranges.
9. Require the route's human approval gates, then execute on the duplicate
   through the guarded Resolve tools. Each Phase18A write uses one memory-only
   App approval bound to its exact `tool_use_id`; never persist or reuse a
   confirm token. Preserve timeline versioning and structural readback.
10. Perform pacing, audio, captions, support layers and style/HDR passes in that
    order unless the approved plan says otherwise.
11. Verify source and record ranges, gaps, overlaps, ending, frame descriptions,
    delivery promise and output manifest before handoff.

## Reference analysis (remake/hybrid)

For `remake` and `hybrid`, reference understanding uses a closed commit loop;
never ask the user to hand-write or pick a reference frame-review JSON. The
Phase 17 candidate-review bundle in step 6 is separate and remains part of the
normal edit path.

1. `montage_analyze_reference_video(source_path=...)` returns the
   `mechanical_analysis_path`. The production analyzer supplies three ordered
   temporal frames inside every detected shot so action/progression is not
   guessed from one midpoint still. Mechanical segmentation, frame sampling,
   CLIP scores and semantic retrieval are recall evidence only; they never
   equal visual understanding.
2. After the analyze tool succeeds in Montage Agent, stop the turn. The App
   canonically re-reads that mechanical artifact, signs a fixed ordered-frame
   plan, and starts the local worker itself. Do not call
   `montage_prepare_reference_vision_job` as though it ran a model, and do not
   hand-write `interpretations_json` on the normal App route. The normal App
   route also does not call `montage_commit_reference_frame_review`; that tool
   is reserved for the advanced recovery path described below.
3. Before either model runs, a deterministic local pixel preflight classifies
   the outer canvas as `full_frame`, `portrait_insert`, or `other_matted`; model
   prose cannot override that geometry. The fixed worker then reads every
   supplied frame in 8-15-shot batches with
   `mlx-community/Qwen3.5-9B-MLX-4bit`, unloads it, and lets the fixed local
   Gemma reviewer read the same pixels blindly. Finally it unloads Gemma,
   reloads Qwen, and asks Qwen to adjudicate free visual semantics by re-reading
   the three original ordered frames plus four deterministic magnified quadrants
   of the middle frame. Those crops are disposable local evidence derivatives;
   they never replace or modify source media or the canonical ordered frames.
   The canonical artifact retains labelled generator, blind-review and final
   adjudication reads for each supplied frame, plus `subject`/`action`/`timing`/
   `composition`/`movement`/`lighting`/`quality_control`/`editorial_use`.
   Closed hard claims still compare the independent generator and reviewer:
   direct contradictions about visible people, deterministic outer-canvas
   layout, grounded burned-in text, or severe usability block commit. An
   unsupported text `present` claim with no frame evidence is demoted to
   `unknown`; a grounded `present` result against `absent` or `unknown` remains
   hard. Doors, windows, walls and foreground objects are scene content, never
   side mattes; portrait means a taller-than-wide inset, while square/landscape
   insets are other matted layouts. Sparse temporal claims such as solar
   rise/set, gaze, intent or unproved posture are normalized to unknown/no
   established action. Interpretive context labels (`day/night`,
   `indoor/outdoor`, camera or subject `static/moving`) remain non-blocking
   advisories; neither independent read is silently selected as a winner. The
   App imports a canonical review only when complete coverage passes and no hard
   claim conflict exists.
4. On each later turn, obey the canonical `reference_vision` context:
   - `preparing`, `qwen_generation`, `gemma_blind_review`,
     `qwen_semantic_adjudication`, or `importing`: tell the user the local
     phase/progress and stop. Do not restart analysis or create a run.
   - `conflict`: report that automatic commit is blocked. Do not invent a
     tie-break or call the commit tool with edited model text.
   - `failed` or `cancelled`: offer the App retry action; rerun analysis only
     when the user requests it.
   - `completed` with `canonical_review_ready=true`: use the exact
     `mechanical_analysis_path` and `reference_frame_review_path` from that
     context in `montage_create_reference_run`.
5. The direct image-input plus the recovery commit tool is
   advanced recovery for a runtime explicitly operating outside the App-owned
   worker. A text-only orchestrator must never claim image visibility. That
   recovery runtime must read every supplied pixel through the fixed local
   `inspect_local_frame` or `inspect_local_frames` action, preserve exact
   evidence, and pass the same canonical gate; never fall back to it silently.

The canonical commit gate is
`structure_coverage_hash_gate_only`: it verifies structure, coverage and
bindings. It is not a second vision model and not a human review. The created
reference run remains planning-only and must stop at `await_approval:intake`.

Audio from the reference stays `audio_not_reviewed` until separately heard or
analyzed; images cannot establish dialogue, ambience or silence. The
reference is grammar evidence, not permission to copy protected footage,
dialogue, music or distinctive expression. Candidate material still requires
its own independent strict candidate review (step 6) before any edit.

### Typed entry tools

Use the same closed route for each of the three production-open profiles:

- `create` -> `montage_create_idea_run`
- `discover` -> `montage_list_discover_directions` -> user selection ->
  `montage_create_discover_run`
- `remake` -> the strict reference review above ->
  `montage_create_reference_run(mode="remake", ...)`
- `hybrid` -> the strict reference review above ->
  `montage_create_reference_run(mode="hybrid", ...)`

All four create routes are planning-only and stop at
`await_approval:intake`. Never treat the tool result as canonical App state;
require the current-run Bridge readback and discard cross-run or late results.

## Phase 18A execution boundary

In Montage Agent, obtain `montage_build_phase18a_bootstrap_handoff` at the empty
`attach_phase18a_execution_artifacts` boundary. Stop after the tool result while
the App performs its own canonical Bridge readback. In a later turn, the first
`phase18a_bootstrap_execution` recipe launches Resolve and reads the current
project and original timeline. Stop after that recipe. The App validates the
readbacks and injects a second recipe in another turn; it confirms the original,
creates exactly one duplicate after **允许一次**, then reads the real duplicate
identity, structure, settings and media pool. Never predict a future duplicate
ID or call `timeline.duplicate` outside that recipe.

After the duplicate readback is accepted, the App compiles the dry-run artifacts
and injects the existing post-duplicate handoff as `phase18a_execution`. Both
context blocks are read-only guidance. Call only the exact next `request_steps`
entry: same full MCP tool, top-level action and params. Every write pauses for
the user's **允许一次** decision, bound in memory to one `tool_use_id`. Do not
reorder steps, substitute another Resolve mutator, reuse an approval, or retry a
mutation after an unknown result.

After any build tool or bootstrap stage result, stop the turn while the App
performs its separate canonical Bridge readback. Never execute from the
untrusted tool-result payload. Start a stage only on a later turn where the
matching `phase18a_bootstrap_execution` or `phase18a_execution` block is present
in system context.

The App advances only after exact result evidence: duplicate id/name for
`get_current`, expected topology for `get_track_count`, and the vendor's
readback-verified operation block for the positioned append. A mismatch or
session loss after authorization blocks the chain. Finishing these assembly
steps is only `assembled_pending_repair`; it never substitutes for post-append
picture repair, closed result import, or canonical `executed_verified`.

The duplicate operation is a two-stage state machine. Emit a duplicate intent
that contains only the original identity and requested plan name; after the
live `davinci-resolve-pro` call, require its actual `{success, name}` response
and the exact separate `timeline.list` response
`{timelines:[{name,id,index},...]}` in a readback-bound duplicate handshake.
The real id, 1-based index and exact initial structural snapshot must agree with
exactly one original and duplicate list row; a snapshot index or self-hash alone
is not live identity evidence.
Media inventory, bound plan, and assembly request may consume only that
handshake. They must never predict a Resolve id or call `timeline.duplicate`
again. Before `add_track` or append, explicitly `set_current({index})`, then
`get_current` and verify the duplicate id/name. `add_track` uses
`options: {index}` and each add must be followed by `get_track_count` readback.

Positioned appends use exact rational FPS conversion and half-open source/record
frames. Canonical media-root containment, source SHA, v9 identity, and unique
Resolve media-pool id are all required. Existing duplicate occupancy blocks the
plan; missing tracks are explicit readback-required steps. The request never
persists a confirm token.

Picture repair is staged after append. An assembled-pending receipt is not
complete. A final live receipt must bind actual MCP/readback response, full
before/after/original snapshots, exact actual item mappings, one live rendered
repair and marker receipt per item, and recomputed ending/gap/overlap/source QC.
Synthetic Phase 17 repair evidence cannot substitute for post-append repair.
Repair locators are `track_type` + 1-based `track_index` + 0-based `item_index`;
the locator's `get_unique_id` readback must equal the actual appended item before
`set_transform` or `set_crop`. Marker add evidence is `{success, frame}` plus
custom-data and exact relative-frame `get_by_custom_data`/`get_all` readback;
Resolve does not emit a marker id. Local frame hashes establish consistency,
not provenance; live provenance must come from direct `davinci-resolve-pro`
readback. The append receipt must preserve MCP returned items and verified
operation evidence, and pending/failed/unverified responses cannot become
`executed_verified`. Do not emit a synthetic post-append macro as an MCP tool
action: repair remains an explicit mandatory orchestrator gate. Track creation
receipts must bind ordered current/add-track/get-track-count responses. Vendor
append item names may be null; IDs remain authoritative.

## Phase 18B1 audio/caption boundary

Enter only from an exact Phase 18A `executed_verified` receipt. Use the five
closed-world B1 artifacts and never promote `audio_not_reviewed` image evidence
to reviewed audio. Preserve exact transcript text, half-open Resolve-frame
cues, rational FPS, and evidence for language/speaker labels. `talking_head` is
transcript-first; `story_montage` requires caption/subtitle support layers;
`clip_factory` and unsupported capabilities fail closed. Never default loudness
targets; missing measurement remains pending.

Requests may name only real vendored actions. Select/read back the verified
duplicate before every mutation. `subtitle_generation_probe` must be followed
by subtitle track-count and exact `get_transcript(with_timecodes=true)`
readback; generation success is not caption truth. Persistent
`safe_set_audio_properties` writes must explicitly use `restore:false` and prove
each property write/readback. The public API has no proven exact custom subtitle
insertion path, so deterministic SRT/VTT remains a local sidecar, not Resolve
insertion evidence. Cloud, external TTS/music, App packaging, rendering/
delivery, and live execution are outside Phase 18B1.

## Evidence rules

- Never infer visible content from names, directories, bins, dates or camera metadata.
- Do not infer dialogue, ambience or silence from images; use `audio_not_reviewed`
  until audio was separately heard or analyzed.
- Every detected shot needs its own frame-grounded description and source range.
- A CLIP/MMR score is recall evidence only. It never replaces stable facts or
  Mac frame review.
- A reference is grammar evidence, not permission to copy protected footage,
  dialogue, music or distinctive expression.
- OpenMontage is an optional pinned AGPL dependency for mechanical reference
  analysis. Invoke it through the adapter; do not copy its source into this skill.

## Stop conditions

Stop before mutation when project/timeline identity, duplicate creation, source
SHA mapping, picture repair, required human approval or strict frame verification
is missing. Record the gap and the exact remediation instead of degrading silently.
