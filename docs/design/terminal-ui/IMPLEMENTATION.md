# CodeAtlas TUI implementation ledger

Plan: approved full terminal UI, 2026-11-20. Main conversation uses Original; welcome compass uses self-authored Dense ASCII. Grayscale throughout. No ASCII Magic imports.

## Work

- [x] Runtime telemetry: optional bounded/redacted details, real spans, process observations, safe persistence fields.
- [x] Inspection: safe Git history/conflicts, files, sessions, bounded static Python imports.
- [x] Core TUI: event bridge, exact approvals, cancellation, views, metrics, explainers, input and focus.
- [x] CLI/config/package: explicit --tui, automatic TTY routing, stderr-only drawing, existing JSONL contracts, low-priority persistence default.
- [x] Visuals: packaged compass frames, 120/80 layouts, SVG/PNG/GIF, component gallery, explicit Figma sync status.
- [x] Final verification: fresh full regression, compilation, source-matched wheel, visual checks and final review.

## Pre-flight interfaces

| Producers / consumers | Contract and ruling |
|---|---|
| Runtime / controller | on_detail optional; on_event persists before queue delivery. Existing CLI events stay unchanged when on_detail absent. |
| Inspection / views | InspectionService returns bounded plain dictionaries with status/source/observed_at/truncated. No action while browsing history. |
| Visuals / application | compass_frame(width,height,elapsed,animate) returns exact grid; cached 80 frames; app.tui package data. |
| Config / CLI | default_persist is a lowest-priority internal default; explicit config/env false wins. |
| Worker / terminal | One runner/conversation/gate owner; main thread only draws; shutdown waits for gate cleanup. |

Ruling: this workspace has no Git repository; implement in the authorized project directory without initializing Git or fabricating a worktree/commit.

Ruling: three brand references are fused into one compass/wordmark, not a rotating variant selector. Test dots represent actual test batches, not invented individual test progress.

## Evidence

### Runtime

`app/tui/application.py` owns terminal drawing, focus and keyboard input; one controller worker owns the conversation, runner and gate. Exact approvals use an initially empty field. Cancellation waits for cleanup. Renderer or persistence errors preserve an already observed `unknown`/`conflict` and its session/operation identifiers. A stopped worker rejects new jobs, including after initialization failure.

The composer remains editable during a turn, without queued submissions. The two-row welcome guide sits directly above the bottom composer and keyboard hints; there is no suggested task example, and the main body absorbs remaining terminal height. Welcome animation continues while typing; first task hides the brand panel and `/new` restores it. The runtime uses 36×17 and 24×12 ASCII compass resources, 80 frames at 10 fps. Below 79 drawable columns or 28 rows it hides the compass; the 79-column threshold accommodates the Windows console's reserved last column in an 80-column window. Reduced motion fixes the primary point north.

Views cover files, Git history/diff/conflicts, saved sessions, tools, runs, redacted requests, real event metrics, bounded static Python imports and five other explainers. Missing observations stay unknown. Test dots represent real batches and budget donuts use configured limits. Transcript display is capped at 600 entries/1 MiB with a truncation marker; inspection cache uses 32 LRU snapshots. Approval and completion evidence remain separate.

### Verification evidence

- Headless input tests cover Chinese text, cursor preservation while animating/resizing, draft editing while busy, menu navigation, exact approval rejection and a complete patch/test workflow with two distinct approvals.
- Lifecycle tests cover persistence errors retaining unresolved outcomes, same-session conflict checks, historical timestamps, bounded storage/display and exiting after worker initialization failure.
- Native Windows PTY smoke: three streams reported TTY; `python -m app.cli.codeatlas --tui --no-persist` rendered at 80×24, `/file README.md` showed real file text, `/exit` restored the terminal and returned exit 0 with one `command="chat"` stdout record. This small terminal correctly hid the compass.
- [Asset checks](asset-check.json): 12 grayscale PNGs, 8 parseable SVGs, zero text bounds errors; both GIFs retain 80 × 100 ms frames and infinite looping. Pixels outside the compass remain unchanged. Version-2 colored and plain frames match exactly.
- [Browser preview checks](preview-check.json): stable input/focus during motion, preserved draft on width change, north-facing pause and working design workflow controls.
- Final read-only CLI/lifecycle review found the stopped-worker enqueue bug above; its regression failed before the fix and passed afterward. Review also checked one-record JSONL, exact approvals, TTY routing and exception cleanup retaining unknown outcomes.
- Baseline full regression before the welcome copy, layout, observed-status and compass clarity edits: **610 tests in 112.167 s; 602 passed, 8 skipped, 0 failures/errors; exit 0**. The 8 skips require an explicitly configured real Docker test image. Command: `.venv\Scripts\python.exe -m unittest discover -s tests -q`. [Raw log](../../../.tui-regression.log).
- TUI-only baseline after compass clarity revision, before welcome example removal: **72 tests in 12.833 s; all passed**. After welcome example removal, all **7 input tests passed in 4.583 s**. Inspection/Git-focused baseline regression: **25 passed**. Baseline `python -m compileall -q app tests` exited 0.
- The first sandbox run could not create three temporary Git repositories in phase7a preparation tests. A normal-permission full regression passed, and the full regression above passed again before the welcome copy and layout edits. The preparation script was not changed to bypass this restriction.
- Wheel rebuilt after the nautical compass revision with `pip wheel --no-deps --no-build-isolation`. All **68 Python modules**, including all 11 TUI modules, matched source bytes at verification. Both packaged assets match source and each compass size contains 80 plain and styled frames. Concurrent model protocol/configuration changes were preserved; the check compares the packaged README to source, allowing Windows line endings. [Wheel evidence](wheel-check.json) records dependencies and SHA-256 `fa1e58b11ea311eedf4c762c45b97414ad7ab47fa716d8fa6b50baf6e680f3af`.
- The project virtualenv intentionally has no Pillow runtime dependency. Exported-media checks ran successfully with the app's bundled development Python/Pillow. [Verification summary](verification.json) distinguishes runtime, fixture, media and unperformed checks.

