# Resolve safety and execution

Use only the user-scoped `davinci-resolve-pro` and
`davinci-resolve-advanced` servers. Never use the legacy bridge unless the user
explicitly requests it. Keep the installed Resolve version unchanged and do not
use Blackmagic cloud services.

Before editing:

1. Launch Resolve.
2. Identify project and timeline.
3. Create and switch to a clearly named duplicate.
4. Inspect orientation metadata and Resolve-rendered frames.
5. Fix only confirmed rotation, mirror or fit errors on explicit timeline items.
6. Inspect after frames and add repair markers.

For positioned appends, bind relative path and source SHA to an exact media-pool
item. Source and record `endFrame` values are half-open exclusive. Keep logical
source seconds until source FPS/timecode are read from Resolve.

Use one versioned run for related mutations. Preserve confirm-token gates and
verify readback, source ranges, record ranges, gaps, overlaps, ending and
structural diff.

For HDR/PQ work, create a recoverable grade version and an HDR-safe style card.
Never apply Rec.709, Gamma 2.4 or print-film SDR LUTs directly to a PQ timeline.
