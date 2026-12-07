# The web client on phones and tablets

The UI in `static/` is one vanilla-JS PWA, not a desktop build plus a mobile
build. What changes between a phone, an iPad and a 27" monitor is decided by
**two independent questions**, each with its own stylesheet and its own
predicate in JavaScript.

Getting those two questions confused is the bug this layer exists to prevent:
they used to be one question called "mobile", and a 1180px iPad in landscape —
a big screen with a finger on it — got the phone layout.

---

## The two questions

| | Question | CSS | JS |
|---|---|---|---|
| **Compact** | Is the viewport narrower than 900px? | `static/css/compact.css` | `isCompact()` |
| **Touch** | Is the pointer a finger? | `static/css/touch.css` | `isTouch()` |

They are orthogonal, which gives three tiers that actually ship:

| Tier | Example | compact | touch |
|---|---|---|---|
| **Compact** | phone (any orientation), narrow desktop window | yes | phone yes, window no |
| **Wide touch** | iPad landscape, iPad Air portrait (820px is under 900 → compact; 1180px landscape is not) | no | yes |
| **Desktop** | mouse, 900px or wider | no | no |

- A phone is **both**: drawer *and* 44px targets.
- A landscape iPad is **touch but not compact**: it docks the sidebar and keeps
  the desktop shapes, at finger sizes.
- A narrow desktop window is **compact but not touch**: it gets the drawer, and
  keeps hover affordances and mouse-sized controls.

900px is the tablet line. Every iPad in landscape is above it; every iPad in
portrait and every phone is below it.

---

## The gates, and why they are different

Both stylesheets are gated on the `media` attribute of their `<link>` in
`index.html`, and **neither file wraps its own rules in an `@media` block.**

```html
<link rel="stylesheet" href="/static/css/compact.css"
      media="(max-width: 899px)">
<link rel="stylesheet" href="/static/css/touch.css"
      media="(max-width: 768px), (hover: none) and (pointer: coarse)">
<script src="/static/js/touch-boot.js"></script>
```

`compact.css` asks a question every browser answers honestly — the viewport
width — so its gate is a plain width query and **no JavaScript ever touches
it**.

`touch.css` asks a question a browser will lie about. iPadOS defaults to
desktop-class browsing in Safari *and* Chrome (Chrome on iOS is a WebKit
wrapper; Apple requires it), and in that mode it reports `hover: hover`,
`pointer: fine`, a `Macintosh` user agent and a layout width over 768px. No
media query can see an iPad. So `static/js/touch-boot.js` runs synchronously in
`<head>`, detects the one signal desktop mode does not fake — a touchscreen on
a "Mac", via `navigator.maxTouchPoints` — and **flips that one link to
`media="all"`**. It also stamps `<html data-touch-ui>`, which `mobile.js`,
`sigil.js` and `notification-bell.js` read.

Two rules follow, and both have cost real bugs:

1. **Never wrap `touch.css`'s contents in an `@media` block.** The link gate is
   what `touch-boot.js` can reach; an internal query is not, and every rule
   inside it would silently stop applying on an iPad.
2. **Never give `compact.css` the same flip.** An iPad in landscape is *meant*
   to miss it. Flipping it to `media="all"` would put a 1180px tablet back into
   the phone layout — the original bug, restored.

`touch.css` is linked **last** so it wins ties against `compact.css`.

**Which file does a rule belong in?** Ask what the rule is *for*:

- fitting a narrow width — drawer, scrim, full-screen Explorer, bottom sheets,
  stacked rows, wrapped toolbars → **compact.css**
- input modality — 44px targets, 16px inputs (below that iOS zooms on focus and
  never zooms back), hover-revealed controls made visible, safe-area insets,
  momentum scrolling, the +1px font scale → **touch.css**

A rule filed wrongly in `touch.css` shows up as a phone layout on a 1180px
iPad. A rule filed wrongly in `compact.css` disappears on the tablet that
needed it.

---

## The JavaScript mirror

`static/js/mobile.js` is the JS half of the same split and exports both
predicates:

```js
import { isTouch, isCompact } from './mobile.js';
```

- `isTouch()` — `matchMedia('(max-width: 768px), (hover: none) and (pointer: coarse)')`
  **OR** `<html data-touch-ui>`. The attribute is read once at load, so touch
  can never flip *off*: rotating an iPad cannot tear the touch UI down.
