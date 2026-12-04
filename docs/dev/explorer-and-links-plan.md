# Explorer + chat links plan (2026-12-03)

Four asks, audited by four read-only Opus agents. Line numbers are as of
branch `inkling-reasoning` @ 410e685 plus the uncommitted `/wsview/` change.

## 0. Already done / in flight

- 410e685 LIVE: workspace pages run scripts (CSP `sandbox allow-scripts …`,
  never `allow-same-origin`). Verified on the box: game runs, token unreadable,
  API unreachable.
- UNCOMMITTED: `.html` under `/workspace/` 302s to `/wsview/<grant>/<path>`, a
  signed, 1 h (was 12 h), read-only grant for the page's own folder, so sibling
  `.js/.css/.png` load (a sandboxed page sends no cookie). Targeted tests pass;
  the full `check.sh` pytest run failed and the cause is not yet found. Must be
  green before ship.

## 1. Explorer: Delete in the file view + mobile "stuck" Open/Download

Findings
- Viewer toolbar `static/js/components/file-panel.js:1556-1602` has edit/open/
  download, no delete. Rows already have delete (× :1286, "⋯" sheet :1197,
  swipe :1937).
- BUG: `deleteEntry` (:1914) always uses `_scopeSid`, not the open file's own
  scope (`_fileScope(file)` :1354).
- Trap: `manifest.json` is `display: standalone, scope: /`. In an installed
  iOS/iPadOS app, `window.open` (:1586) and `a[download]` (:1180) to an in-scope
  URL load the file in the app's own web view with no way back. Same in
  `lightbox.js:38-57`.

Plan
1. `mobile.js`: `isStandalone()` (display-mode standalone || navigator.standalone);
   reuse in `notification-bell.js:419`.
2. `deleteEntry(path, type, sid=_scopeSid)`; viewer gets a danger Delete that
   passes `_fileScope(file)`, checks unsaved edits first, none for memory files.
3. Standalone only: Open → full-screen in-app overlay (`openOverlay` pattern,
   iframe with `PAGE_SANDBOX`, big Close in the safe area). Download → fetch blob,
   `navigator.share({files})` (iOS "Save to Files"), else blob `a[download]`.
   Pre-fetch when the viewer opens so share keeps the user gesture. Same in lightbox.
4. Tests: js_harness for scoped delete, standalone Open/Download branches;
   pytest for DELETE `?session_id=` hitting only the incognito root.

## 2. Explorer thumbnails

Findings
- Listing `api/routers/workspace.py:95-178`: no paging, sync scandir on the loop.
- Rows use glyphs (`file-panel.js:1279`), `icons.js` lacks image/film/music.
- Pillow 12.3 is present but NOT in `requirements.txt`; ffmpeg is in the image.
- `<img>` same-origin sends the Lax cookie; no blob dance needed.

Plan
1. `GET /api/workspace/thumb?path=&size=&session_id=&v=` next to video-preview.
   Sizes 64/128/256, WebP. Pillow `draft`+`exif_transpose`+`thumbnail`
   (`MAX_IMAGE_PIXELS` set, bomb caught); video poster via `ffmpeg -ss 1 -frames:v 1`
   (15 s timeout). Cache in `_preview_dir_for(file)/"thumbs"` (incognito stays in
   the session folder and dies with it). Own `Semaphore(3)` (the video one can be
   busy 30 min). Failures remembered → 415, client falls back to the icon.
   `Cache-Control: private, max-age=31536000, immutable` keyed by `v=<mtime>`.
