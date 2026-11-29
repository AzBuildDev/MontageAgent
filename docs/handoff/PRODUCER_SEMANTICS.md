# Retrieval v2 producer semantics

fast runs generator only and is candidate recall: every segment is
unverified/index_limited, auto_edit_eligible=false, and no reviewer or
adjudicator run is permitted.

standard runs generator plus blind_reviewer. Their (model_id, model_revision)
identities must differ; no adjudicator is run. Only a complete,
conflict-free segment with promotable stable facts may be
machine_reviewed/index_ready.

conflict_review starts with the same two independent roles. A persisted closed
reason (hard_conflict, soft_conflict, role_completeness, report_completeness,
or structured_list_asymmetry) adds an adjudicator that reuses the review
identity. It never becomes a third fact vote: hard conflicts stay
rejected_machine_conflict/index_limited, soft conflicts stay
needs_review/index_limited, and provenance/completeness failures stay
unverified and index-limited. conflict_count counts persisted hard/soft
conflicts only.

All roles, receipts, hashes, mode markers, and v2 contract identity are
closed-validated. v1 consumers must reject the v2 format; legacy databases
without a mode remain legacy and are never guessed as fast or standard.