- `isCompact()` — `matchMedia('(max-width: 899px)')`, live.

There is no `isMobile()`. It was removed once every caller had been
reclassified; a single predicate is what produced the tablet bug.

`initMobile()` stamps the answers onto the body so CSS can join in:

```
body[data-touch]     the pointer is a finger
body[data-compact]   the viewport is under 900px
```

and re-stamps on either media-query change. Anything that has to *rebuild* on a
tier flip listens for the event:

```js
window.addEventListener('pernix:tier-change', (e) => {
    // e.detail = { compact: boolean, touch: boolean }
});
```

Fired after every crossing of the 900px line, in both directions. Listeners
today: the worker strip (chips ↔ one summary line), the session-header title
(rename ↔ session sheet), and `file-panel.js` (an Explorer that was a
full-screen overlay is a sibling column now, and has to give `#main` back).

### Viewport custom properties

Three properties are maintained on `<html>` and read only by `touch.css`:

| Property | Set by | What it is for |
|---|---|---|
| `--vvh` | `visualViewport.height` | iOS ignores `interactive-widget=resizes-content`: `100dvh` does **not** shrink when the on-screen keyboard opens, so the shell keeps full height and the composer ends up underneath the keyboard. `--vvh` is the height that knows about the keyboard. |
| `--vv-top` | `visualViewport.offsetTop` | A `position: fixed` shell is laid out against the *layout* viewport, so after a pinch-zoom scroll it drifts off the visible one unless offset back. |
| `--bottom-stack` | `ResizeObserver` on `#input-wrapper` + `#worker-strip` | How much bottom chrome the floating layer has to clear. Five things sit above the composer — status line, recovery notice, toasts, the service-worker update pill, jump-to-bottom — and all five used to carry a hard-coded 76px measured against an *empty* composer. |

Both viewport values are debounced by 2px: the visual viewport jitters while a
page settles (address-bar animation, rubber-banding, a moving caret), and
relayouting the shell for that is free of any visible benefit.

---

## What each tier actually changes

**Compact only** (`isCompact()` / `compact.css`)

- The sidebar is an off-canvas **drawer** with a scrim, opened by the
  hamburger or a left-edge swipe (25px edge zone, 60px threshold) and closed by
  the scrim, Escape or a swipe back. Open, it is a real modal surface: `#main`
  goes `inert`, focus moves inside, and focus returns on close. Closed, the
  drawer itself is `inert`, so Tab and a screen reader do not walk an invisible
  session list.
- The **Explorer** is a full-screen overlay that inerts the transcript behind
  it. `#main`'s `inert` is reference-counted (`setMainInert(reason, on)`)
  because the drawer and the Explorer can both cover the screen, and either may
  open while the other is closing.
- **Modals become bottom sheets**, Settings included.
- The **model picker is a bottom sheet** rather than a menu anchored to a 19px
  badge: full width, 48px rows, a scrim and Escape.
- The **worker strip is one line** — `N workers · R running · P paused · M RLM ·
  K finished`, each part present only when its count is non-zero, with a
  chevron — instead of three rows of chips. Tapping it opens the worker sheet.
- The **session-header title opens the session sheet** (pin, rename, move, copy
  id, delete) instead of swapping in an inline rename field.
- In landscape, and in portrait while the composer has focus
  (`body.composer-focused`), the session header is hidden: it repeats what the
  drawer already says, and a landscape phone has about 260px of usable height.

**Touch only** (`isTouch()` / `touch.css`)

- 44px targets on primary controls, a 28px floor everywhere else, an 11px
  legibility floor, and every hover-revealed control made permanently visible.
- Every input is at least 16px. Below that, iOS Safari zooms the page on focus
  and never zooms back out.
- Safe-area insets, momentum scrolling, and the status bar moved to the *top*
  of the screen (`order: -1`).
- One **`⋯` overflow control per row** — sessions, spaces, Explorer files, and
  an assistant reply — opening an action sheet, replacing three or four
  hover-revealed icon buttons. An answer's mouse toolbar is *Copy message* plus
  the two rating thumbs; on a finger those are 36px each and permanently
  visible, so all three become sheet rows behind one target.
- The **editor is a plain textarea**, never Monaco: `createEditor()` returns
  the `.ce-fallback` textarea when `isTouch()`. Monaco's own touch handling
  fights iOS text selection, and native selection handles are what a finger
  actually has. 16px, `pre-wrap`, `min-height: max(200px, 50dvh)`.
