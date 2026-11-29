# Production profiles

Only these three profiles are production-open:

- `story_montage`: emotion-led, source-led story; establish, develop, reveal,
  resolve. Prefer visual and emotional continuity over filename order.
- `talking_head`: transcript-first anchor cut, natural pauses, J/L cuts,
  captions and evidence-backed B-roll.
- `clip_factory`: rank self-contained highlights, reject context-dependent
  excerpts, diversify outputs and rebase captions per cut.

The following profiles are planning-only/future. They may inform planning and
capability slots, but production execution must never be promised for them:

- `podcast_repurpose`: audio-first speaker/chapter/highlight structure.
- `source_plus_support`: lock the anchor cut before graphics, charts, code,
  narration or music.
- `localization`: preserve source transcript truth, terminology and timing;
  require translation/dub approval.
- `screen_demo`: preserve UI legibility and action timing; handle dead time,
  zooms, callouts and safe areas.
- `explainer_animation`: optional capability slot. Do not activate generation
  without explicit provider, cost and media-export approval.

Keep profile logic in compiler/reviewer specializations. All profiles still use
the same blueprint, candidate, review, slot-map, plan and Resolve executor chain.
