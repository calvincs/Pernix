// Pernix — SSE client with health monitoring and reconnection

import { isOnline, authHeaders } from './api.js';

// Auth token is sent via cookie (set by api.js setAuthToken), no query params needed

let _source = null;
let _onEvent = null;
let _sessionId = null;
let _lastEventTime = 0;
let _healthTimer = null;
// Tracked here (separate from app.js's _lastSeq) so the watchdog can pass it
// on reconnect via query param — EventSource cannot set request headers, so
// `Last-Event-ID` is unreachable for JS-driven reconnects.
let _lastSeq = 0;

// Monotonic connection generation. Session-id equality alone cannot answer
// "does this late result still belong to the live stream?" — A → B → A puts
// the same id back on screen behind a *different* connection, and a probe
// issued for the first A passes an id check while owning nothing. Every
// EventSource this module opens is stamped with the generation that created
// it, and every recovery request re-checks BOTH the generation and the source
// it owns after each await, before disconnecting, rebuilding, moving the
// cursor or announcing a deletion.
let _connGen = 0;
// Aborts in-flight recovery fetches whose connection has gone away. Abort
// races resolution, so it is an optimisation on top of the generation check,
// never a replacement for it.
let _recoveryAbort = null;

// Single source of truth for every event type the server may emit on the
// per-session SSE stream. EventSource only dispatches to listeners registered
// by exact `event:` name — the API has no wildcard listener, so the client
// cannot fail open here. An event missing from this list is dropped before JS
// ever sees it, and because `seq` rides on the payload, _lastSeq never
// advances for it either; gap-detection in app.js then fires a spurious soft
// reload when the next subscribed event arrives. The symptom (a transcript
// that reloads itself) points nowhere near the cause (a name added in Python).
//
// tests/test_sse_event_sync.py enforces this list against the emitters in
// core/, sessions/, api/ in both directions, so drift fails the suite instead
// of shipping. Add the name here when that test tells you to.
const EVENT_TYPES = [
    // Stream lifecycle
    'stream.token', 'stream.reasoning', 'stream.done', 'stream.error',
    // Replay control frame: the server's answer to a cursor, carrying whether
    // the replay it just performed was complete (see api/streaming.py).
    'stream.resume',
    'stream.fallback', 'stream.retry', 'stream.reset', 'stream.length_continuation',
    'stream.budget_exhausted',
    // Tools / context / scout
    'tool.start', 'tool.call', 'tool.call.intercepted',
    'context.compacting', 'context.compacted', 'context.reset',
    'context.view_pruned', 'context.trim_floor',
    'scout.start', 'scout.step', 'scout.done',
    // Session lifecycle
    'session.queued', 'session.title', 'session.cancelled',
    'session.state_changed', 'session.prompt_rejected',
    'session.waiting_llm', 'session.message_combined',
    'session.message_combine_skipped',
    'session.queue_dropped', 'session.queue_full',
    'session.queue_removed',
    // Archive/restore from another tab (or a Storage-tab sweep): the
    // composer is the half that cannot wait for the next list poll.
    'session.archived',
    // Goals (budget checkpoints + auto-continuation)
    'goal.budget_exceeded', 'goal.continuation',
    // Injected mid-turn messages
    'message.injected', 'message.consumed',
    // Workers
    'worker.started', 'worker.done', 'worker.failed', 'worker.resumed',
    // Steering delivery, confirmed or refused by the worker after the tool returned.
    'worker.steered', 'worker.steer_rejected',
    // Auto-resume declined because the parent already collected the results.
    // No UI of its own — registered so the event does not stall seq tracking.
    'workers.resume_skipped',
    // RLM runs (recursive processing — live progress on the parent's stream)
    'rlm.started', 'rlm.activity', 'rlm.heartbeat', 'rlm.done',
    // Partial save (mid-stream persistence)
    'partial.saved',
    // Ask-user dialogs (questions + notifications + replies)
    'dialog.question', 'user_question',
    'dialog.answered', 'dialog.dismissed', 'dialog.notification',
    // Browse (visible web-tool activity)
    'browse.start', 'browse.done',
    // Reflect (post-turn verification)
    'reflect.start', 'reflect.done', 'reflect.skipped',
    'reflect.retry', 'reflect.exhausted', 'reflect.escalate',
    'reflect.budget_exhausted', 'reflect.circuit_breaker',
    'reflect.deferred_scheduled', 'reflect.deferred',
    // Eval (autonomous evaluation pass) + goal gates
    'eval.start', 'eval.pass', 'eval.done', 'eval.retry', 'eval.exhausted',
    'gates.done',
    // Snooze (idle-time consolidation)
    'snooze.start', 'snooze.activity', 'snooze.done',
    // Model switches (mid-turn override + scout-routed pill)
    'model.divider', 'model.override',
    // Incognito session: something left, or may have left, this machine
    'incognito.egress',
    // A paid external model is working for this session (worker, call_model, RLM)
    'model.external',
    // Turn boundary (safety-net for button reset)
    'turn.complete',
    // Forced follow-up (harness kept an idling agent working in-turn)
    'turn.forced_followup', 'turn.forced_followup_outcome',
    // Late correction (a rapid-fire edit landed after the answer was compiled)
    'turn.late_correction',
    // Round-budget renewal (the harness opened a fresh window of tool rounds)
    'turn.round_renewal',
];