- Code blocks get a header strip carrying the language and the copy button, so
  the button stops covering the first line of code; code blocks and tables that
  really do overflow (`.is-scrollable`, set by `app.js`) get a soft right edge
  saying so.
- The Explorer opens with a right-edge swipe (on **any** touch width — on a
  tablet it is a docked column, but the swipe is still how you reach it).

**Wide touch** gets the touch file and not the compact one: the sidebar
**docks** as a column, the Explorer is a **side column beside the chat**
(360–560px wide) rather than a lid over it, modals stay centred cards, and the
worker strip keeps its chips — all at finger sizes.

---

## The sidebar's width

Resizable with a mouse and, on a docked tablet, with a finger.
`#sidebar-resizer` is a 6px strip pinned to `calc(var(--sidebar-w) - 3px)`.
`compact.css` hides it under 900px, so a phone's drawer keeps the width its
stylesheet gives it. In `touch.css` at 900px and wider, the sidebar resizer and
the Explorer's `.fp-resize-handle` become 24px strips with a visible grip and
`touch-action: none`, so Safari hands the whole gesture to the pointer
listeners instead of scrolling or swiping back.

`--sidebar-w` defaults to 270px (`tokens.css`) and 220px under the existing
`max-width: 1024px` rule, and is read by `layout.css`, that rule, and
`touch.css`'s own Explorer-width clamp — none of which know a drag ever
happened.

Dragging calls `gate.apply(clamp(e.clientX))` on every `pointermove` — the
sidebar starts at `x = 0` on this tier, so the pointer position *is* the width
— and writes `localStorage['pernix:sidebar-width']` once, on `pointerup`, not
on every move. The clamp is 200px to whichever is tighter of 520px or 45% of
`window.innerWidth`, re-applied on window resize so a width chosen on a
monitor cannot eat half of a laptop screen. With the handle focused, ArrowLeft
/ ArrowRight move it 16px a step and Home/End jump to the ends, storing
immediately; a double-click clears the stored value back to the stylesheet
default.

`static/js/sidebar-boot.js` — same reasoning as `theme-boot.js` next to it in
`<head>`, and unable to be inline for the same CSP reason as `touch-boot.js`
— applies a stored width to `<html>` before first paint, so a returning
visitor's sidebar does not lay out at 270px and animate to a stored 420px on
every load. It publishes the storage key, the range and the clamp function on
`window.__pernixSidebarWidth`, and `sidebar.js` (the drag, the keyboard steps,
the reset) reads that published copy rather than keeping a second one that
could drift from it.

---

## The action sheet

`static/js/components/modals/sheet.js` exports one primitive:

```js
const choice = await actionSheet({
    title: 'Deploy the new build',              // the sheet's accessible name
    items: [
        { id: 'pin', label: 'Pin to top', icon: 'pin' },
        { id: 'delete', label: 'Delete', icon: 'trash', danger: true },
    ],
});   // -> 'pin' | 'delete' | null  (cancel, Escape, backdrop)
```

Deliberately **not** `role="menu"`: that asks a screen reader for arrow-key
navigation the app does not implement, while `openOverlay()` already provides a
named dialog, a focus trap, Escape and focus restoration. The sheet is a
`.modal-card`, so `compact.css` renders it as a bottom sheet and `modals.css`
centres it as a card above 900px with no work in the component. Two calls never
stack — the first is superseded and resolves `null`.

`sidebar.js` exports `openSessionSheet(sessionId)` for the one session menu
that the drawer row, the header title and anything else can share.

---

## The expand editor

`static/js/components/compose-editor.js`, opened by the composer's
`#expand-btn`. The composer rests at two lines and grows to 40dvh; this is
where a multi-paragraph brief actually gets written.

```js
window.PernixComposeEditor.open({
    value: textarea.value,          // what to show — the editor never reads
                                    // the composer itself
    onChange: (v) => { ... },       // every keystroke, throttled to 80ms
    onSend:   (v) => { ... },       // the user asked to send; closes after
    onClose:  ()  => { ... },       // gone; put focus back in the composer
});
window.PernixComposeEditor.close();     // keeps the draft, fires onClose
window.PernixComposeEditor.isOpen();    // -> boolean
```

