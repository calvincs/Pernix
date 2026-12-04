// Pernix — ask for one line of text in the app's own dialog.
//
// window.prompt() is unstyled, looks like a browser warning, and in an
// installed iOS app it is a bare system box. This is the same card as the
// confirm dialog (confirm.js) with one text field. Enter accepts, Escape, the
// ×, Cancel or a backdrop click cancel. The field gets focus with its text
// selected, so typing replaces the suggestion.
import { el, text } from '../../render.js';
import { icon } from '../../icons.js';
import { announce, openOverlay } from '../../a11y.js';

let _openPrompt = null;   // the live instance, one at a time

/**
 * @param {object} opts
 * @param {string} opts.title       the question, e.g. 'Name the archive'
 * @param {string} [opts.label]     a line above the field
 * @param {string} [opts.value]     the starting text
 * @param {string} [opts.placeholder]
 * @param {string} [opts.verb='OK'] the accept button's label
 * @param {boolean} [opts.allowEmpty=false] accept an empty answer
 * @param {(s: string) => string} [opts.validate] returns an error message, or
 *        '' when the text is fine. The dialog stays open on an error.
 * @param {string} [opts.selectUntil] select only the text before this suffix
 *        (e.g. '.zip'), so the extension stays when the user types.
 * @returns {Promise<string|null>} the text, or null on cancel.
 */
export function promptText({
    title, label = '', value = '', placeholder = '', verb = 'OK',
    allowEmpty = false, validate = null, selectUntil = '',
} = {}) {
    if (_openPrompt) { try { _openPrompt(); } catch { /* already gone */ } }

    return new Promise((resolve) => {
        let settled = false;
        let closeOverlay = null;

        const finish = (result) => {
            if (settled) return;
            settled = true;
            if (closeOverlay) { closeOverlay(); closeOverlay = null; }
            overlay.remove();
            if (_openPrompt === cancel) _openPrompt = null;
            resolve(result);
        };
        const cancel = () => finish(null);

        const input = el('input', {
            class: 'msg-note-input prompt-input', type: 'text', value,
            placeholder, autocomplete: 'off', enterkeyhint: 'done', autocapitalize: 'off', spellcheck: 'false',
            'aria-label': label || title,
        });
        const error = el('p', { class: 'prompt-error', role: 'alert', hidden: '' });
        const okBtn = el('button', { class: 'btn btn-primary', type: 'submit' }, [text(verb)]);

        const showError = (msg) => {
            error.textContent = msg;
            error.hidden = !msg;
            input.setAttribute('aria-invalid', msg ? 'true' : 'false');
        };
        const sync = () => {
            okBtn.disabled = !allowEmpty && !input.value.trim();
            showError('');
        };
        input.addEventListener('input', sync);

        const accept = (e) => {
            if (e) e.preventDefault();
            const v = input.value.trim();
            if (!allowEmpty && !v) return;
            const msg = validate ? (validate(v) || '') : '';
            if (msg) { showError(msg); input.focus(); return; }
            finish(v);
        };

        const fieldBlock = label
            ? el('label', { class: 'msg-note-label' }, [text(label), input])
            : input;

        const form = el('form', { class: 'modal-card confirm-card prompt-card', onSubmit: accept }, [
            el('div', { class: 'modal-header' }, [
                el('h2', {}, [text(title)]),
                el('button', {
                    class: 'modal-close', type: 'button', title: 'Cancel', 'aria-label': 'Cancel', onClick: cancel,
                }, [icon('x', { size: 14 })]),
            ]),
            el('div', { class: 'modal-body confirm-body' }, [fieldBlock, error]),
            el('div', { class: 'modal-footer' }, [
                el('button', { class: 'btn btn-secondary', type: 'button', onClick: cancel }, [text('Cancel')]),
                okBtn,
            ]),
        ]);
        const overlay = el('div', { class: 'modal-overlay confirm-overlay' }, [form]);

        let downOnBackdrop = false;
        overlay.addEventListener('mousedown', (e) => { downOnBackdrop = e.target === overlay; });
        overlay.addEventListener('click', (e) => {
            if (e.target === overlay && downOnBackdrop) cancel();
            downOnBackdrop = false;
        });

        sync();
        document.body.appendChild(overlay);
        closeOverlay = openOverlay(form, { onClose: cancel, initialFocus: input });
        try {
            const end = selectUntil && value.toLowerCase().endsWith(selectUntil.toLowerCase())
                ? value.length - selectUntil.length : value.length;
            input.setSelectionRange(0, end);
        } catch { /* not focusable yet */ }
        announce(`${title} ${label}`.trim(), { assertive: true });
    });
}