window.addEventListener('pernix:offline', () => {
    if (_source) { _source.close(); _source = null; }
    if (_healthTimer) { clearInterval(_healthTimer); _healthTimer = null; }
    _connectionState = 'disconnected';
    _updateHealthIndicator('disconnected');
});
window.addEventListener('pernix:online', () => {
    // A stream the hidden-tab scheme closed comes back when the tab does, not
    // when the network does: reopening it here would hand a background tab
    // its connection back the moment wifi returned.
    if (_closedForHidden) return;
    _resumeStream();
});

/**
 * Reopen a stream that was closed without disconnectSSE() — by the offline
 * handler or by the hidden-tab scheme — from the last event we saw.
 */
function _resumeStream() {
    if (!(_sessionId && _onEvent && !_source)) return;
    const handler = _onEvent;
    // The socket was closed without calling disconnectSSE(), so _lastSeq
    // still names the last event we saw: hand it back as a replay cursor
    // instead of silently starting a new stream from "now" and losing
    // whatever arrived while we were away.
    const cursor = _lastSeq > 0 ? _lastSeq : null;
    const sid = _sessionId;
    connectSSE(sid, handler, { cursor });
    // connectSSE opens a brand-new source, so its own "first open" is not a
    // reconnect from EventSource's point of view — but it is one for us: we
    // were disconnected and may have missed a whole turn.
    handler({ type: 'sse.reconnected' });
}

// ---------------------------------------------------------------------------
// Hidden tabs give the session stream back too (2026-11-04)
// ---------------------------------------------------------------------------
// notifications.js explains the budget: HTTP/1.1, six connections per host,
// three EventSources per tab. Since 2026-09-14 a hidden tab closes the two
// shared streams and keeps this one, so a background tab can still show a
// finished turn. That still left one connection per hidden tab, and two
// windows plus their keep-alive sockets were enough to fill the pool again: a
// reload sat for exactly 60 s before its first byte (box trace, 2026-11-04).
//
// So this stream joins the scheme with one condition the shared ones do not
// need: it closes only while the session is idle. Mid-turn it stays open —
// that is the case the exemption was for — and the timer asks again later.
// Coming back reopens from the last event seen and announces a reconnect, so
// app.js reconciles anything that happened in between.
export const SESSION_HIDDEN_GRACE_MS = 30000;
let _hiddenTimer = null;
let _closedForHidden = false;
// Until app.js says otherwise, assume a turn is running: an unknown state
// must never close the stream that would show its end.
let _busyCheck = () => true;