**One copy of the text, not two.** `onChange` is the only channel out, and it
is flushed before `onSend` and before `onClose` run — so a send fired 20ms
after the last keystroke posts what is on screen, not what was there 20ms ago.
Nothing is written back on close, which is why "Escape keeps the draft" needs
no special case: the composer's textarea and its localStorage draft were never
not the source of truth. A caller whose `onClose` writes text back will see a
sent message reappear in the composer; that is the one thing it must not do.

**Two shapes, one component**, chosen by the same verdict `mobile.js` reaches
(`body[data-touch]`, ORed with `<html data-touch-ui>` and the touch media
query, so it is right even before `initMobile()` has run). A fine pointer gets
a centred dialog — 70vw x 70vh, floors of 560x360, a 1100px ceiling, bindings
spelled out along the footer. A finger gets a full-screen sheet with a top bar
of Cancel · Compose · Send at 44px, 16px text, safe-area insets, and the height
pinned to `--vvh` / `--vv-top` so the keyboard cannot cover the line being
typed. A window dragged across 768px while the editor is open rebuilds it in
the other shape, carrying the text, the selection and the scroll across.

It is deliberately **not** a `.modal-card`: `compact.css` rewrites that class
into a bottom sheet and `touch.css` into a 44px-target sheet, and this dialog
already has its own answer for a finger. It keeps `.modal-overlay` — a scrim
and a centring context — and overrides it from an ID so the bottom-sheet
alignment cannot reach it. `openOverlay()` supplies the dialog role, the name,
the focus trap, Escape and focus restoration, exactly as it does for the action
sheet.

It publishes a **global** rather than being imported by `app.js` because the
arrow only points one way: the composer calls the editor, the editor never
calls the composer. `index.html` loads it as its own module `<script>`, so it
shares one module registry — and one `a11y.js` overlay stack — with `app.js`.

---

## The State timeline

`static/js/components/modals/timeline.js`, opened by the state badge in the
status bar. Three tabs, in reading order:

| Tab | What it is | Where its data comes from |
|---|---|---|
| **Lane** (default) | One row per **turn**, oldest at the top | `GET /api/sessions/{id}/turns` |
| **Map** | The state machine itself as one inline SVG, with a dwell-time bar and a tool tally under it | `/state-log` |
| **Timeline** | Every transition and tool call interleaved by timestamp, grouped into collapsible turns, with a filter bar | `/state-log` + the transcript |

**A lane row** is a mono label (`T17`, plus `↳ T9` when the turn continued a
question or a worker wait, and `·2` for a retry), a bar, and the turn's
duration. The bar is the turn's **phases** as proportional segments — each row
normalised to its *own* `elapsed_ms`, so the shape of a four-second turn and a
forty-minute one are comparable and only the duration at the right edge tells
them apart. A phase under 1.5% still draws at a 3px floor, so it stays
hoverable. **Tool calls are 2px ticks** placed by the time the call was issued;
an errored call's tick takes `--error`. A turn still running gets a pulsing end
marker and reads its elapsed as so-far. A row is a `role="button"`: Enter or
Space opens its Story, Arrow Up and Down move between rows, and the selected
row carries `aria-current`.

Every colour is a `--state-<name>-{fg,bg}` token from `tokens.css`, referenced
from the element's own inline style as a `var()`. Nothing in this modal
resolves a token to a hex string in JavaScript any more, so a theme swap
repaints all three tabs with no JS involved at all. That is a rule rather than
a preference: the bridge that used to exist is where the "every state painted
black in both themes" bug of `3deb575` lived, twice.

**The Map** is the state machine, not this session's trace of it: all ten
states of `sessions/state_v2.py` and all 31 distinct edges of its `TRANSITIONS`
table, laid out once by hand in `timeline.js` — a coordinate table, a viewBox
sized to the drawing, and `document.createElementNS`. The edges this session
took are solid and carry their count, the rest stay faint, an
invariant-violation edge takes `--error`, and the state the session is in is
outlined in `--accent` — pulsing, like the status bar's badge, while the turn
is still running. Activating a state filters the Timeline tab to it.

Mermaid drew this until 3.3 MB of it was measured against ten fixed states.
Three things it cost, each of which the SVG does not: a megabyte-plus parse on
the first open of the tab; a `classDef` syntax that is comma-separated and
therefore cannot carry a `color-mix()`, so every colour had to be resolved to
`#rrggbb` through `theme.js`'s `hex()` — the colour bridge above, and the whole
of that bug; and a laid-out diagram wide enough to scroll the modal sideways on
a phone, where the hand-drawn one is a viewBox that scales to whatever width it
is given.

