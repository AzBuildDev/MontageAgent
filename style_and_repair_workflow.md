# Style, Repair And Multi-Camera Workflow

You can give Claude Code a plain-language instruction such as:

```text
把北海道剪辑做成冷冽、克制、偏青蓝的冬季电影感；参考这张图片：/path/to/reference.jpg。
先检查并修正全部竖拍、倒置或镜像错误。保留 HDR 雪地和夜景灯光细节。
```

The request can be only a style name, but a reference still gives a much more
faithful result. Claude should turn the request into a versioned style card in
`style_runs/<timestamp>/style_card.json` before changing the timeline.

## Required Sequence

This workflow does not require a Resolve upgrade or Blackmagic Cloud. Analysis,
story decisions, style interpretation and reference-image reading happen through
Claude and the two local MCP services. Resolve executes the approved timeline,
transform, DRX, HDR and render operations locally; its native Neural Engine
tools remain available when useful and do not require DaVinci Cloud.

1. Launch and inspect
   - Call `resolve_control(action="launch")`.
   - Identify the project, source timeline and camera/lighting groups.
   - Duplicate the source timeline as `<source>_<style>_v1`; never change the
     source timeline or camera originals.

2. Repair picture geometry first
   - Read transform state and inspect representative rendered frames.
   - Detect true 90/180/270 degree rotation errors and confirmed mirrors.
   - Apply `timeline_item(action="set_transform")` with explicit track and
     item indices. Use `RotationAngle`, `FlipX`, `FlipY`, `ZoomX`, `ZoomY`,
     `Pan`, `Tilt` and crop only as required to remove rotation borders.
   - Verify the same rendered frame after each repair. Mark repaired clips.

3. Normalize technical differences
   - Keep the existing HDR Rec.2020 PQ / Dolby Vision project pipeline.
   - Separate iPhone Apple Log, DJI Rec.709 and Z6 Rec.709 clips. Inspect
     input tags and representative frames before correction; do not treat
     Rec.709 footage as Log or apply a generic conversion to every camera.
   - Establish exposure, white balance and saturation consistency within each
     camera/lighting group before adding a creative look.

4. Build the story edit
   - Check analysis coverage, reuse current reports when valid, then analyze
     only missing or stale footage with `sampling_mode="adaptive_capped"`.
   - Inspect and commit visual results, create a story map, edit only the
     duplicate, and verify gaps, overlaps, source ranges and the final beat.

5. Translate style into a controllable look
   - Create a style card with: narrative intention, reference image evidence,
     palette, warmth/coolness, density, contrast, black point, highlight
     roll-off, saturation, skin rule, texture and HDR constraints.
   - If a reference image is SDR, derive its palette and contrast direction but
     do not apply its Rec.709 LUT or transfer curve to the HDR timeline.
   - Use `davinci-resolve-advanced` to author and validate a multi-node DRX.
     The preferred node responsibilities are: technical balance, shot match,
     density/contrast, palette, skin/saturation protection, HDR highlight
     control, then optional subtle texture.

6. Apply and verify
   - Save a grade version or snapshot first. Apply the base look by camera and
     lighting group, then match individual shots to the chosen hero frame.
   - Compare before/after Resolve-rendered frames for snow daylight, city
     daylight, interior/food and night lights. Keep white detail, black detail
     and natural skin.
   - Run Dolby Vision analysis only after grading. Report the style card, the
     repaired clips, grade versions, per-group decisions and unresolved shots.

## Boundaries

- "Any style" means a controlled visual interpretation. A text-only request is
  approximate; a supplied still or a frame from a film is the best reference.
- Resolve's public API cannot safely click “add node.” The workflow generates
  a multi-node `.drx` outside Resolve, validates it, then applies it safely and
  reversibly inside Resolve.
- Never directly apply SDR print-film LUTs to this HDR timeline.