/** app.js registers how to tell whether the open session is mid-turn. */
export function setStreamBusyCheck(fn) {
    _busyCheck = typeof fn === 'function' ? fn : () => true;
}

function _armHiddenClose() {
    _hiddenTimer = setTimeout(() => {
        _hiddenTimer = null;
        if (document.visibilityState !== 'hidden' || !_source) return;
        let busy = true;
        try { busy = !!_busyCheck(); } catch { busy = true; }
        if (busy) { _armHiddenClose(); return; }
        _source.close();
        _source = null;
        if (_healthTimer) { clearInterval(_healthTimer); _healthTimer = null; }
        _closedForHidden = true;
    }, SESSION_HIDDEN_GRACE_MS);
}

function _onSessionVisibility() {
    if (document.visibilityState === 'hidden') {
        if (_hiddenTimer || !_source) return;
        _armHiddenClose();
        return;
    }
    if (_hiddenTimer) { clearTimeout(_hiddenTimer); _hiddenTimer = null; }
    if (_closedForHidden) {
        _closedForHidden = false;
        if (isOnline()) _resumeStream();
        return;
    }
    // Browsers throttle timers in background tabs, so after a phone unlock
    // the 15s health interval may not have run for minutes — check
    // immediately on becoming visible instead of staring at stale state.
    _checkStale();
}

// Connection states: 'connected' | 'reconnecting' | 'disconnected'
let _connectionState = 'disconnected';

const HEALTH_CHECK_INTERVAL = 15000;  // Check every 15s
// Consider the stream suspect after 45s without an event. Note "event", not
// "event or heartbeat": the server's keepalive is an SSE *comment* line
// (": heartbeat"), and the EventSource parser discards comments without
// dispatching anything, so heartbeats are invisible to this file by
// construction. Silence here therefore means one of three things — the agent
// is simply idle, the connection died, or the server dropped us as a slow
// subscriber (queue full) and is now writing heartbeats into a stream nobody
// is subscribed to. _checkStale() tells them apart before acting.
const STALE_THRESHOLD = 45000;

function _attachListeners(source, handler) {
    EVENT_TYPES.forEach(type => {
        source.addEventListener(type, (e) => {
            _lastEventTime = Date.now();
            if (_connectionState !== 'connected') {
                _connectionState = 'connected';
                _updateHealthIndicator('connected');
            }
            let data;
            try {
                data = JSON.parse(e.data);
            } catch {
                // Unparseable frame: hand the raw text over once and stop.
                try { handler({ type, raw: e.data }); } catch (err) { console.error('SSE handler failed', type, err); }
                return;
            }
            if (typeof data.seq === 'number' && data.seq > _lastSeq) _lastSeq = data.seq;
            try {
                handler({ type, ...data });
            } catch (err) {
                // Do NOT re-dispatch as {type, raw}. That carried no seq, so
                // it bypassed the dedup and ran the same branch a second
                // time — duplicating whatever the first pass had already
                // applied before it threw — and the second throw escaped
                // the listener entirely.
                console.error('SSE handler failed', type, err);
            }
        });
    });
}

let _consecutiveErrors = 0;

/**
 * The replay cursor, as it appears on the wire. Three requests, deliberately
 * distinguishable by the server (api/streaming.event_stream):
 *
 *   (no parameter)     no replay requested — the caller holds no boundary it
 *                      trusts, so asking for one would be a guess
 *   last_event_id=0    cursor zero — "I have seen nothing; send everything
 *                      you still retain", which the server can answer only if
 *                      its buffer has not evicted the beginning
 *   last_event_id=N    everything after N
 *
 * Collapsing the first two (what the old code did by defaulting to "0") is
 * what made an initial connection un-replayable: the server saw a cursor of
 * zero, read it as "nothing to replay", and skipped the branch entirely.
 */
function _cursorQuery(cursor) {
    if (cursor == null || !Number.isFinite(cursor) || cursor < 0) return '';
    return `?last_event_id=${Math.floor(cursor)}`;
}