**The Story** under the lane is the selected turn (the newest, on open) in the
order the agent lived it — four disclosure cards, all reading fields of that
same turn record:

- **Plan** — the `scout` report: the approach, the tools as chips, the
  rationale, any recalled memory (folded), and the scout model, its latency and
  a badge for `from_cache` / `from_fallback` / `reused_prior`.
- **Act** — the turn's tool calls, errors first, then the token bill. A
  `cost_estimate` of `null` prints *nothing*: an unpriced local model has no
  cost, which is not a cost of zero.
- **Verify** — the turn's `reflect` rows (worker-check rows; LLM grades on
  older turns) with their verdict chips. Gate result rows are no longer
  drawn: the gate runner was removed and migration v51 deletes its rows.
- **Remembers** — compactions and notices. Omitted entirely when there are
  none.

The Timeline tab's turn headers each carry a **Story** button that switches to
the Lane with that turn selected, so the two readings of one turn stay joined.

**While a turn runs**, with the modal open, all three tabs move rather than
waiting for a reload. The running lane row's open segment grows and its
duration ticks once a second, off one interval for the whole modal that stops
with the page and picks the elapsed back up from the wall clock on the way in.
A `tool.start` puts a tick on that row at *now*, drawn in `--accent` until its
`tool.call` marks it done — in `--error` if it failed — because a bar that only
grows a tick when a result arrives is a bar on which a four-minute call reads as
an unexplained gap. A state change closes the open segment and opens the next
one in place, with no refetch; the map's lit state follows the same transition
and the edge just taken flashes once; and the Story's Act card grows and
finishes the same two rows, when the turn being told is the running one.

What still comes from the server is everything the client cannot know. A
debounced refetch of the newest turn page fills the Plan card once the scout
report has been written, and one extra pass two seconds after the turn parks
fills Verify and Remembers, whose rows are written *after* the transition that
ends the turn. That refetch replaces the running record wholesale, so
everything the client added is keyed — by `call_id` where there is one,
otherwise by the call's ordinal among same-named calls in its turn, which is
what the server's own ordering agrees with — and merged rather than
concatenated. Phases merge by index, because both lists are the same sequence
and a start-time tolerance either duplicates the open phase or swallows a real
one. **Both sides of that merge are keyed the same way**: key only the client's
additions and the first refetch is right while every one after it appends the
server's own rows again, once per refetch for the rest of the turn.

The endpoint is the read model, not a slice of the other two: it does the join
server-side that this modal used to do in the browser after downloading the
whole state log *and* the whole transcript. See "Get Turns" in
[`docs/api.md`](../api.md) for the record's shape and for what a turn, a phase
and `was_error` each mean.

---

## The composer

One card, two layouts, and a handful of state classes. The DOM is a contract:
`app.js` drives it, `layout.css` and `touch.css` lay it out, and the expand
editor is a separate module that may not be loaded at all.

```
#input-wrapper[role=group][aria-label="Message composer"]
  #queued-chip                (hidden unless an injected message is pending)
  #file-chips
  #composer                   the card
    textarea#msg-input        rows=2; enterkeyhint set by JS
    #composer-banner          hidden; the long-paste offer, with
                              #banner-text, #banner-attach, #banner-keep
    #composer-row
      #stop-btn  #attach-btn  #expand-btn  #voice-btn
      .grow
      #composer-count  #composer-hint  #send-btn
```

`#composer` carries four state classes, all set by `_syncComposerState()`:

| Class | When | What it does |
|---|---|---|
| `.is-focused` | the textarea has focus | available to both stylesheets |
| `.is-multiline` | the text wraps or holds a newline | available to both stylesheets |
| `.is-streaming` | a turn is running | accent border, and the placeholder that says the text joins the running turn |
| `.is-rest-inline` | **touch only**, empty and unfocused | folds the control row back onto the text line |

`.is-rest-inline` is the one structural difference between the tiers. On a
finger the controls sit under the text as soon as the composer is touched, but
an untouched one is a single 56px row: `touch.css` puts `display: contents` on
`#composer-row` so its buttons become flex items of the card itself and can be
ordered around the textarea, and hides everything the folded row has no width
for. `app.js` only ever sets the class when `isTouch()`.

