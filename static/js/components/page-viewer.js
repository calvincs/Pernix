// Pernix — open and save a workspace file without leaving the app.
//
// OPEN. The Explorer's "open" and the image viewer's "open" used to be
// window.open(url, '_blank'). In an installed app (manifest.json is
// `display: standalone, scope: /`) that URL is in scope, so iOS loads it in the
// app's own web view, which has no address bar and no Back button: the user is
// stuck on the file until they kill the app. So Open is a full-screen overlay
// inside the app on every device, with a big Close in the safe area. The frame
// is sandboxed exactly like the chat's page preview (render.js PAGE_SANDBOX,
// never allow-same-origin): a generated page runs its scripts but cannot reach
// the token or the API. A browser tab still gets an "Open in new tab" button.
//
// SAVE. A plain `a[download]` is right on a desktop. In the same installed app
// it is the same dead end, and on a phone it is a poor fit anyway, so where the
// Web Share API takes files (touch devices and installed apps) Download hands
// the file to the share sheet instead ("Save to Files", AirDrop, another app).
// The bytes are fetched ahead of the tap where that is cheap, because a share()
// that waits on the network can lose the user gesture it needs.

import { el, text, PAGE_SANDBOX } from '../render.js';
import { icon } from '../icons.js';
import { openOverlay, announce } from '../a11y.js';
import { getAuthToken } from '../api.js';
import { isStandalone, isTouch } from '../mobile.js';
import { notify } from '../feedback.js';

/** Above this a file is not pulled into memory for the share sheet; the plain
 *  download link is used instead. */
const SHARE_MAX_BYTES = 50 * 1024 * 1024;

let _closeOpen = null;   // the live viewer, one at a time

function _nameOf(src) {
    const last = (String(src).split('?')[0].split('/').pop()) || '';
    try { return decodeURIComponent(last); } catch { return last; }
}

/**
 * Show a file full screen, inside the app.
 *
 * @param {string} src  the file's URL (a /workspace/ URL, with ?session_id= for
 *        an incognito folder)
 * @param {{title?: string}} [opts]
 * @returns {function} close()
 */
const _PDF_EXT = /\.pdf$/i;
const _IMAGE_EXT = /\.(?:png|jpe?g|gif|webp|avif|bmp|ico|svg)$/i;

function _pathOf(src) {
    try { return new URL(src, location.href).pathname; } catch { return String(src || ''); }
}

