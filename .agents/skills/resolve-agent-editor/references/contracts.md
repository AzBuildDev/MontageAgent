# Artifact contracts

Resolve the workspace root three levels above this skill.

## Creation and retrieval

- `contracts/normalized_idea_brief.schema.json`
- `contracts/reference_analysis.schema.json`
- `contracts/editing_blueprint.schema.json`
- `contracts/material_inventory.schema.json`
- `contracts/coverage_report.schema.json`
- `contracts/candidate_set.schema.json`
- `contracts/slot_map.schema.json`

Use the matching modules in `scripts/`. Checked-in JSON Schema is the interchange
authority; Python adds finite-number, hash, route and cross-artifact semantics.

The intended order is:

```text
normalized input
-> material inventory
-> final canonical blueprint + bound coverage
-> deterministic candidate set
-> strict candidate frame review
-> slot map
-> logical edit plan
-> Resolve-bound execution plan
-> execution/QC/delivery receipts
```

Do not move candidate bindings into the pre-retrieval blueprint. Do not generate
an accepted slot map before verified Mac frame evidence exists.

Phase 17's local evidence boundary is represented by the checked-in
`reference_mechanical_analysis`, `reference_frame_review`,
`candidate_review_target`, `candidate_frame_manifest`,
`candidate_review_result`, `quality_artifact`, and
`deterministic_edit_plan` contracts. Candidate review is accepted only from a
`resolve_rendered_repaired` manifest with a repair binding; FFmpeg-origin
frames are synthetic/mechanical test evidence only. The Phase 17 builders do
not launch Resolve, and synthetic repair bindings validate shape/hash only.
Authenticity of a duplicate timeline, timeline item, picture-repair marker,
and live Resolve quality receipt is a Phase 18 trust-anchor responsibility.

The logical plan is seconds-based and half-open. It preserves source path and
v9 identity while leaving media-pool item, FPS, and timecode binding unbound
for Phase 18. `story_montage`, `talking_head`, and `clip_factory` have distinct
deterministic rules; other profiles fail closed in this planner.

When validating a candidate set, provide the exact blueprint and frozen material
inventory it binds. Never use shape/self-hash validation alone for editorial use.

## Governance

Use `scripts/production_shell.py` for project receipts, decision revisions,
approval state and checkpoint ledger. Current human approval is the latest valid
revision for the route gate; a later revocation wins.