**The size numbers all live in CSS.** `#composer` carries `--composer-size`,
`--composer-lh`, `--composer-pad-y`, `--composer-lines` and `--composer-target`;
the textarea's `min-height` is computed from the first four, and `touch.css`
re-tunes the same layout by overriding three of them. `_growComposer()` reads
the *computed* `max-height` back rather than keeping its own copy of the cap —
40dvh on a desktop, `min(200px, 30dvh)` on touch — so the ceiling is written
down once.

Measuring the text is the one subtle part. `height: auto` on a `textarea`
reports the `rows` attribute (2), and `height: 0` alone reports whatever
`min-height` is holding the box to, so `_growComposer()` collapses **both** for
a single `scrollHeight` read and then restores the floor, which wins over the
height it sets. That is also where the multi-line verdict comes from.

**The expand editor is optional.** `#expand-btn` is hidden unless
`window.PernixComposeEditor` is present, re-checked on every composer event and
again on the click, and the module is called through
`open({ value, onChange, onSend, onClose })` — nothing else in `app.js` knows
about it.

---

## Sending a message from a keyboard

`shouldSendOnKey(e, { enterSends, touch })` in `app.js` is the whole decision,
and it is pure so a test can ask it directly:

- **Ctrl+Enter / Cmd+Enter always sends**, on every device and in either
  setting. This is the answer for a tablet with a keyboard attached.
- Shift+Enter is a newline; Alt+Enter is not ours to take.
- An Enter that commits an IME candidate (`isComposing`, or `keyCode === 229`)
  is never a send.
- Otherwise the preference decides.

**Enter sends the message** lives in Settings → Providers & models → *This
browser*. It is stored in `localStorage['pernix:enter-sends']`, announced as
`window` event `pernix:enter-sends`, and is **not** part of the settings
payload or of Save — like Appearance, it belongs to the device.

Its default differs by device, which is the point: on a desktop Enter has
always sent and Shift+Enter is the newline everyone knows, but on a phone Enter
*is* the on-screen keyboard's newline key with a send button an inch away. So
the default is `!isTouch()`. `#composer-hint` follows the resolved state —
"Enter to send · Shift+Enter new line" or "Ctrl+Enter to send · Enter new line"
— because a composer that claims "Enter to send" while its Enter makes a new
line is worse than one that says nothing. On touch, where the hint is hidden,
the same three sentences (including "Tap send") still reach `title` and
`aria-description`, and `enterkeyhint` labels the soft keyboard's return key.

The hint is also the switch: clicking it writes the same localStorage key and
fires the same `pernix:enter-sends` event the Settings row does, so the two
places that state this preference cannot drift apart.

---

## Three streams per tab, and the six-connection budget

Every open tab holds **three** `EventSource` connections: the session stream
(`sse.js`), `/api/notifications/events` (`notifications.js`) and
`/api/jobs/events` (`components/jobs-indicator.js`).

**Over TLS (every network install) this budget no longer applies.** Since
v3.4.0 `run.py` serves with Granian, which negotiates HTTP/2: every stream and
request of every tab shares one connection. Check with devtools → Network →
Protocol, which reads `h2`.

**On plain HTTP it still does.** Browsers speak HTTP/2 only over TLS, so a
local install without TLS runs the deprecated uvicorn fallback on HTTP/1.1,
where Chrome allows six connections per host — two windows (a second tab, or
the installed app alongside a tab) spend the whole budget on streams, and
every further `fetch` queues in the browser indefinitely: it never reaches the
server, so it appears in no access log and shows as "pending" in devtools. A
dismiss, or a send, simply hangs. The hidden-tab scheme below exists for this
case and stays on everywhere, since it also saves server work.

So a hidden tab gives two of its three back. `document.hidden` starts a 5 s
grace (`STREAM_HIDDEN_GRACE_MS`, exported from `notifications.js` and imported
by the jobs indicator, so there is one number); if the tab is still hidden
when it expires, the notifications and jobs streams close. On return they
reopen and catch up — the jobs indicator re-`GET`s `/api/jobs/status`, and
`notifications.js` fires `pernix:bell-update`, which is this app's existing
"refetch `/api/notifications` now" signal. A hide and show inside the grace
closes nothing, so alt-tabbing costs nothing.

