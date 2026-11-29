# Local editing blueprint v1

`contracts/CONTRACT_SET.json` is the machine-readable frozen boundary shared by
the Mac editor and the Windows indexer. Run
`python3 scripts/verify_contract_set.py` before changing or delivering either
side. A hash change requires an explicit new contract-set version; do not update
the recorded hash merely to make an accidental cross-platform change pass.

`contracts/editing_blueprint.schema.json` is the canonical pre-retrieval interchange contract loaded by `scripts.editing_blueprint`. Slots describe requirements using `visual_query`, `semantic_requirements`, and `editorial_role`; create/discover blueprints are valid before candidate retrieval. Blueprint provenance binds `semantic_database_sha256` plus `material_inventory_sha256`; per-clip `current_index_sha256` exists only in slot-map source binding. An optional blueprint source binding and frame evidence may appear only as a pair and are strictly checked when present. `remake` requires the sole `reference` intent plus a verified reference file/analysis receipt and per-shot frame evidence. `hybrid` requires at least two intent sources and may omit a reference.

`contracts/slot_map.schema.json` and `scripts/slot_map.py` define the post-retrieval contract. An accepted slot must bind the blueprint/inventory SHA, v9 `clip_id`/`attempt_id`/`segment_index`, segment and selected source ranges, source SHA, semantic database/current-index SHA, `segment_provenance`, a non-empty Windows evidence array, verified `frame_review_receipt`, and Mac frame-review evidence whose times fall inside the selected range. Accepted, rejected, and blocking-gap entries are mutually exclusive. A required slot without a match must be represented as `blocking_gap`; it cannot be accepted or silently rejected.

`ProductionShell` writes an immutable `project-receipt.json` containing mode, production profile, and route identity/hash; checkpoints inherit that route and reject spoofed overrides. Each checkpoint persists the complete route stage ledger; stages must advance in order, completed stages cannot silently regress, and delivery cannot skip prerequisites. Its append-only `decision-log.jsonl` uses contiguous revisions and a SHA-256 hash chain; `human_approval` requires actor `human` and a route approval gate, and the latest revision for each approval id controls state, so a later `approved=false` revokes approval. `checkpoint.json` and archived checkpoint history form a verified chain checked during resume. The shell performs no Resolve, network, cloud, model, or media mutation. External generation is closed by default; enabling it requires `approved_external`, a provider, cost limit, media-export boundary, and a matching approved record.

## Phase 17: strict local evidence and logical planning

Phase 17 adds `reference_mechanical_analysis`, `reference_frame_review`,
`candidate_review_target`, `candidate_frame_manifest`,
`candidate_review_result`, `quality_artifact`, and
`deterministic_edit_plan` schemas. `scripts.phase17_contracts` loads the
checked-in schemas and enforces the cross-artifact trust anchors. Every
artifact has a canonical self-hash; this is an integrity check, not proof
against malicious re-signing. Replacement resistance comes from the
approved blueprint, candidate-set, frozen inventory, and independent quality
receipt SHA anchors.

Candidate targets are deterministic subsets of a validated candidate-set. A
target binds slot, v9 clip/attempt/segment identity, selected half-open source
range, source/index/database/inventory SHAs, editing policy, chunk and
segment-provenance receipt, Windows evidence, and unique review directory,
vision token, and receipt identity. Review batches are 8–15 candidates unless
the final batch is explicitly marked `is_tail_batch`; empty candidate sets are
not reviewable and must become a gap outside this artifact.

For `remake`, target construction and validation must receive the actual
validated `reference_mechanical_analysis` and `reference_frame_review`
artifacts. The target records their mechanical/review/source/reviewed-shot
SHA binding and rechecks the blueprint's deterministic mechanical and reviewed
shot projections. A strict-looking hash added to a weak compatibility
blueprint is not sufficient. Non-remake targets reject reference artifacts and
strict reference bindings.

Frame manifests use the shared `semantic_frame_contract` ordering/path/time/
bytes-SHA semantics. `ffmpeg_source_test` is restricted to synthetic,
mechanical, or unit contexts. A production-accepted manifest must use
`resolve_rendered_repaired` and bind a duplicate timeline, timeline item,
picture-repair marker, and repair receipt. Phase 17 never starts Resolve or
extracts real frames.

Synthetic tests may provide a shape-valid Resolve repair binding, but Phase 17
does not claim that the duplicate timeline, timeline item, picture-repair
marker, or repair receipt is genuine. Live Resolve trust-anchor verification is
deferred to Phase 18. Review artifacts default to `agent_visual_review`; human
approval is a separate ProductionShell governance artifact.