2. SVG: never rasterized; `<img src=/workspace/x.svg>` (scripts can't run in img).
3. Client: lazy `<img>` per row via one IntersectionObserver, ≤4 in flight,
   `saveData` → icons only, onerror → icon. Proper icons in `icons.js`.
4. Add Pillow to `requirements.txt`.
5. Tests: `tests/test_workspace_thumbs.py` (size, cache hit, mtime key, 403, 415,
   incognito isolation, ffmpeg-skip) + js_harness (no src before observe).

## 3. Explorer multi-select + zip

Plan
1. State `_wsSelected` (Set), `_wsAnchor`, `_wsSelectMode`; cleared on folder/
   search/scope change; pruned after reload.
2. Desktop: Ctrl/Cmd toggle, Shift range over the sorted visible list, marquee
   drag from empty space (mouse only), Ctrl+A in the tree, Esc clears.
   Touch: long-press (500 ms) or a "Select" button enters checkbox mode; swipe
   and "⋯" off while selecting.
3. Selection bar (`role=toolbar`): "N selected", Select all, Download .zip,
   Delete, Clear. Delete = one confirm listing up to 5 names, then the existing
   DELETE per path, failures reported, one reload.
4. `POST /api/workspace/zip {paths, session_id}`: per-path traversal check,
   `os.walk(followlinks=False)`, no symlinks out, names relative to the common
   parent, limits (2000 paths / 20k files / 2 GB → 413), ZIP_STORED for media,
   temp file under data/cache, returns a 5-min single-use signed GET URL; the
   GET streams it with Content-Length and deletes it after. Client navigates to
   that URL (no blob in memory; works in iOS standalone with
   `Content-Disposition: attachment`).
5. Tests: pytest (traversal, folder names, symlink excluded, limits, incognito,
   ticket expiry/single use/bad sig, temp removed) + js_harness (selection rules,
   one confirm, one DELETE per path).

## 4. Chat links

Root causes
1. The system prompt tells the agent to share `http(s)://localhost:<port>/workspace/…`
   (`core/context/compiler.py:545-556, 765, 780`; `system_map.py:50,146`;
   `core/extensions/web/__init__.py:1328`). On another device that is the user's
   own machine.
2. Hrefs are never normalized; only media gets `workspaceFileSrc` (`render.js:180`).
   A relative `frog-pond/x.html` resolves to `/frog-pond/x.html`, which no route
   serves. `file://` is stripped by DOMPurify.
3. `app.js:6620-6640` passes the full localhost URL to `openWorkspaceFile`.
4. BUG: video/audio/page-preview `src` lacks `?session_id=` in incognito
   (`render.js:342-367`) → loads the shared workspace.
5. BUG: `sw.js:160-192` caches ANY ok navigation as the app shell (`put('/')`)
   and serves the shell after 3 s → opening a workspace file in a tab can
   overwrite the shell, and a slow load can show the SPA instead.

Recommended: both a client rewrite and a root alias
1. Server: factor `_serve_workspace_get`; add `GET /{path:path}` registered LAST,
   serving only existing workspace files, token still required, same sandbox/
   `/wsview` redirect, `?session_id=` honored. Reserved first segments refused
   (`api static workspace wsview docs redoc openapi.json sw.js favicon.ico`),
   plus a guard test that every top-level route is reserved.
2. Navigation 401 on a file path → 302 `/?next=<path>`; the SPA logs in then
   opens it. Never put the token in a link.
3. `sw.js`: shell cache/fallback only for `pathname === '/'`.
4. `render.js` `chatLinkHref()`: strip `http(s)://(localhost|127.0.0.1|0.0.0.0|[::1])(:port)`
   when the path is a workspace path or the port matches ours; map
   `/app/data/workspace/…` and `file://…` (via marked `walkTokens`, before the
   sanitizer); emit `location.origin + '/' + path` (or `/workspace/` when the
   first segment is reserved), plus `?session_id` for incognito; mark with
   `data-ws-path` for the view button. External links unchanged.
5. Prompt text: "To view a file yourself use {base_url}/workspace/<path>. When
   sharing with the user write a relative link like `[Frog pond](frog-pond/frog-pond.html)`;
   never localhost, container paths or file://."
6. Tests: router (alias, reserved, `api` folder not shadowing, 404/403, incognito,
   nav 302 vs XHR 401), compiler prompt, js_harness link cases, SW shell guard.

Note: an HTML link still lands on `/wsview/<grant>/…` after the redirect, so the
address bar won't keep the clean root URL.

## Suggested order

1. Finish §0 (find the check.sh failure, ship `/wsview/`).
2. §4 bugs that cost the most: SW shell overwrite, incognito media scope, prompt
   text, client link rewrite. Then the root alias + `?next=`.
3. §1 (small, includes the scoped-delete bug).
4. §2 thumbnails, then §3 multi-select/zip (both touch `_renderEntries`; do in
   sequence, not in parallel).

## Open decisions

1. Links: root form (`/frog-pond/x.html`) or keep `/workspace/…` in chat?
2. A "copy shareable link" (signed `/wsview` grant) for devices not logged in?
3. In-app viewer + share sheet: installed app only, or all touch devices?
4. Thumbnails: list thumbnails only, or also a grid view? Folder covers? HEIC?
5. Multi-select: Space selects and Enter opens? Zip limits 2 GB / 20k files OK?
