// Pernix — Safe DOM rendering utilities (no innerHTML with user content)

export function el(tag, attrs = {}, children = []) {
    const elem = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
        if (k === 'class') elem.className = v;
        else if (k === 'style' && typeof v === 'object') Object.assign(elem.style, v);
        else if (k.startsWith('on')) elem.addEventListener(k.slice(2).toLowerCase(), v);
        else elem.setAttribute(k, v);
    }
    for (const child of children) {
        if (typeof child === 'string') elem.appendChild(document.createTextNode(child));
        else if (child) elem.appendChild(child);
    }
    return elem;
}

export function text(str) {
    return document.createTextNode(str);
}

export function clear(elem) {
    while (elem.firstChild) elem.removeChild(elem.firstChild);
}

// SVG markup arriving as a string — Mermaid's rendered state diagram and the
// server-generated access QR — is the other place raw markup meets the DOM.
// Both are built from data we do not fully control (the QR encodes the auth
// URL; the Mermaid diagram is built from server-supplied state-log rows whose
// reason strings become node and edge labels), and SVG is a first-class
// scripting context: <script>, event-handler attributes and <use href> all
// execute inside an inline SVG exactly as they would in HTML.
//
// Replaces `host.innerHTML = svg` at those call sites. The `style` attribute
// is deliberately NOT stripped here (unlike the markdown path) because
// Mermaid colours its nodes and edges with inline styles — removing them
// renders the diagram unreadable. Inline CSS cannot execute script in any
// browser this app supports.
const _SVG_PURIFY_CONFIG = {
    RETURN_DOM_FRAGMENT: true,
    USE_PROFILES: { svg: true, svgFilters: true, html: true },
};

export function setSanitizedSvg(host, svgMarkup) {
    clear(host);
    if (typeof DOMPurify === 'undefined' || !DOMPurify.isSupported) {
        // Fail closed, same rule as the markdown path.
        console.error('DOMPurify unavailable — refusing to inject SVG markup');
        host.appendChild(el('div', { class: 'render-error' }, [text('Cannot render: sanitizer unavailable.')]));
        return false;
    }
    host.appendChild(DOMPurify.sanitize(svgMarkup, _SVG_PURIFY_CONFIG));
    return true;
}

// Markdown rendering (uses marked.js if available, plain text fallback)
let _marked = null;

// GFM strikethrough accepts a SINGLE tilde. So "the ~256-byte vocabulary (vs
// ~100K tokens) is **the point**" renders everything between the two tildes
// struck through and the bold after it as raw asterisks. Approximate numbers
// are a normal way for a model to write — 182 of the 4 121 assistant messages
// in the month to 09-14 contain a lone tilde — and not one of them meant
// strikethrough, while ~~this~~ is rare and unambiguous. Double only.
//
// Requiring a non-space, non-tilde character on the inside of each fence is
// GFM's own rule, kept so `~~ x ~~` stays literal.
const DOUBLE_TILDE_DEL = /^~~(?=[^\s~])((?:\\.|[^\\])*?(?:\\.|[^\s~\\]))~~(?=[^~]|$)/;

export function initMarked() {
    if (typeof marked === 'undefined') return;
    _marked = marked;
    _marked.setOptions({ breaks: true, gfm: true });
    // Returning undefined rather than false is load-bearing: marked's use()
    // wraps a tokenizer override so that a `false` return falls back to the
    // ORIGINAL tokenizer — which is the one-tilde rule being replaced.
    _marked.use({
        tokenizer: {
            del(src) {
                const m = DOUBLE_TILDE_DEL.exec(src);
                if (!m) return undefined;
                return { type: 'del', raw: m[0], text: m[1], tokens: this.lexer.inlineTokens(m[1]) };
            },
        },
        // A `file:///app/data/workspace/...` link has to be mapped here, in
        // the markdown, because the sanitizer drops a file: href outright.
        walkTokens(token) {
            if (token.type !== 'link' || !/^file:/i.test(token.href || '')) return;
            const link = chatLinkHref(token.href);
            if (link) token.href = link.href;
        },
    });
}

