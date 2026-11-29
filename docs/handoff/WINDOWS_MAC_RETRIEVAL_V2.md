# Windows producer / Mac read-only handoff
Authority: 2026-09-26-segment-status-1, verbatim from the latest locally retained authority input of the accepted delivery. A later Mac revision cannot be established from this machine.
contracts/mac-retrieval-v2-authority contains Mac validator source, schema, mode semantics, reason synthesis, model-lock metadata and authority manifest. No contract instance, fixture JSON, SQLite database or media is included. Windows producer/validation code remains under scripts with its original schema under contracts.

Production interchange is exactly semantic-index.sqlite and RETRIEVAL_V2_CONTRACT.json, generated separately by an authorized operator; this review package contains neither. External contract: native-video-retrieval-contract-2. Storage marker remains native-video-retrieval-contract-1; frozen_retrieval_v1_compatible=false. A v1 validator cannot substitute for the v2 boundary.

Modes: fast, standard, conflict_review. Preserve role/model/bundle identities. Status is per segment. Frozen priority: hard conflict -> rejected_machine_conflict; soft conflict -> needs_review; otherwise role/report completeness -> unverified. Limited/conflicted segments are not auto-edit eligible. The revised Mac authority reconstructs per-segment coverage from the frozen reason/status rule and demands exact agreement. Earlier validators copying clip status to all segments are incompatible with final acceptance.

Consumers validate external contract before database inspection, open SQLite read-only with immutable URI semantics, reject identity/coverage drift and preserve bytes. Authority code is an acceptance boundary, not permission to mutate production data.
Historical final acceptance: 22 external / 22 database / 0 differences. This session: four generated mode/conflict cases accepted by the unchanged authority, with unchanged database bytes. Historical production acceptance was not rerun on private data.

Windows x64 Portable is a launcher only. Matching approved runtime, source, dependencies, model bundle, accepted two-file retrieval delivery and local configuration are required separately. Public redistribution and third-party clearance remain pending.