/**
 * Wire up one EventSource. Shared by the initial connect and the watchdog's
 * rebuild so both get the SAME recovery behaviour: the watchdog used to
 * install a bare onerror that neither counted consecutive failures nor probed
 * for a deleted session, so after any watchdog-driven reconnect the dot could
 * spin on "reconnecting" forever with no probe ever fired.
 *
 * `gen` and `source` together are the ownership token: a handler that fires
 * for a connection the module has already replaced does nothing.
 */
function _installHandlers(source, gen, handler, { announceFirstOpen = false } = {}) {
    let opened = false;
    source.onopen = () => {
        if (gen !== _connGen || source !== _source) { try { source.close(); } catch { /* already closed */ } return; }
        _connectionState = 'connected';
        _lastEventTime = Date.now();
        _consecutiveErrors = 0;
        _updateHealthIndicator('connected');
        console.debug('SSE connected');
        // Every reopen after the first is a reconnect, whether EventSource
        // did it natively or the pernix:online handler rebuilt the source.
        // Only the stale-watchdog path used to announce one, so a mid-turn
        // server restart or an offline→online bounce left the app with a
        // stale event cursor: every post-restart event failed the dedup and
        // the stop button never cleared.
        if (opened || announceFirstOpen) handler({ type: 'sse.reconnected' });
        opened = true;
    };

    source.onerror = () => {
        if (gen !== _connGen || source !== _source) return;
        _connectionState = 'reconnecting';
        _updateHealthIndicator('reconnecting');
        console.warn('SSE error, reconnecting...');
        // EventSource hides the HTTP status, so a 404 (session deleted on
        // another device) looked identical to a flaky network — the dot spun
        // on "reconnecting" forever. After a few consecutive failures, probe
        // the status endpoint and stop for good if the session is gone.
        _consecutiveErrors++;
        if (_consecutiveErrors === 3) _probeSessionExists(gen, source);
    };

    _attachListeners(source, handler);
}

export function connectSSE(sessionId, onEvent, { cursor = null } = {}) {
    disconnectSSE();
    const gen = ++_connGen;
    _onEvent = onEvent;
    _sessionId = sessionId;
    if (!isOnline()) return;
    _lastEventTime = Date.now();
    _consecutiveErrors = 0;
    _recoveryAbort = new AbortController();
    // Seed the watchdog's cursor from the caller's boundary. It used to start
    // at 0 on every connect, which is why _checkStale could not compare it
    // against the server's counter until a live event happened to arrive —
    // a silently dead stream on a quiet session looked exactly like a healthy
    // one. Starting from the boundary the snapshot was taken at makes the
    // comparison meaningful from the first health tick.
    _lastSeq = (cursor != null && Number.isFinite(cursor) && cursor > 0) ? Math.floor(cursor) : 0;
    _source = new EventSource(`/api/sessions/${sessionId}/events${_cursorQuery(cursor)}`);
    _installHandlers(_source, gen, onEvent);

    // Start health monitoring
    _startHealthCheck();
}

async function _probeSessionExists(gen, source) {
    const sid = _sessionId;
    const handler = _onEvent;
    const signal = _recoveryAbort ? _recoveryAbort.signal : undefined;
    if (!sid) return;
    let resp;
    try {
        // The probe carries the header, not just the cookie: a client whose
        // cookie is blocked (cross-site, third-party cookie policy, a private
        // window) got a 401 here, read it as "not a 404, keep trying", and the
        // dot span on "reconnecting" forever with no diagnosis.
        resp = await fetch(`/api/sessions/${sid}/status`, { headers: authHeaders(), signal });
    } catch { return; /* network issue (or aborted) — keep retrying as before */ }
    // Ownership, re-checked after the await. A 404 for a session the user has
    // already left used to call the GLOBAL disconnectSSE(), closing whatever
    // stream was live by then — and the sse.session_gone that followed was
    // stamped with the OLD session id, so the app dropped it as foreign. The
    // newly selected session was left with no source, no health timer and no
    // explanation, and nothing ever reconnected it.
    if (gen !== _connGen || source !== _source) return;
    if (resp.status !== 404) return;
    console.warn(`SSE: session ${sid} no longer exists — stopping reconnect attempts`);
    disconnectSSE();
    if (handler) handler({ type: 'sse.session_gone', session_id: sid });
}