// The single markdown chokepoint for the whole app. Everything that renders
// model output, tool output, file contents, skill instructions or memory
// bodies goes through renderMarkdown(), so this is the one place that has to
// be right — all of those are attacker-influenced (a web page the agent read,
// a file in the workspace, a tool result).
//
// marked emits raw HTML by default (GFM allows inline HTML) and has no
// sanitizer of its own — `sanitize: true` was removed in marked v5 precisely
// because rolling your own is a losing game. So the output is passed through
// DOMPurify, vendored in static/vendor/ (no CDN — this app must work fully
// offline on a LAN).
//
// sanitize() runs with RETURN_DOM_FRAGMENT so the result is handed back as
// live nodes. Taking the string form and re-parsing it is what makes mutation
// XSS possible: a payload that is inert when parsed once can become live when
// the sanitized serialization is parsed a second time.
const _PURIFY_CONFIG = {
    RETURN_DOM_FRAGMENT: true,
    // Beyond DOMPurify's defaults. <style> can exfiltrate and spoof via CSS
    // selectors, and <form> plus a formaction turns a rendered message into a
    // credential-harvesting surface. None have a legitimate use in markdown.
    // Raw media tags too: players for workspace video/audio are built by
    // enhanceChatMedia() after sanitization, from checked workspace URLs only.
    FORBID_TAGS: ['style', 'form', 'iframe', 'object', 'embed', 'base', 'meta', 'link', 'video', 'audio', 'source', 'track'],
    // Inline styles survive markdown via raw HTML — a cosmetic spoofing vector
    // (invisible text, overlays on top of real UI) with no legitimate use in
    // model output.
    FORBID_ATTR: ['style'],
};

export function renderMarkdown(mdText) {
    const plain = () => el('pre', {}, [text(mdText)]);
    if (!_marked) return plain();
    // Fail closed. If DOMPurify did not load, degrade to plain text rather
    // than rendering unsanitized HTML — a broken-looking message is a far
    // better outcome than script execution on a page holding an auth token.
    if (typeof DOMPurify === 'undefined' || !DOMPurify.isSupported) {
        console.error('DOMPurify unavailable — rendering markdown as plain text');
        return plain();
    }

    const fragment = DOMPurify.sanitize(_marked.parse(mdText), _PURIFY_CONFIG);
    const container = document.createElement('div');
    container.appendChild(fragment);

    // Links open in a new tab — navigating the SPA away mid-turn loses the
    // live stream view. noopener blocks reverse-tabnabbing. Applied after
    // sanitization so a crafted rel/target in the source cannot survive.
    container.querySelectorAll('a[href]').forEach(a => {
        a.setAttribute('target', '_blank');
        a.setAttribute('rel', 'noopener noreferrer');
    });
    enhanceChatLinks(container);
    enhanceChatImages(container);
    enhanceChatMedia(container);
    return container;
}

// ── Pictures in a message ────────────────────────────────────────────────────
//
// A model that has made or edited a picture shows it the way it shows anything
// else: `![a dog on a beach](generated_images/dog_s7.png)`. Three things stood
// between that and a usable transcript. The path is relative to the WORKSPACE
// but an <img> resolves it against the page, so it 404'd unless the model
// happened to write the `/workspace/` prefix. The picture rendered at its
// natural size, and a 2048 px render is wider than the column. And there was no
// way to look at it properly.
//
// So a workspace image becomes a thumbnail button, and components/lightbox.js
// opens it full size. Anything that is not a workspace image is left exactly
// as the sanitizer returned it — the page CSP (`img-src 'self' data: blob:`)
// already refuses a remote one, which is what keeps a markdown image from
// being a way to send data out.

const CHAT_IMAGE_EXT = /\.(?:png|jpe?g|gif|webp|bmp)$/i;
const ATTACHED_REF = /\[attached:\s*([^\]]+)\]/g;