The session stream follows on a longer grace (`SESSION_HIDDEN_GRACE_MS`, 30 s,
in `sse.js`) and one extra condition: it closes only while the session is
idle. `app.js` registers the check with `setStreamBusyCheck` (`state.streaming`
or a busy `state_v2`); until it does, the answer is "busy", so an unknown state
never closes the stream that would show a turn's end. Mid-turn the timer just
asks again later. On return the stream reopens from the last event seen
(`last_event_id`) and emits `sse.reconnected`, so `app.js` reconciles anything
that happened while it was closed. A hidden, idle tab then holds no
connection at all. (Until 2026-11-04 this stream was exempt, and one
connection per hidden tab plus keep-alive sockets was still enough to fill the
pool.)

The service worker backs this up for page loads: a navigation that has not
had a first byte within 3 s (`NAV_NETWORK_TIMEOUT_MS` in `sw.js`) is answered
from the cached app shell, and the network answer, when it comes, refreshes
that cache. A reload can no longer sit for a minute behind someone else's
streams.

`loadSessions()` is guarded for the same reason a pool is finite: calls while
one is in flight, or within 250 ms of the last start, share one trailing
fetch, and a burst of more than 20 in 5 s logs its caller's stack once a
minute (`[pernix] session list asked for …` in the console).

---

## The notification bell

`components/notification-bell.js` owns the bell in the status bar and its
panel. The badge is a **number** for what needs the user — open questions
(`/api/questions`) plus `needs_you` from `/api/notifications/counts` (open
`interrupt` rows) — and a **dot** when the number is zero but `bell` (open
quiet rows) is not. `log` rows never touch it. The badge polls only the two
cheap endpoints: every 15 s with the panel closed, every 5 s with it open, and
at once on `pernix:bell-update`.

The panel has two tabs (`role="tablist"`, arrow keys move between them):

- **Needs you** — questions, then open interrupt rows, then open bell rows,
  each newest first. Every row has Dismiss; **Clear** calls
  `POST /api/notifications/dismiss-all` (questions stay). Dismiss is soft.
- **Activity** — `view=log`, a day at a time under sticky day headers, with
  area filter chips built from the areas seen, `×N` on a row that folded
  repeats, dismissed/resolved rows in a quiet style, and **Load more** paging
  with `before`. Opening the tab calls `read-all`, but the header keeps
  saying "N new since your last visit" (and the rows keep their New tag) for
  the rest of that visit; **Mark all read** clears it.

A row's `link` becomes an Open button: a session opens through the same
`selectSession` the session chip uses; a tab opens its owner —
`openFilePanel({tab})` for `skills`,
`jobs`, `mcp` and `dream` (→ `memory`), `openSettings()` for `settings`.

`notifications.js` raises an OS notification for a `dialog.notification`
event only when `shouldAlert()` says so: `tier === "interrupt"`, or no tier at
all (a pre-v42 server). Bell and log rows and `resolved` refreshes only
dispatch `pernix:bell-update`.

The UI gate's `bell_tiers` pass (last in m2, because it dismisses a row and
marks the log read) asserts the badge, the dot, both tabs, soft dismiss, Mark
all read, the area filter, and that the panel fits 375px with 44px targets on
touch; `seed.py` writes one row of each tier, a ×3 repeat and a dismissed row.

## Gotchas

- **Deploy skew.** `static/sw.js` precaches the stylesheets and modules by
  name. Straight after a deploy the first load can pair a cached `mobile.js`
  with new stylesheets (or the reverse) and look subtly wrong. One reload
  clears it. If you add or rename a file under `static/`, add it to the
  precache list.
- **`isMobile()` is gone.** Reach for `isCompact()` for anything about layout
  and `isTouch()` for anything about the pointer. An import of the old name is
  a load error, which is the intended outcome — a silent default to one of the
  two is exactly the bug the split was for.
- **A headless browser cannot reproduce the iOS keyboard.** `--vvh` exists for
  a failure (iOS 15–18 not shrinking `dvh` for the on-screen keyboard) that no
  automated check sees, and the same is true of native text selection, rotation
  with the keyboard up, and VoiceOver's reading order. Those have to be checked
  by hand on real hardware:
  [`docs/mobile-device-checklist.md`](../mobile-device-checklist.md).
- **There is an acceptance gate for the rest.** `tools/ui-gate/run.sh` drives
  an isolated seeded instance across seven viewports and asserts the tier
  contracts, the touch floors and a desktop layout baseline. Run it before and
  after any change to these files; see
  [`tools/ui-gate/README.md`](../../tools/ui-gate/README.md).