export function disconnectSSE() {
    // Orphan every recovery request already in flight before anything else:
    // whatever they resolve to, they no longer own the connection.
    _connGen++;
    if (_recoveryAbort) {
        try { _recoveryAbort.abort(); } catch { /* nothing in flight */ }
        _recoveryAbort = null;
    }
    // A deliberate disconnect ends the hidden-tab bookkeeping too: there is
    // no stream left for the tab to take back on its return.
    if (_hiddenTimer) { clearTimeout(_hiddenTimer); _hiddenTimer = null; }
    _closedForHidden = false;
    if (_source) {
        _source.close();
        _source = null;
    }
    _sessionId = null;
    _connectionState = 'disconnected';
    _updateHealthIndicator('disconnected');
    _lastSeq = 0;
    if (_healthTimer) {
        clearInterval(_healthTimer);
        _healthTimer = null;
    }
}

export function getSSEState() {
    return _connectionState;
}

document.addEventListener('visibilitychange', _onSessionVisibility);

function _startHealthCheck() {
    if (_healthTimer) clearInterval(_healthTimer);
    _healthTimer = setInterval(_checkStale, HEALTH_CHECK_INTERVAL);
}

let _staleProbeInFlight = false;

async function _checkStale() {
    if (!_source || _staleProbeInFlight) return;

    const elapsed = Date.now() - _lastEventTime;
    if (elapsed <= STALE_THRESHOLD) return;

    // Everything this function may act on is captured BEFORE the await, and
    // re-checked after it. Reading _sessionId again on the far side is how a
    // probe started for A ended up rebuilding B's connection, telling B it had
    // been deleted, and flipping a healthy stream to "reconnecting".
    const gen = _connGen;
    const source = _source;
    const sid = _sessionId;
    const handler = _onEvent;
    const signal = _recoveryAbort ? _recoveryAbort.signal : undefined;

    // Silence alone is not evidence of a dead stream — most sessions spend
    // most of their time idle. Blindly reconnecting here tore down and rebuilt
    // a perfectly healthy connection every 45s for any open-but-idle session,
    // flickering the health dot and firing a status round-trip each time.
    // Ask the server where its event counter is instead: if it has not moved
    // past us, we have missed nothing and the stream is merely quiet.
    _staleProbeInFlight = true;
    let behind;
    try {
        const resp = await fetch(`/api/sessions/${sid}/status`, { headers: authHeaders(), signal });
        if (gen !== _connGen || source !== _source) return;
        if (resp.status === 404) {
            // Session deleted elsewhere — same terminal case _probeSessionExists
            // handles for hard errors. Stop pretending it might come back.
            console.warn(`SSE: session ${sid} no longer exists — stopping reconnect attempts`);
            disconnectSSE();
            if (handler) handler({ type: 'sse.session_gone', session_id: sid });
            return;
        }
        if (!resp.ok) throw new Error(String(resp.status));
        const status = await resp.json();
        if (gen !== _connGen || source !== _source) return;
        // _lastSeq is seeded from the boundary the caller connected at, so it
        // can be compared against the server's counter from the first tick.
        // It is still 0 for a connection made with no cursor at all — nothing
        // has been received, so nothing has been missed, and app.js's own
        // reconciler owns the "transcript is behind the server" case.
        behind = _lastSeq > 0 && (status.event_seq || 0) > _lastSeq;
    } catch {
        // Server unreachable or the probe failed — treat as a dead stream and
        // rebuild, which is the pre-existing behaviour for genuine outages.
        behind = true;
    } finally {
        _staleProbeInFlight = false;
    }

    // The catch path skips the checks above, and a rejection is exactly when
    // the connection is most likely to have been replaced under us.
    if (gen !== _connGen || source !== _source) return;
    if (!_source) return;  // disconnected while the probe was in flight

    if (!behind) {
        // Alive and quiet. Reset the clock so the probe backs off to one
        // request per STALE_THRESHOLD rather than one per health tick.
        _lastEventTime = Date.now();
        return;
    }

    // The server has events we never received: either the connection died or
    // we were dropped as a slow subscriber (queue full), in which case the
    // socket stays open and heartbeats keep arriving forever. Rebuild it.
    console.warn(`SSE: no events for ${Math.round(elapsed / 1000)}s and the server has moved ahead — reconnecting`);
    _connectionState = 'reconnecting';
    _updateHealthIndicator('reconnecting');
    // Close and reopen. Pass last seen seq as a query param so the
    // server replays anything we missed — EventSource won't let us
    // set the Last-Event-ID header on a JS-instantiated reconnect.
    const rebuildGen = ++_connGen;
    source.close();
    _consecutiveErrors = 0;
    if (_recoveryAbort) {
        try { _recoveryAbort.abort(); } catch { /* nothing in flight */ }
    }
    _recoveryAbort = new AbortController();
    _source = new EventSource(`/api/sessions/${sid}/events${_cursorQuery(_lastSeq > 0 ? _lastSeq : null)}`);
    _lastEventTime = Date.now();
    // The SAME handlers as a fresh connect, so error counting and
    // deleted-session probing survive the rebuild.
    _installHandlers(_source, rebuildGen, handler, { announceFirstOpen: true });
}

