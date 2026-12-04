// Pernix — incognito sessions, the browser side.
//
// An incognito session leaves nothing behind on the server once it is
// deleted. This module is the one place the client asks "is this session
// incognito?", and it builds the card that says plainly what stays private
// and what does not. app.js, the sidebar and the Explorer all read from here,
// so the three of them can never disagree about one session.
//
// The marker on the wire is `incognito_root`: a non-empty string on an
// incognito session AND on its workers. A session created from this page is
// marked here before the list has caught up with it.

import { state } from './store.js';
import { get } from './api.js';
import { el, text, clear } from './render.js';
import { icon } from './icons.js';
import { openOverlay } from './a11y.js';

const _known = new Set();

/** Remember that a session is incognito (from a create, a status or a detail payload). */
export function markIncognito(sid) {
    if (sid) _known.add(sid);
}

/** Note every incognito row in a session payload or list. */
export function noteSessions(list) {
    for (const s of list || []) {
        if (s && s.id && s.incognito_root) _known.add(s.id);
    }
}

/** Is this session incognito? Safe to call with null. */
export function isIncognito(sid) {
    if (!sid) return false;
    if (_known.has(sid)) return true;
    const s = (state.sessions || []).find((x) => x.id === sid);
    if (s && s.incognito_root) {
        _known.add(sid);
        return true;
    }
    return false;
}

// ---------------------------------------------------------------------------
// Leak notices seen in this page view, per session. Nothing is stored.
// ---------------------------------------------------------------------------

const _notices = new Map();

export function countNotice(sid) {
    if (!sid) return 0;
    const n = (_notices.get(sid) || 0) + 1;
    _notices.set(sid, n);
    return n;
}

export function noticeCount(sid) {
    return _notices.get(sid) || 0;
}

// ---------------------------------------------------------------------------
// What is private and what is not
// ---------------------------------------------------------------------------

export const SUMMARY = 'This chat is only as private as the place your model runs.';

// Used whenever the server cannot say for itself.
export const FALLBACK_PRIVATE = [
    'Nothing from this chat is saved to memory.',
    'Files live in this chat’s own folder.',
    'Deleting the chat removes the transcript and every file.',
    'Background work (dream, snooze, search) never reads it.',
];

export const FALLBACK_NOT_PRIVATE = [
    'The model server sees the whole chat. If it is on the internet, so does that provider.',
    'Web searches, pages you open, and remote tool servers see what is sent to them.',
    'Programs the agent runs can still reach the network or write elsewhere; you get a notice when that looks likely.',
];

const LOCALITY_WORDS = {
    'this-machine': 'on this machine',
    'private-network': 'on your network',
    internet: 'on the internet',
    unknown: 'unknown',
};

export function localityWords(locality) {
    return LOCALITY_WORDS[locality] || 'unknown';
}

const ROLE_WORDS = {
    chat: 'Chat model',
    background: 'Background model',
    fallback: 'Fallback model',
    embeddings: 'Embeddings',
    embedding: 'Embeddings',
    voice: 'Voice input',
    mcp: 'Tool server',
    tool_server: 'Tool server',
};

function _roleWords(role) {
    if (!role) return 'Service';
    if (ROLE_WORDS[role]) return ROLE_WORDS[role];
    const s = String(role).replace(/[_-]+/g, ' ');
    return s.charAt(0).toUpperCase() + s.slice(1);
}

// One fetch per session per page view. A failure is remembered as null so a
// backend that does not have the endpoint yet costs one request, not one per
// render.
const _privacy = new Map();

/** The session's /privacy answer, or null when the server could not give one. */
export function fetchPrivacy(sid) {
    if (!sid) return Promise.resolve(null);
    if (!_privacy.has(sid)) {
        _privacy.set(sid, get(`/api/sessions/${sid}/privacy`)
            .then((d) => (d && typeof d === 'object' ? d : null))
            .catch(() => null));
    }
    return _privacy.get(sid);
}

/** Forget a deleted session's cached answers. */
export function forgetIncognito(sid) {
    _privacy.delete(sid);
    _notices.delete(sid);
}