/**
 * The URL a workspace image is served from, or null when `src` is not one.
 *
 * Accepts the spellings a model actually writes: `dir/x.png`, `./dir/x.png`,
 * `/workspace/dir/x.png`, `workspace/dir/x.png`, `/app/data/workspace/dir/x.png`.
 * Refuses anything with a scheme, a protocol-relative URL, a `..` segment,
 * another absolute path of this app (`/static/…`, `/api/…`), and any file that
 * is not a raster image — SVG included, because it is a scripting context.
 */
export function workspaceImageSrc(src) {
    return workspaceFileSrc(src, CHAT_IMAGE_EXT);
}

/** The /workspace/ URL of a workspace file whose name matches `extRe`, or null.
 *  The same path rules as workspaceImageSrc (no scheme, no `..`, nothing outside
 *  the workspace); only the allowed file types differ. */
export function workspaceFileSrc(src, extRe) {
    if (typeof src !== 'string') return null;
    let path = src.trim().split(/[?#]/)[0];
    if (!path || path.startsWith('//') || /^[a-z][a-z0-9+.-]*:/i.test(path)) return null;
    if (path.startsWith('/')) {
        const m = /^\/(?:app\/data\/workspace|data\/workspace|workspace)\/(.+)$/.exec(path);
        if (!m) return null;
        path = m[1];
    } else {
        path = path.replace(/^(?:\.\/)+/, '').replace(/^(?:data\/)?workspace\//, '');
    }
    if (!extRe.test(path)) return null;
    const out = [];
    for (const raw of path.split('/')) {
        let seg = raw;
        try { seg = decodeURIComponent(raw); } catch { /* a literal % in a name */ }
        if (!seg || seg === '.' ) continue;
        if (seg === '..' || seg.includes('/') || seg.includes('\\')) return null;
        out.push(encodeURIComponent(seg));
    }
    return out.length ? '/workspace/' + out.join('/') : null;
}

/** The image files a user message carries as `[attached: name]` references,
 *  as workspace URLs, in order, without repeats. */
export function attachedImageSrcs(content) {
    const out = [];
    if (typeof content !== 'string') return out;
    for (const m of content.matchAll(ATTACHED_REF)) {
        const src = workspaceImageSrc(m[1].trim());
        if (src && !out.includes(src)) out.push(src);
    }
    return out;
}

// An incognito session's files live in its own folder, so its pictures are
// asked for with the session id. Empty for every other session, which keeps
// their URLs exactly as they were. app.js sets it when a session opens.
let _imageQuery = '';

/** Scope chat pictures to one incognito session's folder, or clear it (null). */
export function setChatImageScope(sid) {
    _imageQuery = sid ? `?session_id=${encodeURIComponent(sid)}` : '';
}

function _chatImageButton(src, alt) {
    src += _imageQuery;
    const img = el('img', { class: 'chat-image', src, alt: alt || '', loading: 'lazy', decoding: 'async' });
    return el('button', {
        class: 'chat-image-btn',
        type: 'button',
        'data-full': src,
        title: alt || 'View image',
        'aria-label': alt ? `View image: ${alt}` : 'View image',
    }, [img]);
}

/** Turn every workspace <img> under `container` into a thumbnail button, and
 *  lay a run of two or more of them out as a grid of small tiles. */
export function enhanceChatImages(container) {
    container.querySelectorAll('img').forEach(img => {
        if (img.closest('a, button')) return;
        const src = workspaceImageSrc(img.getAttribute('src') || '');
        if (!src) return;
        img.replaceWith(_chatImageButton(src, (img.getAttribute('alt') || '').trim()));
    });
    // A paragraph that holds nothing but pictures. Models put a blank line
    // between images as often as not, which makes each its own paragraph, so
    // neighbouring picture-only paragraphs are folded into one grid.
    const onlyImages = (p) => {
        const kids = Array.from(p.childNodes).filter(n =>
            !(n.nodeType === 3 && !n.textContent.trim()) && n.nodeName !== 'BR');
        return kids.length > 0 && kids.every(n => n.nodeType === 1 && n.classList.contains('chat-image-btn'));
    };
    Array.from(container.querySelectorAll('p')).forEach(p => {
        // parentNode, not isConnected: the container is not in the document yet.
        if (!p.parentNode || !onlyImages(p)) return;
        p.querySelectorAll('br').forEach(br => br.remove());
        let next = p.nextElementSibling;
        while (next && next.tagName === 'P' && onlyImages(next)) {
            next.querySelectorAll('.chat-image-btn').forEach(b => p.appendChild(b));
            const gone = next;
            next = next.nextElementSibling;
            gone.remove();
        }
        _markImageGrid(p);
    });
}

/** Two or more thumbnails become a grid of small square tiles: two across
 *  for 2 or 4 pictures (2x1, 2x2), three across otherwise (3x1, 3x2, ...). */
function _markImageGrid(node) {
    const n = node.querySelectorAll('.chat-image-btn').length;
    if (n < 2) return;
    node.classList.add('chat-image-row');
    if (n === 2 || n === 4) node.classList.add('chat-image-cols-2');
}

/** A row of thumbnails for the images attached to a user message, or null. */
export function attachedImageRow(content) {
    const srcs = attachedImageSrcs(content);
    if (!srcs.length) return null;
    const row = el('div', { class: 'chat-attachments' }, srcs.map(src => {
        let name = src.split('/').pop();
        try { name = decodeURIComponent(name); } catch { /* keep the encoded name */ }
        return _chatImageButton(src, name);
    }));
    _markImageGrid(row);
    return row;
}

// ── Links to workspace files ────────────────────────────────────────────────
//
// The agent shares a file it made as a link, and spells it every way it can:
// `frog-pond/x.html`, `/workspace/frog-pond/x.html`, the container path
// `/app/data/workspace/frog-pond/x.html`, `file:///app/data/workspace/...`, or
// the URL it used itself, `http://localhost:8000/workspace/...`. On the user's
// device none of those work as written: a relative path resolves against the
// app's root (which serves nothing there), the container path is not a URL,
// file: is dropped by the sanitizer, and localhost is the user's OWN machine.
// So each becomes this server's /workspace/ URL, built from the page's own
// origin (never a host name written down anywhere), and is marked with the
// workspace path it names (`data-ws-path`) for the "view" button.

const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '0.0.0.0', '[::1]']);
const WS_PREFIX = /^\/(?:app\/data\/workspace|data\/workspace|workspace)\/(.*)$/;

/** Workspace path segments (decoded) for `path`, or null if it leaves the
 *  workspace (a `..`, a slash hidden in an escape) or names nothing. */
function _wsSegments(path) {
    const out = [];
    for (const raw of path.split('/')) {
        let seg = raw;
        try { seg = decodeURIComponent(raw); } catch { /* a literal % in a name */ }
        if (!seg || seg === '.') continue;
        if (seg === '..' || seg.includes('/') || seg.includes('\\')) return null;
        out.push(seg);
    }
    return out.length ? out : null;
}

/** The address bar form of a loopback URL's port: '' for a scheme default. */
function _effectivePort(port, protocol) {
    if (port) return port;
    return protocol === 'https:' ? '443' : '80';
}

/**
 * Where a chat link should really point, or null to leave it as written.
 *
 * Returns `{ href, wsPath }`: `wsPath` is the workspace-relative path (decoded,
 * or null for a non-workspace path of this app), `href` the absolute URL on
 * this page's origin, scoped to an incognito session's folder when one is
 * open. External links, other local services and anything with `..` in it
 * come back null.
 */
export function chatLinkHref(href) {
    if (typeof href !== 'string') return null;
    const raw = href.trim();
    if (!raw || raw.startsWith('#') || raw.startsWith('?') || raw.startsWith('//')) return null;
    const hashAt = raw.indexOf('#');
    const hash = hashAt >= 0 ? raw.slice(hashAt) : '';
    const noHash = hashAt >= 0 ? raw.slice(0, hashAt) : raw;
    const pathPart = noHash.split('?')[0];
    // Checked on the text as written: URL parsing would quietly resolve a
    // `..` away and turn an escape attempt into some other workspace file.
    if (pathPart.split(/[\\/]/).some(seg => {
        let d = seg;
        try { d = decodeURIComponent(seg); } catch { /* keep it */ }
        return d === '..' || d.split(/[\\/]/).includes('..');
    })) return null;

    let wsRest = null;     // the part after a workspace prefix
    let appPath = null;    // a same-server, non-workspace path

    const scheme = /^([a-z][a-z0-9+.-]*):/i.exec(raw);
    if (scheme) {
        const proto = scheme[1].toLowerCase();
        if (proto === 'file') {
            const m = /^file:\/\/(?:localhost)?(\/[^?#]*)/i.exec(raw);
            const ws = m && WS_PREFIX.exec(m[1]);
            if (!ws) return null;
            wsRest = ws[1];
        } else if (proto === 'http' || proto === 'https') {
            let u;
            try { u = new URL(raw); } catch { return null; }
            const here = typeof location !== 'undefined' ? location : null;
            const sameOrigin = here && u.origin === here.origin;
            if (!sameOrigin && !LOOPBACK_HOSTS.has(u.hostname.toLowerCase())) return null;
            const ws = /^\/workspace\/(.*)$/.exec(u.pathname);
            if (ws) {
                wsRest = ws[1];
            } else {
                const ourPort = here ? _effectivePort(here.port, here.protocol) : null;
                if (!sameOrigin && _effectivePort(u.port, u.protocol) !== ourPort) return null;
                if (sameOrigin) return null;   // already right
                appPath = u.pathname + u.search;
            }
        } else {
            return null;   // mailto:, data:, javascript: and the rest
        }
    } else if (pathPart.startsWith('/')) {
        const ws = WS_PREFIX.exec(pathPart);
        if (!ws) return null;   // /static/..., /api/...: the app's own
        wsRest = ws[1];
    } else {
        wsRest = pathPart.replace(/^(?:\.\/)+/, '').replace(/^(?:app\/)?(?:data\/)?workspace\//, '');
    }

    const origin = typeof location !== 'undefined' ? location.origin : '';
    if (appPath !== null) return { href: origin + appPath + hash, wsPath: null };
    const segs = _wsSegments(wsRest);
    if (!segs) return null;
    return {
        href: origin + '/workspace/' + segs.map(encodeURIComponent).join('/') + _imageQuery + hash,
        wsPath: segs.join('/'),
    };
}

/** Point every workspace link under `container` at this server, and mark it.
 *  A `data-ws-path` that arrived in the message's own markup is removed
 *  first: only this function says what a link points at. */
export function enhanceChatLinks(container) {
    container.querySelectorAll('[data-ws-path]').forEach(n => n.removeAttribute('data-ws-path'));
    container.querySelectorAll('a[href]').forEach(a => {
        const link = chatLinkHref(a.getAttribute('href'));
        if (!link) return;
        a.setAttribute('href', link.href);
        if (link.wsPath) a.setAttribute('data-ws-path', link.wsPath);
    });
}

// ── Video, audio and page previews in a message ─────────────────────────────
//
// General rich media for any workspace file, not only one skill's output. A
// model that made or found a video, a sound or an HTML/SVG page links it the
// usual way (`[Play](generated_media/x/video.mp4)` or `![x](clip.mp4)`). The
// link stays as it is (it opens the Explorer); a player is added below it.
//
// Safety: every URL goes through workspaceFileSrc() (workspace only, no `..`,
// no scheme), and the players are built here AFTER sanitization, never from
// markup in the message. Media from the app's own origin is allowed by the page
// CSP (default-src 'self'). An HTML or SVG page previews in an <iframe>
// sandboxed WITHOUT allow-same-origin (scripts run, origin is opaque) and the
// server serves it with the same CSP sandbox, so it cannot reach the token or
// the API. The frame loads only when the user asks for it.

const CHAT_VIDEO_EXT = /\.(?:mp4|m4v|webm|mov|ogv)$/i;
const CHAT_AUDIO_EXT = /\.(?:mp3|wav|ogg|oga|m4a|aac|flac|opus)$/i;
const CHAT_PAGE_EXT = /\.(?:html?|svg)$/i;
// Matches WORKSPACE_SANDBOX_CSP in api/routers/workspace.py. Never add allow-same-origin.
// Also the frame of the full-screen viewer (components/page-viewer.js).
export const PAGE_SANDBOX = 'allow-scripts allow-forms allow-modals allow-pointer-lock allow-popups allow-downloads';

function _mediaPlayer(kind, src, label) {
    const box = el('span', { class: `chat-media chat-${kind}`, style: { display: 'block', margin: '6px 0 10px' } });
    if (kind === 'video') {
        box.appendChild(el('video', {
            src, controls: '', preload: 'metadata', playsinline: '', 'aria-label': label || 'Video',
            style: { display: 'block', maxWidth: '100%', maxHeight: '440px', borderRadius: '8px', background: '#000' },
        }));
    } else {
        box.appendChild(el('audio', { src, controls: '', preload: 'metadata', 'aria-label': label || 'Audio', style: { width: '100%', maxWidth: '520px' } }));
    }
    return box;
}

function _pagePreview(src, label) {
    const box = el('span', { class: 'chat-media chat-page', style: { display: 'block', margin: '4px 0 10px' } });
    const btn = el('button', { type: 'button', class: 'chat-page-btn', 'aria-expanded': 'false', title: `Preview ${label || 'page'} here`,
        style: { font: 'inherit', fontSize: '0.85em', padding: '2px 10px', borderRadius: '6px', cursor: 'pointer' } }, [text('Preview here')]);
    let frame = null;
    btn.addEventListener('click', () => {
        if (frame) { frame.remove(); frame = null; btn.textContent = 'Preview here'; btn.setAttribute('aria-expanded', 'false'); return; }
        frame = el('iframe', { src, sandbox: PAGE_SANDBOX, allowfullscreen: '', loading: 'lazy', referrerpolicy: 'no-referrer', title: label || 'Page preview',
            style: { display: 'block', width: '100%', height: '420px', marginTop: '6px', border: '1px solid rgba(127,127,127,.35)', borderRadius: '8px', background: '#fff' } });
        box.appendChild(frame); btn.textContent = 'Close preview'; btn.setAttribute('aria-expanded', 'true');
    });
    box.appendChild(btn);
    return box;
}

/** Add a player under every workspace video or audio link or image, and a
 *  click-to-load preview under every workspace HTML/SVG link. */
export function enhanceChatMedia(container) {
    const done = new Set();
    const kindOf = (raw) => {
        for (const [kind, re] of [['video', CHAT_VIDEO_EXT], ['audio', CHAT_AUDIO_EXT], ['page', CHAT_PAGE_EXT]]) {
            const src = workspaceFileSrc(raw || '', re);
            if (src) return [kind, src];
        }
        return [null, null];
    };
    // An incognito session's files live in its own folder: without the scope
    // a player or preview would load the shared workspace's file of that name.
    const scoped = (src) => src + _imageQuery;
    // `![x](clip.mp4)` arrives as an <img> that would never load: replace it by the player.
    container.querySelectorAll('img').forEach(img => {
        const [kind, src] = kindOf(img.getAttribute('src'));
        if (!kind || kind === 'page' || done.has(src)) return;
        done.add(src);
        img.replaceWith(_mediaPlayer(kind, scoped(src), (img.getAttribute('alt') || '').trim()));
    });
    container.querySelectorAll('a[href]').forEach(a => {
        // A link enhanceChatLinks() rewrote is absolute now; its marked
        // workspace path says which file it is.
        const wsPath = a.getAttribute('data-ws-path');
        const raw = wsPath ? '/workspace/' + wsPath.split('/').map(encodeURIComponent).join('/') : a.getAttribute('href');
        const [kind, src] = kindOf(raw);
        if (!kind || done.has(src)) return;
        done.add(src);
        const label = (a.textContent || '').trim();
        const node = kind === 'page' ? _pagePreview(scoped(src), label) : _mediaPlayer(kind, scoped(src), label);
        // after the link's own line: the end of its paragraph or list item, or right after the link
        const host = a.closest('p, li');
        if (host) host.appendChild(node); else a.after(node);
    });
}