// A brief reconnect is normal and not worth interrupting anyone over; a long
// one means the transcript in front of the user has silently stopped updating,
// which they have no way of knowing. Ten seconds is the line between the two.
const RECONNECT_BANNER_DELAY = 10000;
let _reconnectBannerTimer = null;

function _armReconnectBanner() {
    if (_reconnectBannerTimer) return;
    _reconnectBannerTimer = setTimeout(() => {
        _reconnectBannerTimer = null;
        if (_connectionState !== 'reconnecting') return;
        // api.js owns the offline banner when the whole server is unreachable;
        // do not fight it for the slot, and never remove the one it made.
        if (document.getElementById('offline-banner')) return;
        const banner = document.createElement('div');
        banner.id = 'offline-banner';
        banner.className = 'offline-banner';
        banner.dataset.owner = 'sse';
        const spinner = document.createElement('span');
        spinner.className = 'offline-spinner';
        const label = document.createElement('span');
        label.textContent = 'Live updates paused — reconnecting…';
        banner.appendChild(spinner);
        banner.appendChild(label);
        document.body.appendChild(banner);
    }, RECONNECT_BANNER_DELAY);
}

function _clearReconnectBanner() {
    if (_reconnectBannerTimer) {
        clearTimeout(_reconnectBannerTimer);
        _reconnectBannerTimer = null;
    }
    const banner = document.getElementById('offline-banner');
    if (banner && banner.dataset.owner === 'sse') banner.remove();
}

function _updateHealthIndicator(state) {
    if (state === 'reconnecting') _armReconnectBanner();
    else _clearReconnectBanner();
    const el = document.getElementById('sse-health');
    if (!el) return;
    el.className = `sse-health ${state}`;
    el.title = `SSE: ${state}`;
    // The dot is a 6px coloured circle with a tooltip: no text, no name, and
    // nothing at all on a touch device. Carry the state as real text for
    // anyone who cannot see the colour.
    let label = el.querySelector('.visually-hidden');
    if (!label) {
        label = document.createElement('span');
        label.className = 'visually-hidden';
        el.appendChild(label);
    }
    label.textContent = `Live updates: ${state}`;
}