export function openPageViewer(src, { title = '' } = {}) {
    if (!src) return () => {};
    if (_closeOpen) _closeOpen();

    const label = title || _nameOf(src);
    let closeOverlay = null;

    const close = () => {
        if (!closeOverlay) return;
        const done = closeOverlay;
        closeOverlay = null;
        done();
        overlay.remove();
        if (_closeOpen === close) _closeOpen = null;
    };
    _closeOpen = close;

    const heading = el('h2', { class: 'page-viewer-title', title: label }, [text(label)]);
    const closeBtn = el('button', {
        class: 'page-viewer-close', type: 'button', title: 'Close', 'aria-label': 'Close the viewer', onClick: close,
    }, [icon('x', { size: 18 }), el('span', {}, [text('Close')])]);

    const bar = el('div', { class: 'page-viewer-bar' }, [heading]);
    // In an installed app a new tab is the very dead end this viewer exists to
    // avoid, so the button is only offered in a browser.
    if (!isStandalone()) {
        bar.appendChild(el('a', {
            class: 'page-viewer-tab', href: src, target: '_blank', rel: 'noopener noreferrer',
            title: 'Open in a new tab', 'aria-label': 'Open in a new tab',
        }, [icon('external', { size: 14 }), el('span', {}, [text('New tab')])]));
    }
    // iOS draws a framed PDF as a picture of its pages, and has been known
    // to show only the first one with no way to scroll. On a touch device a
    // PDF also gets Share: the share sheet opens it in Files or Books, all
    // pages. The bytes start loading now so the tap can share at once.
    if (_PDF_EXT.test(_pathOf(src)) && isTouch() && prefersShareSheet()) {
        const saver = fileSaver(src, label);
        saver.prime();
        bar.appendChild(el('button', {
            class: 'page-viewer-tab page-viewer-share', type: 'button',
            title: 'Share or save the PDF', 'aria-label': `Share or save ${label}`,
            onClick: () => saver.save(),
        }, [icon('download', { size: 14 }), el('span', {}, [text('Share')])]));
    }
    bar.appendChild(closeBtn);

    // A picture is shown as a picture, scaled to fit. An <img> runs no
    // script, so an SVG is safe here too. Pages get the sandboxed frame.
    const frame = _IMAGE_EXT.test(_pathOf(src))
        ? el('div', { class: 'page-viewer-frame page-viewer-image' }, [
            el('img', { src, alt: label, decoding: 'async', referrerpolicy: 'no-referrer' })])
        : el('iframe', {
            class: 'page-viewer-frame', src, allowfullscreen: '', referrerpolicy: 'no-referrer', title: label,
            // A browser's PDF viewer will not run in a sandboxed frame. The
            // server serves .pdf as application/pdf with nosniff and no
            // sandbox; every other type keeps the sandbox.
            ...(_PDF_EXT.test(_pathOf(src)) ? {} : { sandbox: PAGE_SANDBOX }),
        });
    const card = el('div', { class: 'page-viewer-card' }, [bar, frame]);
    const overlay = el('div', { class: 'modal-overlay page-viewer-overlay' }, [card]);

    document.body.appendChild(overlay);
    closeOverlay = openOverlay(card, { initialFocus: closeBtn, onClose: close });
    return close;
}

// ── Saving ─────────────────────────────────────────────────────────────────

/** Download goes to the share sheet: a touch device or an installed app whose
 *  browser can share files. A desktop browser keeps the plain download. */
export function prefersShareSheet() {
    if (!(isTouch() || isStandalone())) return false;
    return typeof navigator.share === 'function'
        && typeof navigator.canShare === 'function'
        && typeof File === 'function';
}

function _authHeaders() {
    const t = getAuthToken();
    return t ? { Authorization: `Bearer ${t}` } : {};
}

function _linkDownload(href, name) {
    const a = document.createElement('a');
    a.href = href;
    a.download = name;
    a.click();
}

/** The file as a File, or null when it is over SHARE_MAX_BYTES. */
async function _fetchFile(url, name) {
    const resp = await fetch(url, { headers: _authHeaders() });
    if (!resp.ok) throw new Error(`${resp.status} ${resp.statusText}`);
    const len = parseInt(resp.headers.get('content-length') || '0', 10);
    if (len > SHARE_MAX_BYTES) {
        try { resp.body && resp.body.cancel(); } catch { /* already closed */ }
        return null;
    }
    const blob = await resp.blob();
    if (blob.size > SHARE_MAX_BYTES) return null;
    return new File([blob], name, { type: blob.type || 'application/octet-stream' });
}

/** A link download in an installed app opens the file in the app's own web
 *  view, with no way back, so there it is refused with a message instead. */
function _tooBigHere(name) {
    _notice(`${name} is too large to save from the installed app. Open Pernix in the browser to download it.`);
    return 'too-big';
}

function _notice(msg) { notify('error', msg); }

function _blobDownload(file, name) {
    const blobUrl = URL.createObjectURL(file);
    _linkDownload(blobUrl, name);
    setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
    return 'blob';
}

/** share() at once: the caller is inside a tap. */
async function _shareNow(file, name) {
    if (navigator.canShare({ files: [file] })) {
        try {
            await navigator.share({ files: [file] });
            return 'shared';
        } catch (e) {
            if (e && e.name === 'AbortError') return 'cancelled';
            // NotAllowedError: the tap that started this was used up by a
            // wait. Ask for a fresh tap.
            if (e && e.name === 'NotAllowedError') return offerSave(file, name);
        }
    }
    return isStandalone() ? _tooBigHere(name) : _blobDownload(file, name);
}

