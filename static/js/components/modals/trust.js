// Pernix — Trust tab (Explorer): canary self-check counts.
//
// It used to show grader agreement and where each turn's outcome came from.
// Both left with the model grade: most turns are now 'unchecked', so there was
// nothing real to count. What stays is whether the self-checks ran clean.
//
// So this tab is deliberately the plainest surface in the app: counts, in
// sections, with no chart anywhere. A chart would invite reading a trend into
// four data points; what these numbers are for is "is the share of grounded
// outcomes going up". Everything comes
// from one GET, and every field is optional — an older server, a subsystem
// that is off, or a table that is empty all render as zeros rather than as an
// error.
//
// Written against the API contract in docs/dev/trust-loop-hardening-plan.md
// (workstream W2); the adaptive entries and trial-arm sections went with the
// adaptive layer in 3.2. On a server without the endpoint it is a 404, and a
// 404 here is one honest sentence rather than a broken panel.

import { el, text, clear } from '../../render.js';
import { icon } from '../../icons.js';
import { get } from '../../api.js';
import { tabGlossary } from './tab-kit.js';

const MISSING_BACKEND = 'Trust metrics need the 3.2 backend';

function section(title) {
    return el('div', { class: 'adaptive-section-title' }, [text(title)]);
}

/** A count, however the server spelled "nothing here". */
function num(value) {
    const n = Number(value);
    return Number.isFinite(n) ? n : 0;
}

/**
 * One measurement: what it is on the left, the number on the right, and an
 * optional quiet line underneath saying what the number is OF. The sample
 * size lives in that line rather than in the value, because a percentage
 * printed without its n is the exact mistake this tab exists to stop making.
 */
function stat(label, value, note = '') {
    return el('div', { class: 'trust-stat' }, [
        el('div', { class: 'trust-stat-row' }, [
            el('span', { class: 'trust-stat-label' }, [text(label)]),
            el('span', { class: 'trust-stat-value' }, [text(String(value))]),
        ]),
        ...(note ? [el('div', { class: 'trust-stat-note' }, [text(note)])] : []),
    ]);
}

// ---------------------------------------------------------------------------
// Sections
// ---------------------------------------------------------------------------

function canariesSection(canaries) {
    return [
        section('Self-checks (14 days)'),
        stat('Runs', num(canaries.runs_14d)),
        stat('Failures', num(canaries.fails_14d)),
        stat(
            'Contaminated',
            num(canaries.contaminated_14d),
            'a run that reached memory or a file outside its own workspace — excluded from every measurement',
        ),
    ];
}

// ---------------------------------------------------------------------------

export async function renderTrustTab(container) {
    if (!container) return;
    clear(container);
    const refresh = () => renderTrustTab(container);

    let data;
    try {
        data = await get('/api/trust');
    } catch (e) {
        // One line, and nothing else. A 404 is not a fault to report at
        // length — it is a server that predates the trust loop.
        container.appendChild(el('div', { class: 'adaptive-empty' }, [
            text(e && e.status === 404 ? MISSING_BACKEND : `Trust metrics unavailable: ${e.message || e}`),
        ]));
        return;
    }

    container.appendChild(tabGlossary(
        'Whether the self-checks stayed clean. The grader-agreement and '
        + 'outcome-source figures left with the model grade: most turns are '
        + 'now unchecked, so they had nothing real to count.',
    ));

    container.appendChild(el('div', { class: 'adaptive-head' }, [
        el('button', {
            class: 'adaptive-btn',
            title: 'Re-read the trust metrics',
            'aria-label': 'Refresh the Trust tab',
            onClick: refresh,
        }, [icon('refresh', { size: 12 }), text('Refresh')]),
    ]));

    for (const node of canariesSection(data.canaries || {})) container.appendChild(node);
}