### Welcome copy trim

Removed the top-right welcome sample label, the compass caption and the idle footer labels at the user's request. The runtime no longer displays the idle “可输入任务” fallback. Re-exported 120/80 PNGs, SVGs, GIFs, overview and HTML; refreshed browser proof images. Existing core/input/views tests: **15 passed**. Asset and browser preview checks passed again. Live runtime/error/approval feedback stays contextual.

### Bottom anchoring

The welcome guide, input and keyboard hints form one bottom group. The guide is a conditional two-row region outside the scrolling body, reduced from four rows when the user removed the task example. The body fills extra height, while the input grows with draft content within its existing two-to-five-row limit. The guide disappears after the first task. Actual rendered-coordinate tests cover resizing through 120×40, 80×34, 80×24, 80×40 and back to 120×40, checking the bottom row, guide/input positions, character bounds, Chinese draft, cursor and focus. The original bottom-anchoring baseline had **64 TUI tests passing**; the current seven input tests cover the compact guide. Re-exported wide/narrow PNG/SVG/GIF, overview, keyframes and HTML; asset and browser checks passed. The exported hint row is derived from canvas height and stays within one grid row of the bottom edge.

### Observed startup status

MODEL, SESSION and EXECUTION use the shared `app/tui/startup_status.py` formatter. The runtime displays the actual model configuration and request outcome, the successful session initialization/save or failure, and observed execution-backend results. Configured models remain untested until a real response. A backend name is shown with health only after its check returns. Missing backend configuration is reported as unavailable; it never defaults to a Docker label. Startup does not send model requests or launch container probes; `/status check` remains the explicit backend check.

The exported welcome, first-send header, workflow model header and status component use [local observations](startup-observation.json), captured by `capture_startup_status.py`. This capture creates no session/database, starts no container and makes no model request. The current capture observed an unconfigured model, no started preview session, and an unavailable/unconfigured execution backend. Other task workflow illustrations remain labelled design previews. Eight new status tests cover configuration, actual response outcomes, real SQLite initialization, failure states and backend checks. All **72 TUI tests**, refreshed media checks and browser preview checks passed. Wide/narrow status text stays within its allocated grid and all exported welcome formats share the same observation.

### Compass clarity revision

Replaced the sampled density mesh and gyroscope hoops with one deliberate ASCII rim, an open dial, eight fixed ticks and a long arrow with a short tail. One dim front lip preserves slight depth. Direction and length remain clear in the runtime's plain-text resource, including without per-character color. The narrow south tick sits on the rim so the long needle keeps a two-row north/south reach and a one-row tail. The wide needle keeps a four-row north/south reach. Fixed rim/ticks, unique cardinals, center, ASCII and bounds were reviewed across all 160 frames.

Re-exported the runtime resource, wide/narrow PNG/SVG/GIF, eight keyframes, detail PNG, overview and HTML. All 72 TUI tests passed in 12.833 seconds. Media and browser checks passed; the rebuilt wheel matches the current source and both assets.

### Welcome example removal

Removed the suggested task line from the runtime and both welcome previews. The remaining intro and blank line form a compact two-row guide, while the composer and keyboard hints stay at the bottom. Existing rendered-coordinate input tests confirm the example is absent, spacing is compact and draft/cursor/focus survive resizing. All seven input tests passed in 4.583 seconds; media, browser and rebuilt-wheel source parity checks passed.

### Eight-point nautical compass

Replaced the earlier needle with the approved eight-point wind rose, a single fixed rim, eight ticks and fixed N/E/S/W and center. The wide and narrow versions have separate proportions, 12-degree projection tilt, a longest primary point and fixed upper-left illumination over sixteen matte grayscale facets. Complete colored frames and legacy plain strings share one geometry/export pipeline. Runtime Lexer fragments preserve each character's gray and invalidate style-only redraws while retaining the same TextArea, draft and focus.

The first visual review found overly thin crossing lines; the final geometry keeps filled light and dark faces and a taller wide rose. Both keyframe sheets, wide/narrow PNG/SVG/GIF, editable SVG, detail PNG, HTML and overview were regenerated. Final tests: **81 TUI tests passed in 10.873 seconds**, three packaging tests passed, and targeted compilation exited 0. Media and browser checks passed. A fresh read-only review verified fixed anchors, lighting, all 160 source/export/resource frames, and 640 crop/frame combinations.

Native Windows acceptance found that an 80-column console exposes 79 drawable columns. The new failing rendered-width regression passed after accepting that reserved-column width. Actual 120×40 and 80×34 CLI runs then showed the compass and multiple 24-bit grays, restored the terminal and exited 0 with one terminal stdout record each. The tool environment's NO_COLOR was cleared only for the smoke-test subprocess; user configuration remains respected. See [native compass evidence](native-compass-check.json) and [redesign ledger](COMPASS_REDESIGN.md).

### Limits and Figma

No physical Chinese IME session or real model/network/Docker acceptance was performed for this TUI delivery. Fixture-backed tests and PTY startup do not establish those outcomes. Prior container acceptance belongs to its own project records.

Figma MCP returned the Starter plan tool-call limit. **Cloud designs remain unsynced**; the existing authorized file was the only attempted target. Editable local SVGs and the full PNG/GIF/HTML delivery are available. See [Figma sync record](FIGMA_SYNC.md). No ASCII Magic code or assets were imported.
