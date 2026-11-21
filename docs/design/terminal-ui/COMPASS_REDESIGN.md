# Eight-point nautical compass implementation ledger

Approved through grilling on 2026-11-20: eight-point rose, shallow 12-degree tilt, matte silver grayscale, fixed rim/cardinals/eight ticks, clockwise 80-frame loop at 10 fps, static north, pure ASCII, 36x17 and 24x12. Deliver runtime plus all local visual formats. Preserve welcome copy removals, observed status, bottom input, first-send collapse and reduced motion.

Ruling: this project has no Git repository. Work in the authorized directory without initializing Git, creating a branch or committing. Existing IMPLEMENTATION.md retains the broader project evidence.

## Interface pre-flight

| Producer / consumer | Decision |
| --- | --- |
| Geometry / exporter | make_compass returns complete colored runs in every frame; static remains empty. Existing grayscale palette keys remain valid. |
| Exporter / runtime | Resource version 2 retains plain frames, adds colors and styled_frames per size. Styled frames preserve x/y/text/color runs. |
| Runtime helper / application | compass_frame remains a plain string API. Add an internal fragments helper with identical crop/pad/phase rules and grayscale text styles. |
| Application / existing tests | Preserve TextArea focus/scrolling and all composer behavior. Update style data on every frame even when text matches. |
| Geometry / runtime / delivery | Width and height stay unchanged. Preview compass starts align with terminal welcome layout. |

## Progress

- [x] Eight-point geometry and stable rim/ticks.
- [x] Styled runtime frames, grayscale rendering and regression tests.
- [x] Shared exports, visual review and documentation.
- [x] Fresh review, focused regression, media/browser checks and package parity.

## Verification log

- RED: asset checker rejected the previous version-1 resource at the new version-2 assertion. The new check also compares every styled frame to its plain text, requires grayscale styles and verifies actual welcome compass offsets.
- Export code preserves colored runs alongside all legacy plain frames and emits keyframes for both character sizes. Final assets were regenerated after geometry review.
- Geometry: five tests passed after the old needle failed the new fixed-case/facet expectations. Reviewed north and all eight keyframes at both sizes; increased the wide rose's vertical reach and retained filled facets so the rose has visible faces instead of only crossing lines.
- Runtime: 14 compass/input tests passed, including real packaged version-2 styles, style-only redraw, Chinese draft/cursor/focus, crop/pad, reduced motion, welcome collapse and restore.
- Native acceptance exposed an 80-column Windows console reporting 79 drawable columns. Added the failing 79x34 rendering case, then accepted the reserved-column width without writing into it. Both 120x40 and 80x34 native CLI runs show the compass and 24-bit grayscale animation, restore the alternate screen, return exit 0 and emit one final stdout record. See native-compass-check.json.
- Tool subprocesses inherit NO_COLOR=1. Native grayscale checks cleared it only in their child process; the application continues to respect the user's color environment.
- Final TUI regression: 81 tests passed in 10.873 seconds. Packaging regression: three tests passed. Targeted compilation exited 0.
- Media: 12 grayscale PNGs, eight parseable SVGs, two 80-frame/8000-ms GIFs, zero bounds errors, identical colored/plain frame content, and motion confined to the compass. Browser preview checks passed. See asset-check.json and preview-check.json.
- Read-only integration review checked 640 runtime crop/frame combinations plus all 160 geometry/export/resource frames. No remaining findings after the native narrow-width fix.
- Wheel: all 68 Python modules, both assets and README match source. Resource version 2 contains 80 plain and 80 styled frames for each size. SHA-256 fa1e58b11ea311eedf4c762c45b97414ad7ab47fa716d8fa6b50baf6e680f3af. See wheel-check.json.
- Figma remains unsynced due the previously observed official MCP quota; no new cloud attempt was made. Physical IME and real model/backend requests were outside this compass verification.