function _list(items) {
    return el('ul', { class: 'incognito-list' }, items.map((t) => el('li', {}, [text(t)])));
}

function _endpointLine(ep) {
    const where = localityWords(ep.locality);
    const li = el('li', { class: `incognito-endpoint is-${LOCALITY_WORDS[ep.locality] ? ep.locality : 'unknown'}` }, [
        el('span', { class: 'incognito-endpoint-role' }, [text(`${_roleWords(ep.role)}:`)]),
        text(' '),
        el('span', { class: 'incognito-endpoint-name' }, [text(ep.name || ep.host || 'not set')]),
        text(' — '),
        el('span', { class: 'incognito-endpoint-where' }, [text(where)]),
    ]);
    if (ep.host && ep.host !== ep.name) li.title = ep.host;
    return li;
}

/**
 * Fill `body` with what is private and what is not. Static text first; the
 * live endpoint list replaces it once /privacy answers.
 */
function _fillCard(body, info) {
    clear(body);
    body.appendChild(el('p', { class: 'incognito-summary' }, [text(SUMMARY)]));
    const priv = info && Array.isArray(info.private) && info.private.length
        ? info.private : FALLBACK_PRIVATE;
    const notPriv = info && Array.isArray(info.not_private) && info.not_private.length
        ? info.not_private : FALLBACK_NOT_PRIVATE;
    body.appendChild(el('h4', { class: 'incognito-subhead' }, [text('What stays private')]));
    body.appendChild(_list(priv));
    body.appendChild(el('h4', { class: 'incognito-subhead' }, [text('What does not')]));
    body.appendChild(_list(notPriv));
    const eps = info && Array.isArray(info.endpoints) ? info.endpoints : [];
    if (eps.length) {
        body.appendChild(el('h4', { class: 'incognito-subhead' }, [text('Where this chat is sent')]));
        body.appendChild(el('ul', { class: 'incognito-list incognito-endpoints' }, eps.map(_endpointLine)));
    }
}

/**
 * The privacy card for one session. Returned at once with the static text,
 * then filled with the live list when the server answers.
 *
 * @param {string} sid
 * @param {{heading?: boolean}} [opts]  heading=false when a dialog title
 *        already names it.
 */
export function privacyCard(sid, { heading = true } = {}) {
    const body = el('div', { class: 'incognito-card-body' });
    const card = el('section', { class: 'incognito-card', 'aria-label': 'Incognito chat' }, [
        ...(heading ? [el('h3', { class: 'incognito-card-title' }, [
            icon('incognito', { size: 16 }),
            text('Incognito chat'),
        ])] : []),
        body,
    ]);
    _fillCard(body, null);
    fetchPrivacy(sid).then((info) => {
        if (info) _fillCard(body, info);
    });
    return card;
}

/** The same card in the shared dialog (a bottom sheet on a phone). */
export function openPrivacyDetails(sid) {
    let closeOverlay = null;
    let overlay = null;
    const close = () => {
        if (closeOverlay) { closeOverlay(); closeOverlay = null; }
        if (overlay) { overlay.remove(); overlay = null; }
    };
    const closeBtn = el('button', { class: 'btn sheet-cancel', type: 'button', onClick: close }, [text('Close')]);
    const card = el('div', { class: 'modal-card sheet-card incognito-details' }, [
        el('h2', { class: 'sheet-title' }, [text('Incognito chat')]),
        privacyCard(sid, { heading: false }),
        closeBtn,
    ]);
    overlay = el('div', { class: 'modal-overlay sheet-overlay' }, [card]);
    let downOnBackdrop = false;
    overlay.addEventListener('mousedown', (e) => { downOnBackdrop = e.target === overlay; });
    overlay.addEventListener('click', (e) => {
        if (e.target === overlay && downOnBackdrop) close();
        downOnBackdrop = false;
    });
    document.body.appendChild(overlay);
    closeOverlay = openOverlay(card, { onClose: close, initialFocus: closeBtn });
    return close;
}