let _closeOffer = null;

/**
 * A small card, "<name> is ready", whose Save button calls share() inside its
 * own tap. iOS only opens the share sheet from a user gesture, and a fetch
 * between the tap and share() uses that gesture up.
 *
 * @returns {Promise<string>} what the Save did, or 'cancelled'.
 */
export function offerSave(file, name) {
    if (_closeOffer) _closeOffer();
    return new Promise((resolve) => {
        let closeOverlay = null;
        const done = (result) => {
            if (!closeOverlay) return;
            const c = closeOverlay;
            closeOverlay = null;
            c();
            overlay.remove();
            if (_closeOffer === cancel) _closeOffer = null;
            resolve(result);
        };
        const cancel = () => done('cancelled');
        _closeOffer = cancel;
        const save = el('button', { class: 'btn btn-primary', type: 'button' }, [text('Save')]);
        save.addEventListener('click', () => {
            done('saving');
            _shareNow(file, name);   // inside this tap: no await before share()
        });
        const card = el('div', { class: 'modal-card confirm-card save-offer-card' }, [
            el('div', { class: 'modal-header' }, [el('h2', {}, [text('Ready to save')])]),
            el('div', { class: 'modal-body confirm-body' }, [el('p', {}, [text(name)])]),
            el('div', { class: 'modal-footer' }, [
                el('button', { class: 'btn btn-secondary', type: 'button', onClick: cancel }, [text('Cancel')]),
                save,
            ]),
        ]);
        const overlay = el('div', { class: 'modal-overlay confirm-overlay' }, [card]);
        overlay.addEventListener('click', (e) => { if (e.target === overlay) cancel(); });
        document.body.appendChild(overlay);
        closeOverlay = openOverlay(card, { initialFocus: save, onClose: cancel });
        announce(`${name} is ready. Save?`, { assertive: true });
    });
}

/**
 * Hand `file` to the share sheet; a cancelled sheet is not an error. `fresh`
 * says the bytes were already here when the tap came, so share() still has
 * the gesture; otherwise the user gets a Save button to tap. Without a file
 * (too big, or the fetch failed) the plain link is used, except in the
 * installed app, where that link is a dead end.
 */
async function _shareOrSave(file, url, name, fresh = true) {
    if (!file) return isStandalone() ? _tooBigHere(name) : (_linkDownload(url, name), 'link');
    return fresh ? _shareNow(file, name) : offerSave(file, name);
}

/**
 * Fetch `url` (for example a one-time .zip link) and save it the phone way:
 * the share sheet, behind a Save tap. Desktop browsers keep the plain link.
 */
export async function saveFromUrl(url, name) {
    if (!prefersShareSheet()) { _linkDownload(url, name); return 'link'; }
    let file = null;
    try { file = await _fetchFile(url, name); } catch (e) { _notice(`Could not fetch ${name}: ${e.message || e}`); return 'error'; }
    if (!file) return isStandalone() ? _tooBigHere(name) : (_linkDownload(url, name), 'link');
    return offerSave(file, name);
}

/**
 * A Download button's behaviour for one file.
 *
 * `prime()` starts fetching it now (call it when the file is shown, if it is
 * small enough to be worth it), so the tap can call share() at once. `save()`
 * is the tap. On a desktop both reduce to the plain download link.
 */
export function fileSaver(url, name) {
    const state = { file: undefined, pending: null };   // file: undefined = not here yet
    const load = () => {
        if (!state.pending) {
            state.pending = _fetchFile(url, name).then(
                (f) => { state.file = f; return f; },
                () => { state.file = null; return null; },
            );
        }
        return state.pending;
    };
    return {
        prime() { if (prefersShareSheet()) load(); },
        async save() {
            if (!prefersShareSheet()) { _linkDownload(url, name); return 'link'; }
            // Already fetched: no await before share(), so the tap still counts.
            if (state.file !== undefined) return _shareOrSave(state.file, url, name, true);
            const file = await load();
            return _shareOrSave(file, url, name, false);
        },
    };
}