Accepted review results require every supplied frame to have read evidence,
shot-level subject/action/timing/composition/movement/lighting/QC/editorial
fields, `audio_not_reviewed`, explicit slot reasoning and transition notes, an
independent canonical quality artifact bound to manifest/analysis/frame
count, and a verified receipt. Rejected and blocking-gap results intentionally
do not require a frame manifest. `scripts.slot_map.compile_slot_map_from_reviews`
maps only validated accepted results and emits blocking gaps for unmatched
required slots; it does not query the database.

The reference review receipt itself binds status, mechanical-analysis SHA,
quality-artifact SHA, reference-file SHA, reviewer, and the canonical hash of
the complete reviewed-shot list. `quality_artifact.schema.json` requires the
actual sidecar path; the sidecar bytes and content are checked, not inferred
from an arbitrary SHA string.

`scripts.deterministic_edit_plan` emits seconds-only half-open logical ranges.
It binds clip/attempt/segment/source/index/provenance identities and leaves
media-pool/FPS/timecode binding explicitly unbound for Phase 18. The current
deterministic specializations are materially different for
`story_montage`, `talking_head`, and `clip_factory`; other profiles fail
closed in this planner. The vendored strict visual tools remain callable
references only; no run is claimed by these builders.

## Phase 16: inventory, feasibility, and candidate recall

`scripts/material_inventory.py` opens the checked-in v9-r2 SQLite database through `scripts.native_video_v9_readonly.open_readonly()` (`mode=ro`, `immutable=1`, `query_only`). It reads current index, segment, and evidence relations, verifies the index JSON identity/ranges against the relational facts and attempt receipt, requires every fact evidence id to resolve to its segment chunk, and emits a deterministic `material_inventory_sha256` bound to `semantic_database_sha256`. `write_material_inventory()` uses the shared canonical atomic writer. It does not write the database or inspect media frames.

`scripts/blueprint_match.py` consumes a validated blueprint plus inventory. `build_coverage_report()` classifies each slot as `supported`, `weak`, or `missing`: only usable `index_ready` segments and stable facts marked `usable_for_auto_edit` can support automatic feasibility; candidate facts and disputed facts remain hints/warnings. Coverage is finalized after the blueprint's beat coverage/confidence/gaps are written, so `coverage.blueprint_sha256` always hashes the returned blueprint. `build_candidate_set()` returns deterministic ranked candidates with v9 identity, source and segment ranges, current index/policy/chunk/provenance receipt, strict slot-map-compatible Windows evidence refs, candidate tiers, overlap suppression, and `review_required=true` whenever candidates exist. Even `automatic_eligible` stable candidates still require Mac frame review before accepted slot-map creation.

`validate_coverage_report(report, blueprint, frozen_inventory)` and `validate_candidate_set(candidate_set, blueprint, frozen_inventory)` require both trust anchors. Candidate validation records `top_k` and `scorer_version`, rebuilds the expected artifact from the frozen blueprint/inventory, and compares the complete unsigned canonical artifact. The artifact self-hash is an integrity check, not proof against malicious re-signing; non-replaceability comes from the approved blueprint/receipt binding to the expected inventory SHA. Candidate evidence receipts are the deduplicated union of stable, candidate-only, and disputed basis evidence so every exploratory candidate remains traceable.

`scripts/intent_compilers.py` has three explicit boundaries: `compile_create()` accepts only the closed-world `normalized_idea_brief.schema.json` / Agent-normalized `mac-intent-brief-1`, `discover_directions()` summarizes deterministic multi-field stable co-occurrences and `compile_discovered_direction()` binds the selected requirements into slots, and `compile_reference()` accepts only the closed-world, separately verified `reference_analysis.schema.json` contract. All three use the same two-pass blueprint/coverage finalizer. Reference analysis itself is not performed here. Synthetic fixtures cover distinct `story_montage`, `talking_head`, and `clip_factory` inputs; the real snow inventory is evidence for material/story coverage only, not profile-wide E2E coverage.

Reference input uses a local content-addressed receipt: `analysis_sha256 = canonical_sha256({reference_file, shots})`, and `receipt_sha256` hashes the receipt fields excluding itself, including `analysis_sha256` and `status`. Placeholder SHA values or changed shots are rejected. This is an input-contract integrity gate, not a claim that visual content has been independently reviewed; strict frame-by-frame review remains later work.

The phase-16 artifacts are local interchange records. They do not start Resolve, extract frames, call a model or cloud service, modify Windows v9 data, or publish media. Natural-language understanding, accepted slot-map generation, frame review, and Resolve timeline execution remain later interfaces.
