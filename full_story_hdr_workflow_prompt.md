# Story Cut + HDR Multi-Node Grade

Paste the text below into Claude Code after starting it with `./start_resolve_agent.sh`.

```text
Use the connected `davinci-resolve-pro` and `davinci-resolve-advanced` MCP servers to make a new, recoverable finishing pass for the Hokkaido project. Work autonomously, but do not change source media or overwrite the existing `北海道_content_cut` timeline.

First call `resolve_control(action="launch")`, then inspect the active project and timelines. Use `北海道_content_cut` as the editorial source. Duplicate it to a new timeline named `北海道_story_HDR_v1`; all edit and grade changes go only on this new timeline.

Before analyzing or editing, run a geometry repair pass on `北海道_story_HDR_v1`. Inspect transform state and rendered frames, then correct only confirmed rotation, upside-down or mirror errors through explicit `timeline_item(action="set_transform")` targets. Use rotation, flip, zoom and crop only as needed to eliminate black borders. Verify after frames and mark every repaired clip. Never modify source media.

Build a content-led story edit, not a filename-order montage:
1. Reuse the latest existing analysis when it is still relevant. Check analysis coverage before you make editorial decisions. If coverage is insufficient, use `media_analysis` with visual analysis enabled and `sampling_mode="adaptive_capped"`. Under the DeepSeek route, run every returned `local_vision_actions` entry so local Qwen reads the 1920 review frames; do not use image `Read` or claim direct pixel access.
2. A clip is visually complete only when the token-bound local receipt covers every supplied frame and strict `commit_vision` returns a verified result. Add one concrete observation per frame, describe every detected shot independently, and include the evidence block. Use `get_frame_detail` for a 4K frame or crop when small text is uncertain. Never generate descriptions from directory, bin, date, camera or codec metadata. Work in review batches of 8-15 clips and reject repeated template families before continuing.
3. Create a clear 60-90 second travel story: immediate visual hook, departure/arrival, lived-in details and people, strongest landscape climax, then a quiet final image. Keep the best 18-28 shots. Vary scale and motion, remove near-duplicates, shaky/accidental clips and weak exposure. Preserve natural sound when it supports the moment.
4. Before editing, make a short story map with the chosen shots and reasons. Then execute the edit only on `北海道_story_HDR_v1`. Afterward check gaps/overlaps, source ranges, pacing and the final 10 seconds. Add useful timeline markers for each story beat.

Then create an HDR-safe, multi-node film finish for `北海道_story_HDR_v1`:
1. If I gave a style name or reference image, first create a style card that records the reference evidence, palette, temperature, density, contrast, black point, highlight behavior, saturation, skin handling, texture and HDR constraints. Treat a reference image as visual direction, never as a LUT to apply.
2. Inspect Resolve-rendered representative frames from snowy daylight, city/daylight, food/interior and night/highlight shots. Separate iPhone Apple Log, DJI Rec.709 and Z6 Rec.709 material. Match each camera/lighting group technically before applying the creative look. Inspect existing grade versions and node graphs before changing anything. Create recoverable grade versions or snapshots.
3. Never apply any Rec.709, Kodak 2383, Fujifilm print-film, Gamma 2.4 or SDR LUT to this HDR/Dolby Vision timeline. Keep the project color management and PQ/Dolby Vision output intact.
4. Use `davinci-resolve-advanced` to generate a multi-node DRX look, and validate the generated DRX before applying it through `timeline_item_color.safe_apply_drx` with explicit track and item targets. The node design should separate: technical balance/exposure, white balance and shot match, restrained film color bias, HDR highlight roll-off, saturation/skin protection, and optional subtle texture only if it is demonstrably HDR-safe.
5. Apply the base look by scene/camera group rather than blindly to every clip. Match each group to a representative hero shot, then verify before/after frames on all four lighting situations. Preserve highlight detail in snow, windows and lamps; avoid clipped whites, crushed blacks and neon saturation.
6. Run Dolby Vision analysis only after the grade is in place. Report the created timeline, story beats, rejected footage categories, repaired clips, the style card, grade/node design, versions created, HDR checks, and any shots that still need a human artistic decision.
```
