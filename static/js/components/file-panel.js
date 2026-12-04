// Pernix — Explorer panel (workspace, memory, skills, jobs)

import { el, text, clear, renderMarkdown } from '../render.js';
import { icon } from '../icons.js';
import { hex, rgba, isLight } from '../theme.js';
import { get, post, del, getAuthToken } from '../api.js';
import { isCompact, isTouch, setMainInert } from '../mobile.js';
import { notify } from '../feedback.js';
import { openSettings } from './modals/settings.js';
import { confirmDanger } from './modals/confirm.js';
import { actionSheet } from './modals/sheet.js';
import { promptText } from './modals/prompt.js';
import { openPageViewer, fileSaver, saveFromUrl, prefersShareSheet } from './page-viewer.js';

function _authHdr() { const t = getAuthToken(); return t ? { 'Authorization': `Bearer ${t}` } : {}; }
import {
    buildActiveTab, buildScheduledTab, buildHistoryTab,
    setJobsCallbacks, clearElapsedTimers,
} from './modals/jobs.js';
import { renderCanaryTab } from './modals/canary.js';
import { renderTrustTab } from './modals/trust.js';
import { isIncognito } from '../incognito.js';
import { announce, overlayDepth } from '../a11y.js';

// ---------------------------------------------------------------------------
// Monaco Editor (vendored) with lightweight textarea fallback
// ---------------------------------------------------------------------------

const MONACO_LANG = {
    'python': 'python', 'javascript': 'javascript', 'typescript': 'typescript',
    'jsx': 'javascript', 'tsx': 'typescript', 'html': 'html', 'css': 'css',
    'json': 'json', 'markdown': 'markdown', 'yaml': 'yaml', 'bash': 'shell',
    'sql': 'sql', 'toml': 'ini', 'xml': 'xml', 'text': 'plaintext',
    'csv': 'plaintext', 'rust': 'rust', 'go': 'go', 'ruby': 'ruby',
    'java': 'java', 'c': 'c', 'cpp': 'cpp', 'lua': 'lua', 'r': 'r',
    'swift': 'swift', 'ini': 'ini',
};


// The editor's chrome, built from the live tokens rather than from a second
// hard-coded copy of the dark palette — which is what it was, and why it
// stayed black when the rest of the app went to paper. `base` still has to
// flip, because it is what supplies the syntax-highlighting rules.
const MONACO_THEME = 'pernix';

function defineMonacoTheme(monaco) {
    const paper = isLight();
    monaco.editor.defineTheme(MONACO_THEME, {
        base: paper ? 'vs' : 'vs-dark',
        inherit: true,
        rules: [],
        colors: {
            'editor.background': hex('--bg'),
            'editor.foreground': hex('--text-bright'),
            'editor.lineHighlightBackground': hex('--bg-surface'),
            'editor.selectionBackground': rgba('--accent', 0.15),
            'editorCursor.foreground': hex('--accent'),
            'editorLineNumber.foreground': hex('--line-faint'),
            'editorLineNumber.activeForeground': hex('--text-dim'),
            'editorIndentGuide.background': hex('--border'),
            'editorWidget.background': hex('--bg-raised'),
            'editorWidget.border': hex('--border'),
            'input.background': hex('--bg-raised'),
            'input.border': hex('--border'),
            'scrollbarSlider.background': rgba('--border', 0.6),
            'scrollbarSlider.hoverBackground': rgba('--line-faint', 0.6),
        },
    });
}

let _monacoReady = null;

function loadMonaco() {
    if (_monacoReady) return _monacoReady;
    _monacoReady = new Promise((resolve, reject) => {
        if (window.monaco) { resolve(window.monaco); return; }
        if (!window.require) { reject(new Error('Monaco loader not available')); return; }
        // Monaco is served from this origin now, so the old offline hang is
        // gone — but the timeout stays as the fallback's trigger for any
        // AMD load that stalls (a partially-populated SW cache, a half-open
        // connection), since a hung require() otherwise leaves createCodeEditor
        // awaiting forever and the file panel without any editor.
        const timer = setTimeout(() => {
            _monacoReady = null;
            reject(new Error('Monaco load timed out'));
        }, 8000);
        const _resolve = resolve;
        resolve = (m) => { clearTimeout(timer); _resolve(m); };
        window.require.config({
            paths: { vs: '/static/vendor/monaco/vs' },
        });
        window.require(['vs/editor/editor.main'], () => {
            defineMonacoTheme(window.monaco);
            // Monaco's theme is global, so a live theme change has to redefine
            // it and re-apply — otherwise the Explorer's editor stays a black
            // rectangle in the middle of a paper-coloured panel.
            window.addEventListener('pernix:theme', () => {
                defineMonacoTheme(window.monaco);
                window.monaco.editor.setTheme(MONACO_THEME);
            });
            resolve(window.monaco);
        }, reject);
    });
    return _monacoReady;
}

/**
 * Create a code editor inside `host`. Uses Monaco if available, falls back to textarea.
 * Returns { getValue, focus, dispose } — always synchronous after resolve.
 * `lang` is the EXT_LANG value (e.g. 'python', 'javascript').
 *
 * On touch there is no attempt at Monaco at all (E1). It is not that it
 * fails — it loads, and then it is the wrong editor: it swallows the caret
 * so the OS keyboard has nothing to follow, it renders 13px text that iOS
 * zooms the page for, its own scroller fights the panel's, and none of the
 * chrome it pays for (minimap, folding, multi-cursor, the command palette)
 * can be reached with a thumb. The textarea is the SAME contract, keeps the
 * system keyboard, its autocorrect and its selection handles, and is what a
 * phone can actually edit a file in. Every editor on the surface goes
 * through here, so the skill, memory, canary and space-directive editors
 * come along.
 */
async function createCodeEditor(host, content, lang, onChange) {
    if (isTouch()) return createFallbackEditor(host, content, onChange);
    try {
        const monaco = await loadMonaco();
        return createMonacoEditor(host, monaco, content, lang, onChange);
    } catch {
        return createFallbackEditor(host, content, onChange);
    }
}

function createMonacoEditor(host, monaco, content, lang, onChange) {
    const monacoLang = MONACO_LANG[lang] || 'plaintext';
    const editor = monaco.editor.create(host, {
        value: content,
        language: monacoLang,
        theme: MONACO_THEME,
        fontSize: 13,
        fontFamily: "'DM Mono', 'SF Mono', 'Fira Code', monospace",
        lineNumbers: 'on',
        minimap: { enabled: false },
        scrollBeyondLastLine: false,
        wordWrap: 'on',
        automaticLayout: true,
        tabSize: 2,
        renderWhitespace: 'selection',
        bracketPairColorization: { enabled: true },
        padding: { top: 8 },
        smoothScrolling: true,
        cursorBlinking: 'smooth',
        folding: true,
        overviewRulerLanes: 0,
        hideCursorInOverviewRuler: true,
        overviewRulerBorder: false,
        scrollbar: { verticalScrollbarSize: 6, horizontalScrollbarSize: 6 },
    });

    if (onChange) {
        editor.onDidChangeModelContent(() => onChange(editor.getValue()));
    }

    return {
        getValue: () => editor.getValue(),
        focus: () => editor.focus(),
        addSaveCommand: (fn) => {
            editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, fn);
        },
        dispose: () => editor.dispose(),
    };
}

/** Plain textarea fallback if Monaco fails to load */
function createFallbackEditor(host, content, onChange) {
    const ta = document.createElement('textarea');
    ta.className = 'ce-fallback';
    ta.value = content;
    ta.spellcheck = false;
    host.appendChild(ta);

    ta.addEventListener('keydown', (e) => {
        if (e.key === 'Tab') {
            e.preventDefault();
            const s = ta.selectionStart, end = ta.selectionEnd;
            ta.value = ta.value.substring(0, s) + '  ' + ta.value.substring(end);
            ta.selectionStart = ta.selectionEnd = s + 2;
        }
    });

    if (onChange) ta.addEventListener('input', () => onChange(ta.value));

    return {
        getValue: () => ta.value,
        focus: () => ta.focus(),
        addSaveCommand: () => {},  // handled via keydown listener on host
        dispose: () => ta.remove(),
    };
}

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------

const STORAGE_KEY = 'pernix:file-panel';
const MIN_WIDTH = 260;
const DEFAULT_WIDTH = 360;

// ---------------------------------------------------------------------------
// Navigation
//
// The Explorer carried nine peer tabs in one wrapping strip. At any panel
// width worth using they took two rows of ten-point uppercase, and nothing
// said that "Canary" and "Workspace" are different KINDS of thing — a file
// browser sat beside a governance surface as equals.
//
// Five groups, each with its own sub-tabs, puts the nine leaves one level
// down and gives the top strip a shape that fits (and scrolls, rather than
// wrapping, when it doesn't). LEAF KEYS ARE UNCHANGED: every existing deep
// link — openFilePanel({tab:'memory'}), {tab:'jobs'}, {tab:'workspace'} —
// still lands exactly where it did. The internal names the docs and the
// settings still use ride along in each tab's title. (S7)
// ---------------------------------------------------------------------------

// Exported because the Ctrl+K palette offers these same nine panes by name.
// It derives its labels from this table rather than keeping a second copy:
// the first copy drifted within one release, and a palette entry that names a
// tab the Explorer no longer has is worse than no entry at all.
export const EXPLORER_GROUPS = [
    {
        key: 'files', label: 'Files', icon: 'folder',
        tabs: [{ key: 'workspace', label: 'Workspace' }],
    },
    {
        key: 'knowledge', label: 'Knowledge', icon: 'search',
        tabs: [{ key: 'memory', label: 'Memory' }],
    },
    {
        key: 'capabilities', label: 'Capabilities', icon: 'settings',
        tabs: [
            { key: 'skills', label: 'Skills' },
            { key: 'tools', label: 'Tools' },
            { key: 'mcp', label: 'Servers', term: 'MCP' },
        ],
    },
    {
        key: 'automation', label: 'Automation', icon: 'clock',
        tabs: [{ key: 'jobs', label: 'Jobs' }],
    },
    {
        key: 'tuning', label: 'Self-tuning', icon: 'refresh',
        tabs: [
            { key: 'canary', label: 'Self-checks', term: 'Canary' },
            // Last, and deliberately so: it reads across the suite and the
            // grader rather than governing a subsystem of its own.
            { key: 'trust', label: 'Trust' },
        ],
    },
];

const TAB_KEYS = EXPLORER_GROUPS.flatMap(g => g.tabs.map(t => t.key));

// The sub-tab each group opens on when nothing else is remembered.
const DEFAULT_GROUP_TABS = Object.fromEntries(
    EXPLORER_GROUPS.map(g => [g.key, g.tabs[0].key]),
);

function _groupOf(tabKey) {
    return EXPLORER_GROUPS.find(g => g.tabs.some(t => t.key === tabKey)) || EXPLORER_GROUPS[0];
}

/**
 * Resolve what a caller asked for: a leaf key (every old one still works),
 * or a group key meaning "whichever sub-tab I was last on there".
 * Returns null for anything unrecognised, so the caller can leave the panel
 * where it is rather than jumping somewhere arbitrary.
 */
function _resolveTab(key) {
    if (TAB_KEYS.includes(key)) return key;
    const group = EXPLORER_GROUPS.find(g => g.key === key);
    if (group) return _state.groupTabs[group.key] || group.tabs[0].key;
    return null;
}

let _panel = null;        // root DOM element
let _state = {
    open: false,
    width: DEFAULT_WIDTH,
    tab: 'workspace',     // one of TAB_KEYS
    group: 'files',       // the group that tab lives in
    groupTabs: { ...DEFAULT_GROUP_TABS },  // last sub-tab visited per group
    viewMode: 'tree',     // tree | viewer | editor
    expandedDirs: new Set(),
    currentFile: null,    // { path, content, source, modified }
    dirty: false,
    originalContent: '',
    wsSortBy: 'name',     // name | date | size — workspace file sort key
    wsView: 'list',       // list | grid — how the workspace listing is laid out
};

let _activeEditor = null; // current Monaco editor instance { editor, getValue, dispose }
let _wsEntries = [];      // current directory entries from API
let _wsCurrentPath = '';   // current workspace directory path
let _wsParent = null;      // parent path (null at root)
let _wsSearchQuery = '';   // active search query
let _wsSearchTimer = null;  // debounce timer for workspace search
let _wsSeq = 0;           // request sequencing — discard stale directory responses
// Upload rows: an entry per file being sent, kept OUTSIDE the DOM so a
// directory re-render cannot wipe an error the user has not read yet.
// [{ name, state: 'uploading' | 'error', detail }] (F1/S8)
let _wsUploads = [];
let _jobRenderTimer = null; // debounce timer for job panel re-renders
let _memoryFiles = [];
let _memoryResults = [];
let _memorySeq = 0;       // request sequencing for search
let _memoryQuery = '';    // live search query (kept for Load more)
let _memoryHasMore = false;
let _memoryFilter = '';   // filter over the FILE list, not the entries
let _memoryFilterTimer = null;
let _memoryListEl = null; // stable results/file-list container
const MEMORY_PAGE = 10;   // rows per search page
let _selectSessionFn = null;
let _jobsSubTab = 'scheduled'; // active | scheduled | history
let _skills = [];
let _tools = [];
let _autoApproveDangerous = false;
let _toolsSearchQuery = '';
let _toolsSearchTimer = null;
let _toolsSortBy = 'name';
let _toolsListEl = null;  // stable container for the filtered list; updated in-place on search
let _skillsSearchQuery = '';
let _skillsSearchTimer = null;
let _skillsListEl = null;
let _jobsSearchQuery = '';
let _jobsSearchTimer = null;
let _jobsContentEl = null;
let _lastSnoozeActivity = null; // latest snooze.activity payload while a cycle runs
let _pendingProposals = [];
let _searchTimer = null;

// An incognito session has its own folder. While one is open, the Workspace
// tab lists that folder, every file URL carries its id, and nothing about it
// reaches localStorage. The ordinary place you were is kept here and put back
// when you return to an ordinary session. Every other session's requests stay
// exactly as they were. The scope itself and the URL helpers sit in the
// preview ownership block below, because every preview is read through them.
let _ordinaryWs = null;    // { path, expanded } saved while _scopeSid is set

// ---------------------------------------------------------------------------
// Extension maps
// ---------------------------------------------------------------------------

const EXT_LANG = {
    '.py': 'python', '.js': 'javascript', '.ts': 'typescript', '.jsx': 'jsx',
    '.tsx': 'tsx', '.html': 'html', '.htm': 'html', '.css': 'css',
    '.json': 'json', '.md': 'markdown', '.yaml': 'yaml', '.yml': 'yaml',
    '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash', '.sql': 'sql',
    '.toml': 'toml', '.xml': 'xml', '.txt': 'text', '.csv': 'csv',
    '.rs': 'rust', '.go': 'go', '.rb': 'ruby', '.java': 'java',
    '.c': 'c', '.cpp': 'cpp', '.h': 'c', '.hpp': 'cpp',
    '.lua': 'lua', '.r': 'r', '.swift': 'swift',
    '.env': 'text', '.cfg': 'ini', '.ini': 'ini', '.conf': 'text',
};

const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.ico', '.bmp']);
const VIDEO_EXTS = new Set(['.mp4', '.webm', '.ogg', '.mov', '.avi', '.mkv']);
const AUDIO_EXTS = new Set(['.mp3', '.wav', '.ogg', '.flac', '.aac', '.m4a', '.wma']);
const BINARY_EXTS = new Set([
    '.zip', '.tar', '.gz', '.bz2', '.xz', '.7z', '.rar',
    '.exe', '.dll', '.so', '.dylib', '.bin', '.dat',
    '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.woff', '.woff2', '.ttf', '.otf', '.eot',
    '.sqlite', '.db', '.pyc', '.class', '.o', '.a',
]);
const MAX_TEXT_SIZE = 2 * 1024 * 1024; // 2MB — don't load larger files as text
// The image path had no ceiling at all: resp.blob() buffered whatever the
// server sent, and IMAGE_EXTS includes .svg, so a generated plot or a
// multi-megabyte SVG went straight into the tab's memory. 16MB is generous
// for a screenshot and still bounded; past it the viewer falls back to the
// same 'too-large' card the text path uses, which still offers open and
// download. This is a COMPLEMENT to the lifecycle below, never a substitute
// for it — a bounded leak is still a leak. (S21)
const MAX_IMAGE_SIZE = 16 * 1024 * 1024; // 16MB — don't buffer larger images as blobs

function getExt(name) {
    const dot = name.lastIndexOf('.');
    return dot >= 0 ? name.slice(dot).toLowerCase() : '';
}

function getLang(name) { return EXT_LANG[getExt(name)] || 'text'; }
function isImage(name) { return IMAGE_EXTS.has(getExt(name)); }
function isVideo(name) { return VIDEO_EXTS.has(getExt(name)); }
function isAudio(name) { return AUDIO_EXTS.has(getExt(name)); }
function isBinary(name) { return BINARY_EXTS.has(getExt(name)); }
function isMedia(name) { return isImage(name) || isVideo(name) || isAudio(name); }
function isMarkdown(name) { return ['.md', '.markdown'].includes(getExt(name)); }

const BROWSER_VIEWABLE = new Set([
    '.html', '.htm', '.svg', '.pdf',
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.bmp',
    '.mp4', '.webm', '.ogg', '.mp3', '.wav',
    '.txt', '.json', '.xml', '.csv',
]);
function canOpenInBrowser(name) { return BROWSER_VIEWABLE.has(getExt(name)); }

// ---------------------------------------------------------------------------
// Persistence
// ---------------------------------------------------------------------------

function saveState() {
    try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify({
            open: _state.open,
            width: _state.width,
            tab: _state.tab,
            // Which group you were in, and where you were inside each of the
            // others — so coming back to Capabilities returns you to Servers
            // rather than starting over at Skills. (S7)
            group: _state.group,
            groupTabs: _state.groupTabs,
            // Never an incognito folder's paths: those stay in memory.
            expandedDirs: [...(_scopeSid ? (_ordinaryWs?.expanded || []) : _state.expandedDirs)],
            wsPath: _scopeSid ? (_ordinaryWs?.path || '') : _wsCurrentPath,
            wsSortBy: _state.wsSortBy,
            wsView: _state.wsView,
        }));
    } catch {}
}

function loadState() {
    try {
        const raw = localStorage.getItem(STORAGE_KEY);
        if (!raw) return;
        const s = JSON.parse(raw);
        if (typeof s.open === 'boolean') _state.open = s.open;
        if (typeof s.width === 'number') _state.width = Math.max(MIN_WIDTH, s.width);
        // A tab key from a build that had different ones (or a hand-edited
        // entry) must not leave the panel showing nothing.
        if (typeof s.tab === 'string' && TAB_KEYS.includes(s.tab)) _state.tab = s.tab;
        if (s.groupTabs && typeof s.groupTabs === 'object') {
            for (const [gk, tk] of Object.entries(s.groupTabs)) {
                if (gk in _state.groupTabs && TAB_KEYS.includes(tk) && _groupOf(tk).key === gk) {
                    _state.groupTabs[gk] = tk;
                }
            }
        }
        _state.group = _groupOf(_state.tab).key;
        _state.groupTabs[_state.group] = _state.tab;
        if (Array.isArray(s.expandedDirs)) _state.expandedDirs = new Set(s.expandedDirs);
        if (typeof s.wsPath === 'string') _wsCurrentPath = s.wsPath;
        if (s.wsSortBy === 'name' || s.wsSortBy === 'date' || s.wsSortBy === 'size') {
            _state.wsSortBy = s.wsSortBy;
        }
        if (s.wsView === 'list' || s.wsView === 'grid') _state.wsView = s.wsView;
    } catch {}
}

// ---------------------------------------------------------------------------
// Incognito scope
// ---------------------------------------------------------------------------

/**
 * Point the Workspace tab at the open session's folder when it is incognito,
 * or back at the shared workspace. Called by app.js on every session switch.
 *
 * @param {string|null} sid  the open session, or null
 */
export function setWorkspaceScope(sid) {
    const next = sid && isIncognito(sid) ? sid : null;
    if (next === _scopeSid) return;
    const prev = _scopeSid;
    if (!prev) _ordinaryWs = { path: _wsCurrentPath, expanded: _state.expandedDirs };
    _scopeSid = next;
    if (next) {
        _wsCurrentPath = '';
        _state.expandedDirs = new Set();
    } else if (_ordinaryWs) {
        _wsCurrentPath = _ordinaryWs.path;
        _state.expandedDirs = _ordinaryWs.expanded;
        _ordinaryWs = null;
    }
    _wsSearchQuery = '';
    _wsEntries = [];
    _wsParent = null;
    _wsSelected = new Set();
    _wsAnchor = null;
    _wsSelectMode = false;
    // A file open from the other folder belongs to it. Unsaved edits stay on
    // screen and still save to where they came from; anything else closes.
    const file = _state.currentFile;
    if (file && file.source === 'workspace') {
        if (_state.dirty) {
            if (!('scope' in file)) file.scope = prev;
        } else {
            _disposePreview();
            _state.currentFile = null;
            _state.viewMode = 'tree';
        }
    }
    if (_panel && _state.open && _state.tab === 'workspace') loadWorkspace({ path: _wsCurrentPath });
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

export { createCodeEditor };

export function initFilePanel({ selectSession } = {}) {
    loadState();
    _panel = document.getElementById('file-panel');
    if (!_panel) return;

    // Wire up jobs tab callbacks
    _selectSessionFn = selectSession || null;
    setJobsCallbacks({
        refresh: () => loadJobs(),
        setSubTab: (tab) => { _jobsSubTab = tab; },
        selectSession: (sid) => {
            toggleFilePanel();
            if (_selectSessionFn) _selectSessionFn(sid);
        },
    });

    // Listen for SSE job events to refresh jobs tab
    window.addEventListener('pernix:job-event', _onJobEvent);

    // Rotating a tablet into portrait turns an open side column into a
    // full-screen overlay and back; the modality has to follow.
    window.addEventListener('pernix:tier-change', () => _syncPanelModality(false));

    buildPanelDOM();

    if (_state.open) {
        _panel.classList.add('open');
        _panel.style.width = _state.width + 'px';
        document.getElementById('files-btn')?.classList.add('active');
        loadTabData();
    }
    _syncPanelInert();
    // A restored-open panel is modal on compact, but it did not steal focus
    // from anyone: nobody has typed yet at boot.
    _syncPanelModality(false);
}

// A closed Explorer is width:0 + overflow:hidden — invisible, but every tab
// button, tree row and editor inside it stayed in the tab order and in the
// accessibility tree. inert removes both; it is cleared the moment the panel
// opens. (A12)
// Tree rows, breadcrumb segments and sortable column headers were plain
// <div>/<span> elements carrying a click handler: visible, clickable by mouse,
// and completely unreachable from a keyboard or a screen reader. role=button +
// a tab stop + Enter/Space is the minimum that makes them real controls. (A1)
// `onSpace`, when given, takes Space instead of onActivate: a workspace row
// toggles its selection on Space and opens on Enter.
function _makeActivatable(node, label, onActivate, { onSpace = null } = {}) {
    node.setAttribute('role', 'button');
    node.setAttribute('tabindex', '0');
    if (label) node.setAttribute('aria-label', label);
    node.addEventListener('click', onActivate);
    node.addEventListener('keydown', (e) => {
        // A real <button> nested inside the row (delete) handles its own keys;
        // without this the row would fire a second time on the way up.
        if (e.target !== node) return;
        if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') return;
        e.preventDefault();
        if (onSpace && e.key !== 'Enter') onSpace(e);
        else onActivate(e);
    });
    return node;
}

function _syncPanelInert() {
    _panel?.toggleAttribute('inert', !_state.open);
}

// Below 900px the Explorer covers the whole screen, so it is a modal surface
// in every sense the assistive layer cares about: the transcript underneath
// goes inert and focus moves inside, the way openOverlay does it for a dialog.
// Above 899px it is a column BESIDE the chat — inerting #main there would take
// away the conversation the file was opened to answer. (E4)
let _fpReturnFocus = null;

function _syncPanelModality(moveFocus = true) {
    const modal = _state.open && isCompact();
    if (modal && !_fpReturnFocus) _fpReturnFocus = document.activeElement;
    setMainInert('explorer', modal);
    if (modal) {
        // #main's inert is cleared/applied above; the panel's own is cleared by
        // _syncPanelInert, and focus() into an inert subtree is a silent no-op.
        if (!moveFocus) return;
        const target = _panel.querySelector('.fp-close')
            || _panel.querySelector('.fp-group-btn.active, .fp-tab-btn.active')
            || _panel;
        target.focus();
        return;
    }
    const back = _fpReturnFocus;
    _fpReturnFocus = null;
    if (!moveFocus || !back) return;
    if (document.contains(back) && typeof back.focus === 'function') back.focus();
    else document.getElementById('files-btn')?.focus();
}

// One question in one place. Every path that throws away an in-progress edit
// — closing the panel, switching tabs, opening another file, Back/Cancel in
// either editor — asks through this, and a confirmed discard clears the flag
// so the beforeunload handler stops prompting for changes the user already
// agreed to lose. (S1)
//
// Clean: returns true at once, so the caller carries on in the same tick.
// Dirty: returns false, so the caller stops, and asks in the app's own
// dialog (window.confirm is a bare system box in an installed iOS app). On
// Discard the flag is cleared and `retry` runs: the caller passes itself, and
// this time it finds nothing unsaved and goes straight through.
let _discardAsk = null;
function guardDirty(retry) {
    if (!_state.dirty) return true;
    if (_discardAsk) return false;          // already asking
    _discardAsk = confirmDanger({
        title: 'Discard unsaved changes?',
        body: 'Your edits to this file have not been saved.',
        verb: 'Discard',
        cancelLabel: 'Keep editing',
    }).then((ok) => {
        _discardAsk = null;
        if (!ok) return;
        _state.dirty = false;
        if (typeof retry === 'function') retry();
    });
    return false;
}

export function toggleFilePanel() {
    if (_state.open && !guardDirty(toggleFilePanel)) return;
    _state.open = !_state.open;
    if (_state.open) {
        _panel.classList.add('open');
        // The stored width is a docked-column measurement; the compact tier
        // makes the panel full-screen and has no use for it.
        if (!isCompact()) _panel.style.width = _state.width + 'px';
        document.getElementById('files-btn')?.classList.add('active');
        loadTabData();
    } else {
        // Closing the panel is panel teardown: the preview stops being visible,
        // so it stops being owned. (S21)
        _disposePreview();
        _panel.classList.remove('open');
        _panel.style.width = '';
        document.getElementById('files-btn')?.classList.remove('active');
    }
    _syncPanelInert();
    _syncPanelModality();
    saveState();
}

export function openFilePanel(opts = {}) {
    if (!_state.open) {
        _state.open = true;
        _panel.classList.add('open');
        if (!isCompact()) _panel.style.width = _state.width + 'px';
        document.getElementById('files-btn')?.classList.add('active');
        _syncPanelInert();
        _syncPanelModality();
    }
    if (opts.tab) {
        // Leaf keys and group keys both work; anything unknown leaves the
        // panel on whatever it was already showing.
        const key = _resolveTab(opts.tab);
        if (key) {
            _state.tab = key;
            _state.group = _groupOf(key).key;
            _state.groupTabs[_state.group] = key;
            renderTabs();
        }
    }
    if (opts.file) {
        if (!guardDirty(() => openFilePanel(opts))) return;
        viewFile(opts.file, 'workspace');
    }
    loadTabData();
    saveState();
}

// ---------------------------------------------------------------------------
// DOM construction
// ---------------------------------------------------------------------------

function buildPanelDOM() {
    // Resize handle
    const handle = el('div', { class: 'fp-resize-handle' });
    initResize(handle);

    // Header
    const closeBtn = el('button', {
        class: 'fp-close', title: 'Close', 'aria-label': 'Close the Explorer',
    }, [text('\u00d7')]);
    closeBtn.addEventListener('click', toggleFilePanel);
    const header = el('div', { class: 'fp-header' }, [
        el('span', { class: 'fp-header-title' }, [text('Explorer')]),
        closeBtn,
    ]);

    // Tab bar
    const tabBar = el('div', { class: 'fp-nav', id: 'fp-tab-bar' });

    // Tab content containers
    const wsContent = el('div', { class: 'fp-tab-content', 'data-tab': 'workspace', id: 'fp-workspace' });
    const memContent = el('div', { class: 'fp-tab-content', 'data-tab': 'memory', id: 'fp-memory' });
    const skillContent = el('div', { class: 'fp-tab-content', 'data-tab': 'skills', id: 'fp-skills' });
    const jobsContent = el('div', { class: 'fp-tab-content', 'data-tab': 'jobs', id: 'fp-jobs' });
    const toolsContent = el('div', { class: 'fp-tab-content', 'data-tab': 'tools', id: 'fp-tools' });
    const mcpContent = el('div', { class: 'fp-tab-content', 'data-tab': 'mcp', id: 'fp-mcp' });
    const canaryContent = el('div', { class: 'fp-tab-content', 'data-tab': 'canary', id: 'fp-canary' });
    const trustContent = el('div', { class: 'fp-tab-content', 'data-tab': 'trust', id: 'fp-trust' });

    _panel.appendChild(handle);
    _panel.appendChild(header);
    _panel.appendChild(tabBar);
    _panel.appendChild(wsContent);
    _panel.appendChild(memContent);
    _panel.appendChild(skillContent);
    _panel.appendChild(toolsContent);
    _panel.appendChild(mcpContent);
    _panel.appendChild(jobsContent);
    _panel.appendChild(canaryContent);
    _panel.appendChild(trustContent);

    renderTabs();
}

/**
 * Make a horizontally scrolling tab strip say where it is (P8).
 *
 * A strip that scrolls looks exactly like one that does not: the tabs past
 * the edge are invisible, and nothing suggests there is anything to swipe
 * to. This writes `data-scroll` on the strip — "none" when everything fits,
 * otherwise "start", "mid" or "end" for which edge still has tabs behind it
 * — and the stylesheet paints an edge fade from that.
 *
 * The four strips that need it (the Explorer's two, the settings tabs and
 * the shared .tab-bar in the space and timeline modals) all call this, so
 * they cannot drift apart.
 *
 * @param {HTMLElement} strip     the scrolling container.
 * @param {HTMLElement} [active]  the selected tab, brought into view.
 * @returns {(next?: HTMLElement) => void} call it when the selection changes:
 *          the tab you just landed on can be off the right edge, after a
 *          deep link or on a narrow panel.
 */
export function bindStripScroll(strip, active = null) {
    if (!strip) return () => {};

    const sync = () => {
        const slack = strip.scrollWidth - strip.clientWidth;
        if (slack <= 1) { strip.dataset.scroll = 'none'; return; }
        const x = strip.scrollLeft;
        strip.dataset.scroll = x <= 1 ? 'start' : x >= slack - 1 ? 'end' : 'mid';
    };

    strip.addEventListener('scroll', sync, { passive: true });
    // A ResizeObserver on the strip catches the Explorer's drag handle, a
    // rotation and the 900px crossing alike, and stops on its own when the
    // strip is thrown away — which these are, on every re-render.
    if (typeof ResizeObserver === 'function') {
        new ResizeObserver(sync).observe(strip);
    } else {
        const onResize = () => {
            if (!strip.isConnected) { window.removeEventListener('resize', onResize); return; }
            sync();
        };
        window.addEventListener('resize', onResize);
    }

    const reveal = (next) => {
        sync();
        (next || active)?.scrollIntoView({ inline: 'nearest', block: 'nearest' });
    };

    sync();
    // scrollWidth is only right once the browser has laid the buttons out,
    // and this runs on the render that builds them. Wrapped, not passed
    // directly: rAF hands its callback a timestamp, and reveal() would take
    // that number for the tab to scroll to.
    requestAnimationFrame(() => reveal());
    return reveal;
}

// Roving tabindex: one tab stop per strip, arrows move inside it — the
// contract role="tab" commits you to. Shared by both levels.
function _stripArrows(e, ids, index) {
    const delta = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
    let target = null;
    if (delta) target = ids[(index + delta + ids.length) % ids.length];
    else if (e.key === 'Home') target = ids[0];
    else if (e.key === 'End') target = ids[ids.length - 1];
    if (!target) return;
    e.preventDefault();
    // The click rebuilds the strip — focus the NEW node, not this one.
    document.getElementById(target)?.click();
    document.getElementById(target)?.focus();
}

function _selectTab(key) {
    if (!key || key === _state.tab) return;
    if (!guardDirty(() => _selectTab(key))) return;
    if (_state.tab === 'jobs' && key !== 'jobs') clearElapsedTimers();
    _state.tab = key;
    _state.group = _groupOf(key).key;
    _state.groupTabs[_state.group] = key;
    // Leaving the tab is leaving the preview: without this the blob stayed
    // pinned for the life of the tab, invisible and unreachable. (S21)
    _disposePreview();
    _state.viewMode = 'tree';
    _state.currentFile = null;
    renderTabs();
    loadTabData();
    saveState();
}

function renderTabs() {
    const nav = document.getElementById('fp-tab-bar');
    if (!nav) return;
    clear(nav);

    const activeTab = _state.tab;
    const activeGroup = _groupOf(activeTab);
    const groupIds = EXPLORER_GROUPS.map(g => `fp-group-${g.key}`);

    // --- level one: the five groups, one non-wrapping row ---
    const groupBar = el('div', {
        class: 'fp-group-bar', role: 'tablist', 'aria-label': 'Explorer sections',
    });
    let activeGroupBtn = null;
    EXPLORER_GROUPS.forEach((g, gi) => {
        const selected = g.key === activeGroup.key;
        const lands = selected ? activeTab : (_state.groupTabs[g.key] || g.tabs[0].key);
        const btn = el('button', {
            class: `fp-tab-btn fp-group-btn${selected ? ' active' : ''}`,
            id: `fp-group-${g.key}`,
            type: 'button',
            'data-group': g.key,
            role: 'tab',
            'aria-selected': String(selected),
            'aria-controls': `fp-${lands}`,
            tabindex: selected ? '0' : '-1',
            title: g.tabs.length > 1
                ? `${g.label} — ${g.tabs.map(t => (t.term ? `${t.label} (${t.term})` : t.label)).join(', ')}`
                : g.label,
        }, [
            icon(g.icon, { size: 13 }),
            el('span', { class: 'fp-group-label' }, [text(g.label)]),
        ]);
        btn.addEventListener('click', () => _selectTab(_resolveTab(g.key)));
        btn.addEventListener('keydown', (e) => _stripArrows(e, groupIds, gi));
        if (selected) activeGroupBtn = btn;
        groupBar.appendChild(btn);
    });
    nav.appendChild(groupBar);
    bindStripScroll(groupBar, activeGroupBtn);

    // --- level two: only where a group actually has more than one view ---
    if (activeGroup.tabs.length > 1) {
        const subIds = activeGroup.tabs.map(t => `fp-tab-${t.key}`);
        const subBar = el('div', {
            class: 'fp-subtab-bar', role: 'tablist',
            'aria-label': `${activeGroup.label} views`,
        });
        let activeSubBtn = null;
        activeGroup.tabs.forEach((t, ti) => {
            const selected = t.key === activeTab;
            const btn = el('button', {
                class: `fp-tab-btn fp-subtab-btn${selected ? ' active' : ''}`,
                id: `fp-tab-${t.key}`,
                type: 'button',
                'data-tab': t.key,
                role: 'tab',
                'aria-selected': String(selected),
                'aria-controls': `fp-${t.key}`,
                tabindex: selected ? '0' : '-1',
                // The internal term stays one hover away: the docs, the
                // settings and the agent's logs all still say "Canary".
                title: t.term ? `${t.label} (${t.term})` : t.label,
            }, [text(t.label)]);
            btn.addEventListener('click', () => _selectTab(t.key));
            btn.addEventListener('keydown', (e) => _stripArrows(e, subIds, ti));
            if (selected) activeSubBtn = btn;
            subBar.appendChild(btn);
        });
        nav.appendChild(subBar);
        bindStripScroll(subBar, activeSubBtn);
    }

    // Show/hide tab content
    TAB_KEYS.forEach(key => {
        const container = document.getElementById(`fp-${key}`);
        if (!container) return;
        const group = _groupOf(key);
        container.classList.toggle('active', key === activeTab);
        container.setAttribute('role', 'tabpanel');
        // A panel is labelled by whichever control is actually on screen for
        // it: its sub-tab when that strip is showing, its group otherwise.
        container.setAttribute(
            'aria-labelledby',
            group.key === activeGroup.key && group.tabs.length > 1
                ? `fp-tab-${key}`
                : `fp-group-${group.key}`,
        );
        // The panel scrolls, so it needs to be reachable in its own right.
        // Inactive panels are display:none and therefore not focusable.
        container.setAttribute('tabindex', '0');
    });

}

async function loadTabData() {
    if (_state.tab === 'workspace') await loadWorkspace();
    else if (_state.tab === 'memory') await loadMemory();
    else if (_state.tab === 'skills') await loadSkills();
    else if (_state.tab === 'tools') await loadTools();
    else if (_state.tab === 'mcp') await loadMcp();
    else if (_state.tab === 'jobs') await loadJobs();
    else if (_state.tab === 'canary') await renderCanaryTab(document.getElementById('fp-canary'));
    else if (_state.tab === 'trust') await renderTrustTab(document.getElementById('fp-trust'));
}

// ---------------------------------------------------------------------------
// Workspace thumbnails
// ---------------------------------------------------------------------------
//
// A row (list) or tile (grid) shows its file's picture once it scrolls near
// the screen: one IntersectionObserver for the whole listing, at most four
// requests at a time, nothing at all when the browser asks to save data. Until
// the picture arrives, and whenever it cannot be made (the server answers
// 415), the row shows an icon for the kind of file. SVG is shown as itself,
// through <img>, where its scripts cannot run; the server never rasterizes it.

const THUMB_IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.tif', '.tiff', '.heic', '.heif']);
const THUMB_VIDEO_EXTS = new Set(['.mp4', '.webm', '.mov', '.m4v', '.mkv', '.avi', '.ogv']);
const SVG_THUMB_MAX = 512 * 1024;   // a bigger SVG is a drawing to open, not to decode per row
const THUMB_MAX_IN_FLIGHT = 4;
let _thumbObserver = null;
let _thumbQueue = [];
let _thumbInFlight = 0;
const _thumbFailed = new Set();     // srcs that failed this page load: not asked for again

/** 'image' | 'film' | 'music' | 'file': the icon a file row shows. */
function _fileKind(name) {
    const ext = getExt(name);
    if (IMAGE_EXTS.has(ext) || THUMB_IMAGE_EXTS.has(ext)) return 'image';
    if (ext === '.ogg' || AUDIO_EXTS.has(ext) || ext === '.opus' || ext === '.oga') return 'music';
    if (VIDEO_EXTS.has(ext) || THUMB_VIDEO_EXTS.has(ext)) return 'film';
    return 'file';
}

/** Where a row's picture comes from, or null for a file that has none. */
function _thumbSrc(entry, size, sid = _scopeSid) {
    const ext = getExt(entry.name);
    const scope = _scopeQuery(sid);
    if (ext === '.svg') {
        if ((entry.size || 0) > SVG_THUMB_MAX) return null;
        const path = entry.path.split('/').map(encodeURIComponent).join('/');
        return `/workspace/${path}${scope ? `?${scope}` : ''}`;
    }
    if (!THUMB_IMAGE_EXTS.has(ext) && !THUMB_VIDEO_EXTS.has(ext)) return null;
    const q = [
        `path=${encodeURIComponent(entry.path)}`,
        `size=${size}`,
        `v=${Math.round((entry.modified || 0) * 1000)}`,
    ];
    if (scope) q.push(scope);
    return `/api/workspace/thumb?${q.join('&')}`;
}

function _thumbsEnabled() {
    if (typeof IntersectionObserver === 'undefined') return false;
    const conn = typeof navigator !== 'undefined' ? navigator.connection : null;
    return !(conn && conn.saveData);
}

/** Forget the previous listing's rows: called before every render. */
function _resetThumbs() {
    if (_thumbObserver) _thumbObserver.disconnect();
    _thumbQueue = [];
}

function _observeThumb(img) {
    if (!_thumbObserver) {
        _thumbObserver = new IntersectionObserver((seen) => {
            for (const e of seen) {
                if (!e.isIntersecting) continue;
                _thumbObserver.unobserve(e.target);
                _thumbQueue.push(e.target);
            }
            _pumpThumbs();
        }, { rootMargin: '200px 0px' });
    }
    _thumbObserver.observe(img);
}

function _pumpThumbs() {
    while (_thumbInFlight < THUMB_MAX_IN_FLIGHT && _thumbQueue.length) {
        const img = _thumbQueue.shift();
        const src = img.dataset.src;
        if (!img.isConnected || !src) continue;
        _thumbInFlight++;
        let settled = false;
        const finish = (ok) => {
            if (settled) return;
            settled = true;
            _thumbInFlight = Math.max(0, _thumbInFlight - 1);
            if (ok) img.parentNode?.classList.add('has-thumb');
            else { _thumbFailed.add(src); img.remove(); }
            _pumpThumbs();
        };
        img.onload = () => finish(true);
        img.onerror = () => finish(false);
        img.src = src;
    }
}

/** The icon cell of a row or tile: a kind icon, plus a lazy picture. */
function _entryIcon(entry, grid) {
    const isDir = entry.type === 'dir';
    const kind = isDir ? 'folder' : _fileKind(entry.name);
    const cell = el('span', { class: `fp-tree-icon fp-kind-${kind}` }, [icon(kind, { size: grid ? 40 : 14 })]);
    if (isDir || !_thumbsEnabled()) return cell;
    const src = _thumbSrc(entry, grid ? 256 : 64);
    if (!src || _thumbFailed.has(src)) return cell;
    const img = el('img', { class: 'fp-thumb', alt: '', decoding: 'async', draggable: 'false' });
    img.dataset.src = src;
    cell.appendChild(img);
    _observeThumb(img);
    return cell;
}

// ---------------------------------------------------------------------------
// Workspace tab
// ---------------------------------------------------------------------------

async function loadWorkspace(opts = {}) {
    const seq = ++_wsSeq;
    const query = opts.query ?? '';
    const navPath = opts.path ?? _wsCurrentPath;

    try {
        let url = '/api/workspace';
        const params = [];
        if (query) params.push(`q=${encodeURIComponent(query)}`);
        if (navPath) params.push(`path=${encodeURIComponent(navPath)}`);
        if (_scopeSid) params.push(_scopeQuery());
        if (params.length) url += '?' + params.join('&');

        const data = await get(url);
        if (seq !== _wsSeq) return; // stale — a newer request is already in flight
        _wsEntries = data.entries || [];
        _wsParent = data.parent ?? null;
        const listingKey = `${_scopeSid || ''}|${query ? `q:${query}` : `p:${data.path || ''}`}`;
        _wsSelected = _selectionForListing(_wsSelected, _wsListingKey, listingKey, _wsEntries);
        if (_wsListingKey !== listingKey) { _wsAnchor = null; _wsSelectMode = false; }
        _wsListingKey = listingKey;
        if (!query) {
            _wsCurrentPath = data.path || '';
            saveState();
        }
    } catch (e) {
        if (seq !== _wsSeq) return; // stale
        _wsEntries = [];
        _wsParent = null;
        // If we tried to navigate to a stale path, fall back to root
        if (navPath && navPath !== '') {
            _wsCurrentPath = '';
            _wsParent = null;
            saveState();
            return loadWorkspace();
        }
        // Already at the root and it still failed — that is not a stale
        // bookmark, it is the workspace being unreadable.
        notify('error', `Could not list the workspace: ${e.message || e}`);
    }
    renderWorkspace();
}

function renderWorkspace() {
    const container = document.getElementById('fp-workspace');
    if (!container) return;
    disposeActiveEditor();
    clear(container);
    _resetThumbs();
    // The previous render's rows and bar are gone; nothing may act on them.
    _wsSelBar = null;
    _wsTreeEl = null;
    _wsRowEls = new Map();
    _wsVisibleOrder = [];

    if (_state.viewMode === 'viewer' && _state.currentFile) {
        renderViewer(container);
        return;
    }
    if (_state.viewMode === 'editor' && _state.currentFile) {
        renderEditor(container);
        return;
    }

    // Section header with refresh + upload buttons
    const refreshBtn = el('button', {
        class: 'fp-icon-btn', title: 'Refresh', 'aria-label': 'Refresh the workspace listing',
    }, [text('\u21bb')]);
    refreshBtn.addEventListener('click', () => {
        _wsSearchQuery = '';
        loadWorkspace({ path: _wsCurrentPath });
    });

    const rootName = _scopeSid ? 'this chat\u2019s folder' : 'the workspace root';
    const uploadBtn = el('button', {
        class: 'fp-icon-btn',
        title: _wsCurrentPath ? `Upload into ${_wsCurrentPath}/` : `Upload into ${rootName}`,
        'aria-label': _wsCurrentPath
            ? `Upload a file into ${_wsCurrentPath}`
            : `Upload a file into ${rootName}`,
    }, [icon('arrow-up')]);
    uploadBtn.addEventListener('click', triggerUpload);

    const grid = _state.wsView === 'grid';
    const viewBtn = el('button', {
        class: 'fp-icon-btn fp-view-toggle',
        title: grid ? 'Show as a list' : 'Show as a grid of pictures',
        'aria-label': grid ? 'Show the files as a list' : 'Show the files as a grid of pictures',
    }, [icon(grid ? 'list' : 'grid')]);
    viewBtn.addEventListener('click', () => {
        _state.wsView = grid ? 'list' : 'grid';
        saveState();
        renderWorkspace();
    });

    _wsSelectBtn = el('button', {
        class: 'fp-icon-btn fp-select-toggle',
        title: 'Select files',
        'aria-label': 'Select files',
        'aria-pressed': String(_wsSelectMode),
    }, [icon('check')]);
    _wsSelectBtn.addEventListener('click', _toggleSelectMode);

    const fileCount = _wsEntries.filter(e => e.type === 'file').length;
    const dirCount = _wsEntries.filter(e => e.type === 'dir').length;
    const totalSize = _wsEntries.reduce((sum, e) => sum + (e.size || 0), 0);
    const countParts = [];
    if (dirCount) countParts.push(`${dirCount} folder${dirCount !== 1 ? 's' : ''}`);
    if (fileCount) countParts.push(`${fileCount} file${fileCount !== 1 ? 's' : ''}`);
    if (totalSize) countParts.push(formatSize(totalSize));
    const subtitle = countParts.join(' \u00b7 ') || 'empty';

    container.appendChild(el('div', { class: 'fp-section-header' }, [
        el('div', {}, [
            el('span', { class: 'fp-section-label' }, [text('Workspace')]),
            ...(_scopeSid ? [el('span', { class: 'fp-scope-label' }, [
                icon('incognito', { size: 12 }),
                text('This chat\u2019s folder'),
            ])] : []),
            el('div', { class: 'fp-section-sub' }, [text(subtitle)]),
        ]),
        el('div', { class: 'fp-section-actions' }, [_wsSelectBtn, viewBtn, refreshBtn, uploadBtn]),
    ]));
    container.appendChild(_scopeSid ? _buildTabDesc(
        'This incognito chat\u2019s own folder.',
        'Files here belong to this chat only. Deleting the chat deletes them. Uploads land in the folder you are currently looking at.',
    ) : _buildTabDesc(
        'Your agent\'s working directory — browse, upload, and edit files.',
        'Files live at data/workspace/ and are accessible to agent tools. Navigate directories with the tree, view file contents inline, or open the editor to modify them directly. Uploads land in the folder you are currently looking at.',
    ));

    // Search bar
    const searchInput = el('input', {
        class: 'fp-search-input', type: 'text',
        placeholder: 'Search files\u2026', value: _wsSearchQuery,
    });
    searchInput.addEventListener('input', () => {
        _wsSearchQuery = searchInput.value.trim();
        if (_wsSearchTimer) clearTimeout(_wsSearchTimer);
        _wsSearchTimer = setTimeout(() => {
            if (_wsSearchQuery) {
                loadWorkspace({ query: _wsSearchQuery });
            } else {
                loadWorkspace({ path: _wsCurrentPath });
            }
        }, 300);
    });
    container.appendChild(el('div', { class: 'fp-search-bar' }, [searchInput]));

    // Breadcrumb path bar (only in directory mode, not search)
    if (!_wsSearchQuery) {
        const breadcrumb = _buildBreadcrumb();
        container.appendChild(breadcrumb);
    }

    if (_wsUploads.length) {
        // Its own container, not a second .fp-tree: .fp-tree is flex:1, so a
        // one-row upload list stretched to fill the panel and pushed the
        // actual listing to the bottom of it.
        const upEl = el('div', { class: 'fp-uploads' });
        _renderUploadRows(upEl);
        container.appendChild(upEl);
    }

    if (_wsEntries.length === 0) {
        container.appendChild(_wsSearchQuery
            ? _emptyState(
                `No file under this workspace matches "${_wsSearchQuery}".`,
                { label: 'Clear the search', onClick: () => { _wsSearchQuery = ''; loadWorkspace({ path: _wsCurrentPath }); } },
            )
            : _emptyState(
                _wsCurrentPath
                    ? `${_wsCurrentPath}/ is empty — upload a file here, or ask the agent to write one into it.`
                    : 'The workspace is empty — upload a file, or ask the agent to write one.',
                { label: 'Upload a file', onClick: triggerUpload },
            ));
        return;
    }

    _wsSelBar = _buildSelectionBar();
    container.appendChild(_wsSelBar.root);
    container.appendChild(_buildColumnHeaders());

    // Render entries
    const treeEl = el('div', { class: `fp-tree${grid ? ' fp-grid' : ''}` });
    _renderEntries(treeEl, _sortedWsEntries(_wsEntries, _state.wsSortBy));
    container.appendChild(treeEl);
    _syncSelection();

    // Restore focus to search input if search is active
    if (_wsSearchQuery) {
        requestAnimationFrame(() => {
            searchInput.focus();
            searchInput.setSelectionRange(searchInput.value.length, searchInput.value.length);
        });
    }
}

// One row per file in flight. It becomes the real file (row removed, listing
// refreshed) or an error row that stays until dismissed. (F1/S8)
function _renderUploadRows(parent) {
    for (const up of _wsUploads) {
        const isErr = up.state === 'error';
        const row = el('div', { class: `fp-tree-item fp-upload-row${isErr ? ' error' : ''}` }, [
            el('span', { class: 'fp-tree-icon' }, [icon(isErr ? 'warning' : 'arrow-up', { size: 12 })]),
            el('span', { class: 'fp-tree-name' }, [text(up.name)]),
            el('span', { class: 'fp-tree-count' }),
            // The reason lives in a column sized for "12.4K", so it truncates
            // to nonsense ("Faile"). Keep it readable and put the whole thing
            // in the title; the toast carries it in full too.
            el('span', {
                class: 'fp-tree-meta fp-upload-detail',
                title: isErr ? up.detail : 'Uploading\u2026',
            }, [text(isErr ? up.detail : 'uploading\u2026')]),
            el('span', { class: 'fp-tree-date' }),
        ]);
        if (isErr) {
            const dismiss = el('button', {
                class: 'fp-tree-action',
                title: 'Dismiss',
                'aria-label': `Dismiss the upload error for ${up.name}`,
            }, [text('\u00d7')]);
            dismiss.addEventListener('click', () => {
                _wsUploads = _wsUploads.filter(u => u !== up);
                renderWorkspace();
            });
            row.appendChild(el('span', { class: 'fp-tree-actions' }, [dismiss]));
        }
        parent.appendChild(row);
    }
}

// Which way each column sorts when it is the active one. Icons, not arrow
// glyphs: ↑/↓ sit on a different baseline from the label in DM Mono.
const _WS_SORT_INDICATOR = { name: 'arrow-up', size: 'arrow-down', date: 'arrow-down' };

function _buildColumnHeaders() {
    const sortBy = _state.wsSortBy;

    function makeCol(label, key, colClass) {
        const isActive = key && sortBy === key;
        const classes = ['fp-col-h', colClass, key ? 'sortable' : '', isActive ? 'active' : ''].filter(Boolean).join(' ');
        const kids = [text(label)];
        if (isActive) kids.push(icon(_WS_SORT_INDICATOR[key] || 'arrow-up', { size: 10 }));
        const span = el('span', { class: classes }, kids);
        if (key) {
            _makeActivatable(span, `Sort by ${label.toLowerCase()}`, () => {
                _state.wsSortBy = key;
                saveState();
                renderWorkspace();
            });
            span.setAttribute('aria-pressed', String(!!isActive));
        }
        return span;
    }

    // The header mirrors a row cell for cell, spacers included: the
    // checkbox a row grows while selecting, and the touch-only ⋯ button at
    // its end. Without them Size and Modified sat a button's width away from
    // their numbers. file-panel.css shows and hides the spacers with the rows.
    return el('div', { class: 'fp-col-headers' }, [
        el('span', { class: 'fp-col-h col-h-check', 'aria-hidden': 'true' }),
        el('span', { class: 'fp-col-h col-h-icon' }),
        makeCol('Name', 'name', 'col-h-name'),
        el('span', { class: 'fp-col-h col-h-count' }),
        makeCol('Size', 'size', 'col-h-meta'),
        makeCol('Modified', 'date', 'col-h-date'),
        ...(isTouch() ? [el('span', { class: 'fp-col-h col-h-menu', 'aria-hidden': 'true' })] : []),
    ]);
}

function _buildBreadcrumb() {
    const parts = _wsCurrentPath ? _wsCurrentPath.split('/') : [];
    const bar = el('div', { class: 'fp-breadcrumb' });

    // Root link
    const rootLink = el('span', { class: `fp-breadcrumb-part${parts.length === 0 ? ' active' : ''}` }, [icon('home', { size: 12, label: 'Workspace root' })]);
    if (parts.length > 0) {
        rootLink.style.cursor = 'pointer';
        _makeActivatable(rootLink, 'Go to the workspace root', () => loadWorkspace({ path: '' }));
    } else {
        rootLink.setAttribute('aria-label', 'Workspace root');
    }
    bar.appendChild(rootLink);

    // Path segments
    for (let i = 0; i < parts.length; i++) {
        bar.appendChild(el('span', { class: 'fp-breadcrumb-sep' }, [text(' / ')]));
        const isLast = i === parts.length - 1;
        const segPath = parts.slice(0, i + 1).join('/');
        const seg = el('span', { class: `fp-breadcrumb-part${isLast ? ' active' : ''}` }, [text(parts[i])]);
        if (!isLast) {
            seg.style.cursor = 'pointer';
            _makeActivatable(seg, `Go to ${segPath}`, () => loadWorkspace({ path: segPath }));
        }
        bar.appendChild(seg);
    }
    return bar;
}

function _sortedWsEntries(entries, sortBy) {
    const all = entries.slice();
    if (sortBy === 'date') {
        // Sort all entries (dirs + files) by modified date, newest first.
        all.sort((a, b) => (b.modified || 0) - (a.modified || 0));
    } else if (sortBy === 'size') {
        // Sort all entries by size, largest first.
        all.sort((a, b) => (b.size || 0) - (a.size || 0));
    } else {
        // Name: dirs first (alpha), then files (alpha) — standard file-explorer behavior.
        const dirs  = all.filter(e => e.type === 'dir').sort((a, b) => a.name.localeCompare(b.name));
        const files = all.filter(e => e.type !== 'dir').sort((a, b) => a.name.localeCompare(b.name));
        return [...dirs, ...files];
    }
    return all;
}

/** Save a workspace file. Shared by the viewer's button and the row sheet.
 *  A desktop gets the plain download; a phone, tablet or installed app the
 *  share sheet (page-viewer.js fileSaver). */
function downloadWorkspaceFile(path, name, sid = _scopeSid) {
    return _saverFor(path, name, sid).save();
}

// One saver per open file, so the bytes the viewer pre-fetched for the share
// sheet are the ones the tap uses, across the viewer's re-renders.

function _saverFor(path, name, sid = _scopeSid) {
    const key = `${sid || ''}\n${path}`;
    if (!_saver || _saver.key !== key) {
        _saver = { key, saver: fileSaver(_wsFileUrl(path, sid), name || path.split('/').pop()) };
    }
    return _saver.saver;
}

/**
 * The overflow control on a workspace row (E6).
 *
 * On the desktop a row's only action is a delete × that hover reveals; on
 * touch that × is hidden outright (there is no hover) and the swipe was the
 * ONLY way to act on a row — a gesture with nothing on screen to suggest it
 * exists. This is the discoverable half: the swipe stays as the accelerator
 * for people who know it. Every item dispatches to the handler the desktop
 * already uses.
 */
function _rowMenuButton(entry, type) {
    const isDir = type === 'dir';
    const btn = el('button', {
        class: 'fp-row-menu',
        type: 'button',
        title: 'Actions',
        'aria-label': `Actions for ${isDir ? 'the folder ' : ''}${entry.name}`,
        'aria-haspopup': 'dialog',
    }, [icon('more', { size: 18 })]);

    btn.addEventListener('click', async (e) => {
        // The row itself is a role=button that opens the entry.
        e.stopPropagation();
        if (_wsSelectMode) return;   // hidden while selecting; a stray tap does nothing
        const items = [{ id: 'open', label: isDir ? 'Open folder' : 'Open', icon: 'folder' }];
        if (!isDir) items.push({ id: 'download', label: 'Download', icon: 'download' });
        items.push({ id: 'select', label: 'Select', icon: 'check' });
        items.push({ id: 'delete', label: 'Delete', icon: 'trash', danger: true });

        switch (await actionSheet({ title: entry.name, items })) {
            case 'open':
                if (isDir) {
                    _wsSearchQuery = '';
                    loadWorkspace({ path: entry.path });
                } else {
                    viewFile(entry.path, 'workspace');
                }
                break;
            case 'download':
                downloadWorkspaceFile(entry.path, entry.name);
                break;
            case 'select': {
                _wsSelectMode = true;
                const next = new Set(_wsSelected);
                next.add(entry.path);
                _setSelection(next, entry.path);
                break;
            }
            case 'delete':
                deleteEntry(entry.path, type);
                break;
            default:
                break;   // cancel, Escape, backdrop
        }
    });
    return btn;
}

// ---------------------------------------------------------------------------
// Workspace multi-select
// ---------------------------------------------------------------------------
//
// Ctrl/Cmd+click toggles a row, Shift+click selects the range from the last
// one, a drag from the empty space draws a box (mouse only), Ctrl+A selects
// the whole listing, Space toggles the focused row (Enter still opens it) and
// Escape clears. On touch a long press, the "Select" button or the row menu
// turns on checkbox mode, where a tap toggles and swipe/⋯ are off. The bar
// that appears acts on the selection: zip download, move, archive, delete.
// The selection belongs to one listing: a different folder, search or scope
// clears it, and a reload of the same one keeps what still exists.

let _wsSelected = new Set();   // selected workspace paths
let _wsAnchor = null;          // the row a Shift range starts from
let _wsSelectMode = false;     // checkbox mode: a plain click/tap toggles
let _wsSuppressClick = false;  // the click that ends a long press
let _wsListingKey = '';        // which listing the selection belongs to
let _wsRowEls = new Map();     // path -> row element, current render
let _wsVisibleOrder = [];      // selectable paths, in the order shown
let _wsTreeEl = null;
let _wsSelBar = null;          // { root, count, buttons } of the current render
let _wsSelectBtn = null;
const LONG_PRESS_MS = 500;

/**
 * The selection after a click on `path`. Pure, so the rules are testable.
 * toggle (Ctrl/Cmd, or checkbox mode) flips one row and moves the anchor;
 * range (Shift) selects anchor..path in display order, added to the current
 * selection only when toggle is held too.
 */
function _selectionAfterClick(selected, anchor, order, path, { toggle = false, range = false } = {}) {
    const next = new Set(selected);
    const a = anchor === null ? -1 : order.indexOf(anchor);
    const b = order.indexOf(path);
    if (range && a >= 0 && b >= 0) {
        if (!toggle) next.clear();
        for (let i = Math.min(a, b); i <= Math.max(a, b); i++) next.add(order[i]);
        return { selected: next, anchor };
    }
    if (next.has(path)) next.delete(path);
    else next.add(path);
    return { selected: next, anchor: path };
}

/** Keep the selection for a reload of the same listing, drop it otherwise. */
function _selectionForListing(selected, prevKey, key, entries) {
    if (prevKey !== key) return new Set();
    const present = new Set(entries.map(e => e.path));
    return new Set([...selected].filter(p => present.has(p)));
}

/** The one confirm's body: up to five names, then "and N more". */
function _bulkDeleteBody(paths) {
    const names = paths.map(p => p.split('/').pop() || p);
    const more = names.length > 5 ? ` and ${names.length - 5} more` : '';
    return [
        `${names.slice(0, 5).join(', ')}${more}.`,
        'A folder goes with everything inside it. Workspace files have no trash — this cannot be undone.',
    ];
}

function _selectedPaths() {
    return _wsVisibleOrder.filter(p => _wsSelected.has(p));
}

function _setSelection(next, anchor = _wsAnchor, { speak = true } = {}) {
    _wsSelected = next;
    _wsAnchor = anchor;
    _syncSelection();
    if (speak) announce(next.size ? `${next.size} selected` : 'Selection cleared');
}

function _clearSelection({ speak = true } = {}) {
    const had = _wsSelected.size > 0 || _wsSelectMode;
    _wsSelectMode = false;
    _setSelection(new Set(), null, { speak: speak && had });
}

function _selectAll() {
    _setSelection(new Set(_wsVisibleOrder), _wsVisibleOrder[0] ?? null);
}

/** Paint the selection onto the rows and the bar, in place: no re-render,
 *  so focus and scroll stay where they are. */
function _syncSelection() {
    for (const [path, row] of _wsRowEls) {
        const on = _wsSelected.has(path);
        row.classList.toggle('selected', on);
        row.setAttribute('aria-selected', String(on));
    }
    _wsTreeEl?.classList.toggle('selecting', _wsSelectMode || _wsSelected.size > 0);
    _wsTreeEl?.classList.toggle('select-mode', _wsSelectMode);
    _wsSelectBtn?.setAttribute('aria-pressed', String(_wsSelectMode));
    _renderSelectionBar();
}

function _toggleSelectMode() {
    if (_wsSelectMode) { _clearSelection(); return; }
    _wsSelectMode = true;
    _syncSelection();
    announce(isTouch() ? 'Selecting: tap files to select them' : 'Selecting: click files to select them');
}

/** A click (or Enter/Space) on a row: select, or open. */
function _onRowActivate(e, entry, open) {
    if (_wsSuppressClick) { _wsSuppressClick = false; return; }
    const key = e && e.type === 'keydown';
    const toggle = !key && !!(e && (e.ctrlKey || e.metaKey));
    const range = !key && !!(e && e.shiftKey);
    // The checkbox is a toggle, never "open". And once anything is selected,
    // a plain click adds or removes a row instead of throwing the selection
    // away (double-click or Enter still opens).
    const onBox = !key && !!e?.target?.closest?.('.fp-check');
    const selecting = _wsSelectMode || _wsSelected.size > 0;
    if (!key && (toggle || range || onBox || selecting)) {
        const r = _selectionAfterClick(_wsSelected, _wsAnchor, _wsVisibleOrder, entry.path,
            { toggle: toggle || onBox || selecting, range });
        _setSelection(r.selected, r.anchor);
        return;
    }
    if (_wsSelected.size) _clearSelection({ speak: false });
    open();
}

/** Space on a focused row toggles it; Shift+Space extends from the anchor. */
function _onRowSpace(e, entry) {
    const r = _selectionAfterClick(_wsSelected, _wsAnchor, _wsVisibleOrder, entry.path,
        { toggle: true, range: !!e.shiftKey });
    _setSelection(r.selected, r.anchor);
}

/** Escape clears the selection, unless a dialog above owns the key. */
function _onSelectionKey(e) {
    const tag = (e.target?.tagName || '').toLowerCase();
    if (e.key === 'Escape') {
        if (overlayDepth() > 0 || (!_wsSelected.size && !_wsSelectMode)) return;
        e.preventDefault();
        e.stopPropagation();
        _clearSelection();
        _wsTreeEl?.focus();
        return;
    }
    if ((e.key === 'a' || e.key === 'A') && (e.ctrlKey || e.metaKey) && !e.altKey) {
        if (tag === 'input' || tag === 'textarea' || e.target?.isContentEditable) return;
        e.preventDefault();
        _selectAll();
    }
}

/** Touch: hold a row for half a second to start selecting with it. */
function _attachLongPress(item, entry) {
    let timer = null, x = 0, y = 0, held = false;
    const cancel = () => { if (timer) { clearTimeout(timer); timer = null; } };
    const lift = () => {
        cancel();
        if (!held) return;
        held = false;
        setTimeout(() => { _wsSuppressClick = false; }, 400);
    };
    item.addEventListener('touchstart', (e) => {
        if (e.touches.length !== 1) return;
        x = e.touches[0].clientX;
        y = e.touches[0].clientY;
        cancel();
        timer = setTimeout(() => {
            timer = null;
            _wsSelectMode = true;
            const next = new Set(_wsSelected);
            next.add(entry.path);
            _setSelection(next, entry.path);
            // The click that follows the lift must not toggle it straight
            // back, however long the finger stays down: cleared after the lift.
            _wsSuppressClick = true;
            held = true;
            navigator.vibrate?.(10);
        }, LONG_PRESS_MS);
    }, { passive: true });
    item.addEventListener('touchmove', (e) => {
        const t = e.touches[0];
        if (Math.abs(t.clientX - x) > 10 || Math.abs(t.clientY - y) > 10) cancel();
    }, { passive: true });
    item.addEventListener('touchend', lift, { passive: true });
    item.addEventListener('touchcancel', lift, { passive: true });
    // The long press is ours, not the browser's link/image menu.
    item.addEventListener('contextmenu', (e) => { if (isTouch()) e.preventDefault(); });
}

/** Mouse only: drag a box from the empty part of the listing. */
function _attachMarquee(tree) {
    tree.addEventListener('pointerdown', (e) => {
        if (e.pointerType !== 'mouse' || e.button !== 0) return;
        if (e.target.closest?.('.fp-tree-item')) return;
        e.preventDefault();   // no text selection while drawing the box
        const additive = e.ctrlKey || e.metaKey || e.shiftKey;
        const base = additive ? new Set(_wsSelected) : new Set();
        const x0 = e.clientX, y0 = e.clientY;
        let box = null;
        const move = (ev) => {
            const x1 = ev.clientX, y1 = ev.clientY;
            if (!box && Math.abs(x1 - x0) < 4 && Math.abs(y1 - y0) < 4) return;
            const host = tree.getBoundingClientRect();
            const l = Math.min(x0, x1), r = Math.max(x0, x1), t = Math.min(y0, y1), b = Math.max(y0, y1);
            if (!box) {
                box = el('div', { class: 'fp-marquee', 'aria-hidden': 'true' });
                tree.appendChild(box);
            }
            Object.assign(box.style, {
                left: `${l - host.left + tree.scrollLeft}px`, top: `${t - host.top + tree.scrollTop}px`,
                width: `${r - l}px`, height: `${b - t}px`,
            });
            const next = new Set(base);
            for (const [path, row] of _wsRowEls) {
                const rr = row.getBoundingClientRect();
                if (rr.left < r && rr.right > l && rr.top < b && rr.bottom > t) next.add(path);
            }
            _setSelection(next, _wsAnchor, { speak: false });
        };
        const up = () => {
            tree.removeEventListener('pointermove', move);
            tree.removeEventListener('pointerup', up);
            tree.removeEventListener('pointercancel', up);
            if (box) {
                box.remove();
                announce(_wsSelected.size ? `${_wsSelected.size} selected` : 'Nothing selected');
            } else if (!additive && _wsSelected.size && !_wsSelectMode) {
                _clearSelection();   // a plain click on empty space
            }
        };
        tree.setPointerCapture?.(e.pointerId);
        tree.addEventListener('pointermove', move);
        tree.addEventListener('pointerup', up);
        tree.addEventListener('pointercancel', up);
    });
}

function _buildSelectionBar() {
    const count = el('span', { class: 'fp-selbar-count' });
    const make = (id, label, iconName, onClick, extra = {}) => {
        const b = el('button', {
            class: `fp-selbar-btn${extra.danger ? ' danger' : ''}`,
            type: 'button',
            title: label,
            'aria-label': label,
            'data-act': id,
        }, [icon(iconName, { size: 14 }), el('span', { class: 'fp-selbar-label' }, [text(extra.short || label)])]);
        b.addEventListener('click', onClick);
        return b;
    };
    const buttons = {
        all: make('all', 'Select all', 'check', _selectAll, { short: 'All' }),
        zip: make('zip', 'Download the selection as a .zip', 'download', () => _bulkDownload(_selectedPaths()), { short: 'Zip' }),
        move: make('move', 'Move the selection to a folder', 'move', () => _bulkMove(_selectedPaths()), { short: 'Move' }),
        archive: make('archive', 'Pack the selection into a .zip in this folder', 'archive', () => _bulkArchive(_selectedPaths()), { short: 'Archive' }),
        delete: make('delete', 'Delete the selection', 'trash', () => _bulkDelete(_selectedPaths()), { short: 'Delete', danger: true }),
        clear: make('clear', 'Clear the selection', 'x', () => _clearSelection(), { short: 'Done' }),
    };
    const root = el('div', {
        class: 'fp-selbar', role: 'toolbar', 'aria-label': 'Selected files',
    }, [count, el('span', { class: 'fp-selbar-actions' }, Object.values(buttons))]);
    root.addEventListener('keydown', _onSelectionKey);
    root.hidden = true;
    return { root, count, buttons };
}

function _renderSelectionBar() {
    if (!_wsSelBar) return;
    const n = _wsSelected.size;
    _wsSelBar.root.hidden = !(n || _wsSelectMode);
    _wsSelBar.count.textContent = n ? `${n} selected` : (isTouch() ? 'Tap files to select' : 'Click files to select');
    for (const id of ['zip', 'move', 'archive', 'delete']) _wsSelBar.buttons[id].disabled = n === 0;
    _wsSelBar.buttons.all.disabled = n > 0 && n === _wsVisibleOrder.length;
}

function _scopeBody(body) {
    if (_scopeSid) body.session_id = _scopeSid;
    return body;
}

/** Zip the selection on the server, then let the browser fetch it like any
 *  download: nothing is buffered in the page, and the link is single-use. */
async function _bulkDownload(paths) {
    if (!paths.length) return;
    notify('info', `Packing ${paths.length} item${paths.length !== 1 ? 's' : ''}…`, { ttl: 3000 });
    try {
        const res = await post('/api/workspace/zip', _scopeBody({ paths }));
        announce(`Downloading ${res.name}`);
        // A phone or the installed app: the share sheet ("Save to Files"),
        // behind a Save tap. Navigating the app to the link is a dead end in
        // the installed app.
        if (prefersShareSheet()) await saveFromUrl(res.url, res.name);
        else window.location.assign(res.url);
    } catch (e) {
        notify('error', `Could not make the zip: ${e.message || e}`);
    }
}

async function _bulkDelete(paths) {
    if (!paths.length) return false;
    const go = await confirmDanger({
        title: `Delete ${paths.length} item${paths.length !== 1 ? 's' : ''}?`,
        body: _bulkDeleteBody(paths),
        verb: 'Delete',
        cancelLabel: 'Keep',
    });
    if (!go) return false;
    const scope = _scopeQuery();
    const failed = [];
    for (const path of paths) {
        try {
            await del(`/workspace/${path.split('/').map(encodeURIComponent).join('/')}${scope ? `?${scope}` : ''}`);
            _closeViewerFor(path);
        } catch (e) {
            failed.push(`${path}: ${e.message || e}`);
        }
    }
    const done = paths.length - failed.length;
    if (failed.length) {
        notify('error', `Deleted ${done} of ${paths.length}. Not deleted — ${failed.slice(0, 3).join('; ')}${failed.length > 3 ? '…' : ''}`);
    } else {
        announce(`Deleted ${done} item${done !== 1 ? 's' : ''}`);
    }
    _clearSelection({ speak: false });
    await loadWorkspace({ path: _wsCurrentPath });
    return true;
}

/** A folder inside the workspace, typed by hand: '' is the root. Null when
 *  it is not a plain relative path. The server checks it again. */
function _cleanFolderPath(raw) {
    const parts = String(raw ?? '').trim().replace(/\\/g, '/').split('/').filter(p => p && p !== '.');
    if (parts.some(p => p === '..')) return null;
    return parts.join('/');
}

async function _pickFolder(paths) {
    const rootLabel = _scopeSid ? 'This chat’s folder' : 'Workspace root';
    const chosen = new Set(paths);
    const items = [];
    if (_wsCurrentPath) items.push({ id: '\u0000', label: rootLabel, icon: 'home' });
    if (_wsParent) items.push({ id: _wsParent, label: `Up: ${_wsParent}`, icon: 'arrow-up' });
    for (const e of _sortedWsEntries(_wsEntries, 'name')) {
        if (e.type === 'dir' && !chosen.has(e.path)) items.push({ id: e.path, label: e.name, icon: 'folder' });
    }
    items.push({ id: '\u0001', label: 'Type a folder path…', icon: 'edit' });
    const pick = await actionSheet({ title: 'Move to which folder?', items });
    if (pick === null || pick === undefined) return null;
    if (pick === '\u0000') return '';
    if (pick !== '\u0001') return pick;
    const typed = await promptText({
        title: 'Move to which folder?',
        label: `A path inside ${_scopeSid ? 'this chat’s folder' : 'the workspace'}. Leave it empty for the top.`,
        value: _wsCurrentPath,
        placeholder: 'folder/subfolder',
        verb: 'Move',
        allowEmpty: true,
        validate: (v) => (_cleanFolderPath(v) === null ? 'That folder is outside the workspace.' : ''),
    });
    if (typed === null) return null;
    return _cleanFolderPath(typed);
}

async function _bulkMove(paths) {
    if (!paths.length) return;
    const dest = await _pickFolder(paths);
    if (dest === null) return;
    try {
        const res = await post('/api/workspace/move', _scopeBody({ paths, dest_dir: dest }));
        const moved = res.moved || [];
        const conflicts = res.conflicts || [];
        for (const m of moved) _closeViewerFor(m.from);
        const where = dest || (_scopeSid ? 'this chat’s folder' : 'the workspace root');
        if (conflicts.length) {
            notify(moved.length ? 'warning' : 'error',
                `Moved ${moved.length} of ${paths.length} to ${where}. Left in place — `
                + conflicts.slice(0, 3).map(c => `${c.path.split('/').pop()}: ${c.reason}`).join('; ')
                + (conflicts.length > 3 ? '…' : ''));
        } else {
            notify('success', `Moved ${moved.length} item${moved.length !== 1 ? 's' : ''} to ${where}.`);
        }
    } catch (e) {
        notify('error', `Could not move: ${e.message || e}`);
        return;
    }
    _clearSelection({ speak: false });
    await loadWorkspace({ path: _wsCurrentPath });
}

async function _bulkArchive(paths) {
    if (!paths.length) return;
    const first = paths[0].split('/').pop() || 'archive';
    const base = paths.length === 1 ? first.replace(/\.[^.]+$/, '') || first
        : (_wsCurrentPath.split('/').pop() || 'archive');
    const typed = await promptText({
        title: 'Archive as a .zip',
        label: 'Name of the .zip to save in this folder',
        value: `${base}.zip`,
        verb: 'Archive',
        selectUntil: '.zip',
        validate: (v) => (/[\\/]/.test(v) ? 'A name only, with no folder in it.' : ''),
    });
    if (typed === null) return;
    const name = typed.trim();
    if (!name) return;
    try {
        const res = await post('/api/workspace/archive', _scopeBody({
            paths, dest_dir: _wsCurrentPath, name, unique: true,
        }));
        notify('success', `Saved ${res.name} (${res.files} file${res.files !== 1 ? 's' : ''}).`);
    } catch (e) {
        notify('error', `Could not make the archive: ${e.message || e}`);
        return;
    }
    _clearSelection({ speak: false });
    await loadWorkspace({ path: _wsCurrentPath });
}

/** One row or tile. Folders open, files view; both take part in selection. */
function _buildEntryItem(entry, grid) {
    const isDir = entry.type === 'dir';
    const displayName = !isDir && _wsSearchQuery ? entry.path : entry.name;
    const isActive = !isDir && _state.currentFile?.path === entry.path;
    const count = isDir ? `${entry.children} item${entry.children !== 1 ? 's' : ''}` : '';
    const size = isDir ? (entry.size > 0 ? formatSize(entry.size) : '') : formatSize(entry.size);
    const item = el('div', { class: `fp-tree-item ${isDir ? 'dir' : 'file'}${isActive ? ' active' : ''}` }, [
        el('span', { class: 'fp-check', 'aria-hidden': 'true' }, [icon('check', { size: 12 })]),
        _entryIcon(entry, grid),
        el('span', { class: 'fp-tree-name' }, [text(displayName)]),
        el('span', { class: 'fp-tree-count' }, count ? [text(count)] : []),
        el('span', { class: 'fp-tree-meta' }, [text(size)]),
        el('span', { class: 'fp-tree-date' }, [text(formatDate(entry.modified))]),
    ]);
    const delBtn = el('button', {
        class: 'fp-tree-action danger',
        title: 'Delete',
        'aria-label': isDir ? `Delete the folder ${entry.name}` : `Delete ${entry.name}`,
    }, [text('×')]);
    delBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (isDir) deleteEntry(entry.path, 'dir');
        else deleteEntry(entry.path);
    });
    item.appendChild(el('span', { class: 'fp-tree-actions' }, [delBtn]));
    if (isTouch()) item.appendChild(_rowMenuButton(entry, isDir ? 'dir' : 'file'));

    const open = isDir
        ? () => { _wsSearchQuery = ''; loadWorkspace({ path: entry.path }); }
        : () => viewFile(entry.path, 'workspace');
    _makeActivatable(item, isDir ? `Open the folder ${entry.name}` : `Open ${displayName}`,
        (e) => _onRowActivate(e, entry, open), { onSpace: (e) => _onRowSpace(e, entry) });
    // While selecting, a plain click toggles, so a double-click is how a
    // file opens. Its two clicks toggled the row twice: no net change.
    item.addEventListener('dblclick', (e) => {
        if (e.ctrlKey || e.metaKey || e.shiftKey || e.target?.closest?.('.fp-check')) return;
        if (!(_wsSelectMode || _wsSelected.size > 0)) return;
        open();
    });
    item.setAttribute('role', 'option');
    item.setAttribute('aria-selected', String(_wsSelected.has(entry.path)));
    _wsRowEls.set(entry.path, item);
    _wsVisibleOrder.push(entry.path);

    const wrap = el('div', { class: 'fp-tree-item-wrap' }, [
        el('div', { class: 'fp-swipe-delete-bg' }, [text('Delete')]),
        item,
    ]);
    if (isTouch()) {
        if (!grid) _attachSwipeDelete(item, entry.path, isDir ? 'dir' : 'file');
        _attachLongPress(item, entry);
    }
    return wrap;
}

function _renderEntries(parent, entries) {
    const grid = _state.wsView === 'grid';
    _wsRowEls = new Map();
    _wsVisibleOrder = [];
    _wsTreeEl = parent;
    parent.setAttribute('role', 'listbox');
    parent.setAttribute('aria-multiselectable', 'true');
    parent.setAttribute('aria-label', _wsSearchQuery ? 'Matching files' : 'Files in this folder');
    parent.addEventListener('keydown', _onSelectionKey);
    _attachMarquee(parent);

    // "Go up" entry when not at root and not searching
    if (!_wsSearchQuery && _wsParent !== null) {
        const upItem = el('div', { class: 'fp-tree-item dir fp-tree-up' }, [
            el('span', { class: 'fp-tree-icon' }, [icon('arrow-left', { size: 12 })]),
            el('span', { class: 'fp-tree-name' }, [text('..')]),
        ]);
        _makeActivatable(upItem, 'Go up one folder', () => loadWorkspace({ path: _wsParent }));
        upItem.setAttribute('role', 'option');
        parent.appendChild(upItem);
    }

    for (const entry of entries) parent.appendChild(_buildEntryItem(entry, grid));
}

// ---------------------------------------------------------------------------
// Viewer
// ---------------------------------------------------------------------------

// ── preview ownership (S21) ────────────────────────────────────────────────
//
// A blob: URL is an allocation on the DOCUMENT, not on the <img> that uses it.
// Dropping the element, or the string, or the whole viewer frees nothing: the
// image data stays resident for the life of the tab until someone calls
// revokeObjectURL on that exact string. Revocation used to hang off the Back
// button alone, so every other way of leaving a preview — a tab change, the
// next file, deleting the file, closing the panel — pinned another copy. Fifty
// screenshots in a working session is ~100MB the tab never gives back.
//
// The contract is a single owner. Exactly one preview URL is owned at a time,
// `_previewUrl` is it, and the invariant is that it is non-null only while
// `_state.currentFile` is the image it belongs to. Everything that installs a
// preview goes through _installPreview (which revokes the outgoing one), and
// everything that stops showing one goes through _disposePreview.
//
// Loads are generational because viewFile awaits. Each load claims a
// generation on entry; anything that installs or retires a preview moves the
// generation on, so a response that lands into a newer one revokes the blob it
// just created instead of installing it over the newer view. That is not only
// a leak fix: without it, two clicks whose fetches resolve out of order leave
// the viewer showing the file the user navigated AWAY from — for text as well
// as images. It is the same guard _wsSeq already applies to directory
// listings, which is where the shape is borrowed from.
let _previewUrl = null;   // the one object URL this panel owns, or null
let _previewSeq = 0;      // ownership generation for preview loads
let _saver = null;        // { key, saver }: the open file's pre-fetched copy for Download

// Which folder previews are read from: an incognito session's own (its id),
// or the shared workspace (null). Set by setWorkspaceScope.
let _scopeSid = null;

/** `session_id=<id>` for an incognito folder, or '' for the shared workspace. */
function _scopeQuery(sid = _scopeSid) {
    return sid ? `session_id=${encodeURIComponent(sid)}` : '';
}

/** The URL a workspace file is served from, in the given folder. */
function _wsFileUrl(path, sid = _scopeSid) {
    const q = _scopeQuery(sid);
    return `/workspace/${path}${q ? `?${q}` : ''}`;
}

/** The folder an open file came from. A file with unsaved edits keeps its
 *  own folder when the session changes under it. */
function _fileScope(file) {
    return file && 'scope' in file ? file.scope : _scopeSid;
}


function _releasePreviewUrl() {
    if (!_previewUrl) return;
    URL.revokeObjectURL(_previewUrl);
    _previewUrl = null;
}

/** Claim the generation for a load that is about to start. */
function _startPreviewLoad() { return ++_previewSeq; }

/** True once anything else has taken the viewer over from generation `gen`. */
function _previewSuperseded(gen) { return gen !== _previewSeq; }

/**
 * Make `file` the preview on screen, revoking whatever URL the outgoing one
 * owned. `url` is the object URL the new file owns (images only), or null —
 * a video/audio/binary preview references /workspace/<path> directly and owns
 * nothing.
 */
function _installPreview(file, url = null) {
    _releasePreviewUrl();
    _previewUrl = url;
    _state.currentFile = file;
    _state.viewMode = 'viewer';
    _state.dirty = false;
}

/**
 * Retire the current preview and invalidate every load still in flight. A
 * revoked blob cannot be rendered again, so the file it backed goes with it —
 * leaving `currentFile` behind would show a broken image on the next paint.
 * Only the URL this preview owns is revoked, never a replacement's. Safe to
 * call with no preview open, which is why every leave-the-viewer path can call
 * it unconditionally.
 */
function _disposePreview() {
    // Leaving the viewer also drops the saver's pre-fetched copy (up to 50 MB).
    _saver = null;
    if (_previewUrl) {
        _releasePreviewUrl();
        if (_state.currentFile?.type === 'image') {
            _state.currentFile = null;
            _state.viewMode = 'tree';
        }
    }
    return ++_previewSeq;
}

/** Back out of the viewer to the tree. All four Back buttons come through here. */
function _backToTree(rerender) {
    _disposePreview();
    _state.viewMode = 'tree';
    _state.currentFile = null;
    rerender();
}

/**
 * A file that no longer exists must not stay on screen, and if it was an image
 * preview its blob has to go with it. `path` matches the open file itself or
 * any directory above it.
 */
function _closeViewerFor(path) {
    const open = _state.currentFile?.path;
    if (open !== path && !open?.startsWith(path + '/')) return false;
    _disposePreview();
    _state.currentFile = null;
    _state.viewMode = 'tree';
    return true;
}

/**
 * Some browsers cannot decode some videos (an iPhone HEVC clip in Chrome or
 * Firefox on Linux): the sound plays over a black picture, or the video fails
 * to load. When that happens, ask the server for an H.264 copy and play that.
 * The poll belongs to the preview that was on screen when it started. It stops
 * as soon as any other preview takes over or the player leaves the page.
 */
function _watchVideoFormat(video, file, viewer) {
    const gen = _previewSeq;
    let started = false;
    const scope = _scopeQuery(_fileScope(file));
    const q = `/api/workspace/video-preview?path=${encodeURIComponent(file.path)}${scope ? `&${scope}` : ''}`;
    const gone = () => _previewSuperseded(gen) || !video.isConnected;
    const fallback = () => {
        if (started || gone()) return;
        started = true;
        const line = el('div', { class: 'fp-binary-hint fp-video-status', role: 'status' }, [
            text('This browser cannot play this video’s format. Making a copy it can play…'),
        ]);
        viewer.appendChild(line);
        const poll = async () => {
            if (gone()) return;
            let res;
            try { res = await get(`${q}&probe=1`); } catch (e) { res = { status: 'failed', detail: e.message }; }
            if (gone()) return;
            if (res.status === 'ready') {
                video.src = q;   // a new src loads paused at the start
                line.remove();
            } else if (res.status === 'failed') {
                // The download button in the header still gets the original.
                line.textContent = `Could not make a playable copy: ${res.detail || 'unknown error'}`;
            } else {
                setTimeout(poll, 2000);
            }
        };
        poll();
    };
    video.addEventListener('loadedmetadata', () => {
        if (video.getAttribute('src') === file.content && video.videoWidth === 0) fallback();
    });
    video.addEventListener('error', () => {
        if (video.getAttribute('src') === file.content) fallback();
    });
}
// ── end preview ownership ──────────────────────────────────────────────────

async function viewFile(path, source = 'workspace') {
    const url = _wsFileUrl(path);
    // Claiming the generation here is what makes the SECOND click authoritative:
    // from this line on, whatever this call loads is the only thing allowed to
    // reach the viewer, and any earlier load is already obsolete.
    const gen = _startPreviewLoad();
    try {
        const name = path.split('/').pop();
        const fileUrl = url;

        // Media files — don't load into memory, just reference the URL
        if (isVideo(name)) {
            _installPreview({ path, content: fileUrl, source, type: 'video', name });
        } else if (isAudio(name)) {
            _installPreview({ path, content: fileUrl, source, type: 'audio', name });
        } else if (isBinary(name)) {
            _installPreview({ path, content: '', source, type: 'binary', name, fileUrl });
        } else {
            // Fetch the file — check size first via HEAD for non-image files
            const resp = await fetch(url, { headers: _authHdr() });
            if (!resp.ok) throw new Error(`${resp.status} ${resp.statusText}`);
            const size = parseInt(resp.headers.get('content-length') || '0', 10);

            if (isImage(name)) {
                if (size > MAX_IMAGE_SIZE) {
                    if (_previewSuperseded(gen)) return;
                    _installPreview({
                        path, content: '', source, type: 'too-large', name,
                        fileUrl, fileSize: size,
                    });
                } else {
                    const blob = await resp.blob();
                    // Chunked response with no content-length: the bytes are
                    // already here, but they must not become a blob URL.
                    if (blob.size > MAX_IMAGE_SIZE) {
                        if (_previewSuperseded(gen)) return;
                        _installPreview({
                            path, content: '', source, type: 'too-large', name,
                            fileUrl, fileSize: blob.size,
                        });
                    } else {
                        const blobUrl = URL.createObjectURL(blob);
                        // Overtaken while the bytes were arriving: revoke the URL
                        // we just made rather than installing a file the user has
                        // already navigated away from.
                        if (_previewSuperseded(gen)) { URL.revokeObjectURL(blobUrl); return; }
                        _installPreview({ path, content: blobUrl, source, type: 'image', name }, blobUrl);
                    }
                }
            } else if (size > MAX_TEXT_SIZE) {
                if (_previewSuperseded(gen)) return;
                _installPreview({
                    path, content: '', source, type: 'too-large', name,
                    fileUrl, fileSize: size,
                });
            } else {
                const content = await resp.text();
                const mtime = _mtimeOf(resp);
                if (_previewSuperseded(gen)) return;
                // Double-check: if the fetched text is huge (chunked response with no content-length)
                if (content.length > MAX_TEXT_SIZE) {
                    _installPreview({
                        path, content: content.slice(0, MAX_TEXT_SIZE),
                        source, type: 'text', name, truncated: true, mtime,
                    });
                } else {
                    _installPreview({ path, content, source, type: 'text', name, mtime });
                }
            }
        }
        renderCurrentTab();
    } catch (e) {
        // A load the user has already left must not pop an error over the file
        // they are actually looking at.
        if (_previewSuperseded(gen)) return;
        notify('error', `Could not open ${path}: ${e.message || e}`);
    }
}

function renderViewer(container) {
    const file = _state.currentFile;
    if (!file) return;

    // Toolbar
    const backBtn = el('button', {
        class: 'fp-toolbar-back', title: 'Back to tree', 'aria-label': 'Back to the file tree',
    }, [icon('arrow-left')]);
    backBtn.addEventListener('click', () => _backToTree(renderCurrentTab));

    const actions = el('div', { class: 'fp-toolbar-actions' });

    // Memory files open in the same editor as everything else now — they are
    // plain markdown, and "read-only" was a property of the API, not of the
    // file. (S9)
    if (file.type === 'text') {
        const editBtn = el('button', { class: 'fp-btn' }, [text('edit')]);
        editBtn.addEventListener('click', () => {
            _state.viewMode = 'editor';
            _state.originalContent = file.content;
            _state.dirty = false;
            renderCurrentTab();
        });
        actions.appendChild(editBtn);
    }

    // open/download address /workspace/<path>, which a memory file does not
    // have — a memory file lives in data/memories and is reached through the
    // memory API. Offering them here produced a 404 on click.
    const inWorkspace = file.source !== 'memory-file';

    // Open full screen inside the app — for browser-viewable file types. Not a
    // new tab: in an installed app that tab is the app's own web view, with no
    // way back. (page-viewer.js)
    if (inWorkspace && canOpenInBrowser(file.name)) {
        const openBtn = el('button', { class: 'fp-btn' }, [text('open')]);
        openBtn.addEventListener('click', () => {
            openPageViewer(_wsFileUrl(file.path, _fileScope(file)), { title: file.name });
        });
        actions.appendChild(openBtn);
    }

    if (inWorkspace) {
        const dlBtn = el('button', { class: 'fp-btn' }, [text('download')]);
        dlBtn.addEventListener('click', () => downloadWorkspaceFile(file.path, file.name, _fileScope(file)));
        actions.appendChild(dlBtn);
        // A small file already in hand is fetched for the share sheet now, so
        // the tap can open it without waiting on the network.
        if (file.type === 'image' || (file.type === 'text' && !file.truncated)) {
            _saverFor(file.path, file.name, _fileScope(file)).prime();
        }

        const delBtn = el('button', {
            class: 'fp-btn danger', title: `Delete ${file.name}`, 'aria-label': `Delete ${file.name}`,
        }, [text('delete')]);
        delBtn.addEventListener('click', () => {
            if (!guardDirty(() => delBtn.click())) return;
            deleteEntry(file.path, 'file', _fileScope(file));
        });
        actions.appendChild(delBtn);
    }

    const toolbar = el('div', { class: 'fp-toolbar' }, [
        backBtn,
        el('span', { class: 'fp-toolbar-path', title: file.path }, [text(file.path)]),
        actions,
    ]);
    container.appendChild(toolbar);

    // Content
    const viewer = el('div', { class: 'fp-viewer' });

    if (file.type === 'image') {
        const img = el('img', { src: file.content, alt: file.name });
        viewer.appendChild(img);
    } else if (file.type === 'video') {
        const video = el('video', { src: file.content, controls: '', style: 'max-width: 100%' });
        viewer.appendChild(video);
        _watchVideoFormat(video, file, viewer);
    } else if (file.type === 'audio') {
        const audio = el('audio', { src: file.content, controls: '', style: 'width: 100%' });
        viewer.appendChild(audio);
    } else if (file.type === 'binary') {
        viewer.appendChild(el('div', { class: 'fp-binary-info' }, [
            el('div', { class: 'fp-binary-icon' }, [text('\uD83D\uDCC4')]),
            el('div', {}, [text(`Binary file: ${file.name}`)]),
            el('div', { class: 'fp-binary-hint' }, [text('This file cannot be previewed.')]),
        ]));
    } else if (file.type === 'too-large') {
        viewer.appendChild(el('div', { class: 'fp-binary-info' }, [
            el('div', { class: 'fp-binary-icon' }, [text('\u26A0')]),
            el('div', {}, [text(`${file.name} (${formatSize(file.fileSize)})`)]),
            el('div', { class: 'fp-binary-hint' }, [text('File too large to preview in browser.')]),
        ]));
    } else if (isMarkdown(file.name)) {
        // Markdown with raw toggle
        let showRaw = false;
        const toggleBtn = el('button', { class: 'fp-btn fp-viewer-toggle', type: 'button' }, [text('raw')]);
        const contentWrap = el('div', { class: 'fp-viewer-md' });
        contentWrap.appendChild(renderMarkdown(file.content));

        toggleBtn.addEventListener('click', () => {
            showRaw = !showRaw;
            clear(contentWrap);
            if (showRaw) {
                contentWrap.className = '';
                contentWrap.appendChild(el('pre', {}, [text(file.content)]));
                toggleBtn.textContent = 'rendered';
            } else {
                contentWrap.className = 'fp-viewer-md';
                contentWrap.appendChild(renderMarkdown(file.content));
                toggleBtn.textContent = 'raw';
            }
        });

        viewer.appendChild(toggleBtn);
        viewer.appendChild(contentWrap);
        if (file.truncated) {
            viewer.appendChild(el('div', { class: 'fp-binary-hint' }, [text('File truncated at 2MB')]));
        }
    } else if (file.source === 'memory-file') {
        // Memory file with hyperkb highlighting
        viewer.appendChild(renderHkbContent(file.content));
    } else {
        // Code / text file
        const lang = getLang(file.name);
        if (lang !== 'text') {
            viewer.appendChild(el('div', { class: 'fp-lang-label' }, [text(lang)]));
        }
        viewer.appendChild(el('pre', {}, [text(file.content)]));
        if (file.truncated) {
            viewer.appendChild(el('div', { class: 'fp-binary-hint' }, [text('File truncated at 2MB')]));
        }
    }

    container.appendChild(viewer);
}

// ---------------------------------------------------------------------------
// Editor
// ---------------------------------------------------------------------------

function disposeActiveEditor() {
    if (_activeEditor) {
        _activeEditor.dispose();
        _activeEditor = null;
    }
}

// The mtime the server stamped on the file we read. Handed back as base_mtime
// on save so a PUT can tell "nobody touched it" from "the agent rewrote it
// while you were typing". Missing/garbled header = no conflict detection,
// i.e. exactly the old behaviour. (S3)
// The server's own explanation of a failure, when it has one. Every fetch()
// in this file used to swallow the body and print a status code to a console
// nobody has open. (F1/S8)
async function _errorDetail(resp) {
    try {
        const data = await resp.json();
        const d = data && data.detail;
        if (d) return typeof d === 'string' ? d : JSON.stringify(d);
        if (data && data.error) return String(data.error);
    } catch { /* not JSON — fall through to the status line */ }
    return `${resp.status} ${resp.statusText || 'request failed'}`;
}

function _mtimeOf(resp) {
    const v = parseFloat(resp.headers.get('X-File-Mtime') || '');
    return Number.isFinite(v) ? v : null;
}

// Inline result line for a 409, same shape as the MCP add form's: say what
// happened, and offer the only two honest choices. Never a confirm() — the
// user needs to see which file this is about. (S3)
function _showSaveConflict(container, { onReload, onOverwrite }) {
    container.querySelector('.fp-conflict')?.remove();
    // The toolbar's own save button re-sends the same draft against the same
    // base version. It used to be left enabled and dirty beside this banner,
    // so a user who reached for it instead of answering here got a 200 — the
    // 409 was a one-shot warning and the other writer's work died on the
    // second click, silently. It is parked until one of these two answers
    // the question. (S05)
    const saveBtn = container.querySelector('.save-btn');
    if (saveBtn) { saveBtn.disabled = true; saveBtn.className = 'fp-btn save-btn'; saveBtn.textContent = 'save'; }
    const release = () => {
        if (saveBtn) { saveBtn.disabled = false; saveBtn.className = 'fp-btn save-btn dirty'; saveBtn.textContent = 'save'; }
    };
    const reloadBtn = el('button', { class: 'fp-btn' }, [text('Reload')]);
    reloadBtn.addEventListener('click', () => { box.remove(); release(); onReload(); });
    const overwriteBtn = el('button', { class: 'fp-btn fp-btn-danger' }, [text('Overwrite')]);
    overwriteBtn.addEventListener('click', () => { box.remove(); release(); onOverwrite(); });
    const box = el('div', { class: 'fp-conflict', role: 'alert' }, [
        el('span', { class: 'fp-conflict-msg' }, [text('Changed on disk since you opened it')]),
        el('span', { class: 'fp-conflict-actions' }, [reloadBtn, overwriteBtn]),
    ]);
    const toolbar = container.querySelector('.fp-toolbar');
    if (toolbar) toolbar.after(box);
    else container.prepend(box);
    return box;
}

// Warn on browser close/refresh with unsaved changes
window.addEventListener('beforeunload', (e) => {
    if (_state.dirty) { e.preventDefault(); }
});

function renderEditor(container) {
    const file = _state.currentFile;
    if (!file) return;

    // Toolbar
    const backBtn = el('button', {
        class: 'fp-toolbar-back', title: 'Back', 'aria-label': 'Back to the file, discarding unsaved changes',
    }, [icon('arrow-left')]);
    backBtn.addEventListener('click', () => {
        if (!guardDirty(() => backBtn.click())) return;
        disposeActiveEditor();
        _state.viewMode = 'viewer';
        _state.dirty = false;
        renderCurrentTab();
    });

    const saveBtn = el('button', { class: 'fp-btn save-btn', disabled: true }, [text('save')]);
    saveBtn.addEventListener('click', () => { if (_state.dirty) saveFile(container); });

    const cancelBtn = el('button', { class: 'fp-btn' }, [text('cancel')]);
    cancelBtn.addEventListener('click', () => {
        if (!guardDirty(() => cancelBtn.click())) return;
        disposeActiveEditor();
        _state.viewMode = 'viewer';
        _state.dirty = false;
        renderCurrentTab();
    });

    const pathLabel = el('span', { class: 'fp-toolbar-path' }, [text(file.path)]);

    const toolbar = el('div', { class: 'fp-toolbar' }, [
        backBtn,
        pathLabel,
        el('div', { class: 'fp-toolbar-actions' }, [saveBtn, cancelBtn]),
    ]);
    container.appendChild(toolbar);

    const statusEl = el('div', { class: 'fp-editor-status' }, [text('Ready')]);
    const editorWrap = el('div', { class: 'fp-editor' });
    const editorHost = el('div', { class: 'fp-editor-host' });
    editorWrap.appendChild(editorHost);
    editorWrap.appendChild(statusEl);
    container.appendChild(editorWrap);

    function onDirtyChange(dirty) {
        _state.dirty = dirty;
        // Save button
        saveBtn.disabled = !dirty;
        saveBtn.className = `fp-btn save-btn${dirty ? ' dirty' : ''}`;
        // Status bar
        statusEl.className = `fp-editor-status${dirty ? ' dirty' : ''}`;
        statusEl.textContent = dirty ? 'Modified' : 'Ready';
        // Path label shows dot when modified
        pathLabel.textContent = dirty ? `\u25CF ${file.path}` : file.path;
    }

    const lang = getLang(file.name);
    createCodeEditor(editorHost, file.content, lang, (value) => {
        onDirtyChange(value !== _state.originalContent);
    }).then(inst => {
        _activeEditor = inst;
        inst.addSaveCommand(() => saveFile(container));
        inst.focus();
    });

    // Fallback Ctrl+S for textarea editor
    editorHost.addEventListener('keydown', (e) => {
        if (e.key === 's' && (e.ctrlKey || e.metaKey)) {
            e.preventDefault();
            saveFile(container);
        }
    });
}

// Pull the on-disk text back into the open editor, discarding local edits.
// The Reload half of a conflict — the user chose the other writer's version.
async function _reloadWorkspaceFile(container) {
    const file = _state.currentFile;
    if (!file) return;
    const statusEl = container.querySelector('.fp-editor-status');
    try {
        const resp = await fetch(_wsFileUrl(file.path, _fileScope(file)), { headers: _authHdr() });
        if (!resp.ok) throw new Error(`${resp.status} ${resp.statusText}`);
        file.content = await resp.text();
        file.mtime = _mtimeOf(resp);
        _state.originalContent = file.content;
        _state.dirty = false;
        renderCurrentTab();
    } catch (e) {
        if (statusEl) {
            statusEl.className = 'fp-editor-status error';
            statusEl.textContent = `Reload failed: ${e.message}`;
        }
        notify('error', `Could not reload ${file.path}: ${e.message}`);
    }
}

async function saveFile(container, { force = false } = {}) {
    const file = _state.currentFile;
    if (!file || !_activeEditor) return;

    const statusEl = container.querySelector('.fp-editor-status');
    const saveBtn = container.querySelector('.save-btn');
    const pathLabel = container.querySelector('.fp-toolbar-path');
    const content = _activeEditor.getValue();
    const url = _wsFileUrl(file.path, _fileScope(file));

    // Indicate saving in progress
    if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = 'saving\u2026'; }
    if (statusEl) { statusEl.className = 'fp-editor-status'; statusEl.textContent = 'Saving\u2026'; }

    try {
        const body = { content };
        // Overwrite = resend without base_mtime, which is the server's own
        // opt-out and therefore literally last-writer-wins again.
        if (!force && file.mtime != null) body.base_mtime = file.mtime;
        const resp = await fetch(url, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json', ..._authHdr() },
            body: JSON.stringify(body),
        });
        if (resp.status === 409) {
            let payload = {};
            try { payload = await resp.json(); } catch { /* body is optional */ }
            // NOT file.mtime = payload.mtime. That is the version on disk —
            // the other writer's — and adopting it as this draft's base makes
            // the very next save match, succeed, and destroy their work with
            // no second warning. The base stays what this editor actually
            // read, so anything short of Reload or Overwrite conflicts
            // again. (S05)
            file.diskMtime = payload.mtime ?? null;
            if (statusEl) {
                statusEl.className = 'fp-editor-status error';
                statusEl.textContent = 'Changed on disk';
            }
            _showSaveConflict(container, {
                onReload: () => _reloadWorkspaceFile(container),
                onOverwrite: () => saveFile(container, { force: true }),
            });
            return;
        }
        if (!resp.ok) throw new Error(`Save failed: ${resp.statusText}`);
        const saved = await resp.json().catch(() => ({}));
        if (saved.mtime != null) file.mtime = saved.mtime;

        file.content = content;
        _state.originalContent = content;
        _state.dirty = false;

        if (saveBtn) { saveBtn.className = 'fp-btn save-btn'; saveBtn.textContent = 'save'; }
        if (pathLabel) pathLabel.textContent = file.path;
        if (statusEl) {
            statusEl.className = 'fp-editor-status saved';
            statusEl.textContent = 'Saved';
            setTimeout(() => {
                statusEl.className = 'fp-editor-status';
                statusEl.textContent = 'Ready';
            }, 1500);
        }
    } catch (e) {
        // Re-enable save button on error so user can retry
        if (saveBtn) { saveBtn.disabled = false; saveBtn.className = 'fp-btn save-btn dirty'; saveBtn.textContent = 'save'; }
        if (statusEl) {
            statusEl.className = 'fp-editor-status error';
            statusEl.textContent = `Error: ${e.message}`;
        }
    }
}

// ---------------------------------------------------------------------------
// File operations
// ---------------------------------------------------------------------------

async function deleteEntry(path, type = 'file', sid = _scopeSid) {
    const name = path.split('/').pop() || path;
    const go = await confirmDanger({
        title: type === 'dir' ? `Delete the folder "${name}"?` : `Delete "${name}"?`,
        body: type === 'dir'
            ? [`Everything inside ${path} is deleted with it.`,
               'Workspace files have no trash — this cannot be undone.']
            : [`${path} is removed from the workspace.`,
               'Workspace files have no trash — this cannot be undone.'],
        verb: 'Delete',
        cancelLabel: 'Keep',
    });
    if (!go) return;
    try {
        const scope = _scopeQuery(sid);
        await del(`/workspace/${path.split('/').map(encodeURIComponent).join('/')}${scope ? `?${scope}` : ''}`);
        _closeViewerFor(path);
        // A file open from another folder (the session changed under it) is
        // not in the listing on screen; only the viewer has to go.
        if (sid === _scopeSid) await loadWorkspace({ path: _wsCurrentPath });
        else renderCurrentTab();
    } catch (e) {
        notify('error', `Could not delete ${path}: ${e.message || e}`);
    }
}

function _attachSwipeDelete(item, path, type) {
    let startX = 0, startY = 0;
    let tracking = false, direction = null;
    const THRESHOLD = 60;
    const MAX_SHIFT = 80;

    const _resetItem = () => {
        item.style.transition = '';
        item.style.transform = '';
        item.parentElement?.classList.remove('fp-swipe-active');
    };

    item.addEventListener('touchstart', (e) => {
        if (_wsSelectMode) { tracking = false; return; }   // a tap selects now
        const touch = e.touches[0];
        startX = touch.clientX;
        startY = touch.clientY;
        direction = null;
        tracking = true;
        item.style.transition = 'none';
    }, { passive: true });

    item.addEventListener('touchmove', (e) => {
        if (!tracking) return;
        const touch = e.touches[0];
        const dx = touch.clientX - startX;
        const dy = touch.clientY - startY;
        if (!direction && (Math.abs(dx) > 8 || Math.abs(dy) > 8)) {
            direction = Math.abs(dx) > Math.abs(dy) ? 'horizontal' : 'vertical';
        }
        if (direction === 'horizontal' && dx < 0) {
            e.preventDefault();
            item.parentElement?.classList.add('fp-swipe-active');
            const offset = Math.max(-MAX_SHIFT, dx);
            item.style.transform = `translateX(${offset}px)`;
        } else if (direction === 'vertical') {
            tracking = false;
            _resetItem();
        }
    }, { passive: false });

    item.addEventListener('touchend', (e) => {
        if (!tracking) return;
        tracking = false;
        const touch = e.changedTouches[0];
        const dx = touch.clientX - startX;
        if (direction === 'horizontal') {
            e.preventDefault();
            _resetItem();
            if (dx < -THRESHOLD) {
                deleteEntry(path, type);
            }
        } else {
            _resetItem();
        }
    }, { passive: false });

    item.addEventListener('touchcancel', () => {
        tracking = false;
        _resetItem();
    }, { passive: true });
}

function triggerUpload() {
    const input = document.createElement('input');
    input.type = 'file';
    input.multiple = true;
    input.addEventListener('change', async () => {
        for (const file of input.files) {
            const entry = { name: file.name, state: 'uploading', detail: '' };
            _wsUploads.push(entry);
            renderWorkspace();

            let detail = null;
            try {
                const formData = new FormData();
                formData.append('file', file);
                // Uploads always landed at the workspace root, wherever you
                // were standing — so a file dropped into a folder simply was
                // not there afterwards. (S12)
                if (_wsCurrentPath) formData.append('path', _wsCurrentPath);
                if (_scopeSid) formData.append('session_id', _scopeSid);
                const resp = await fetch('/api/upload', {
                    method: 'POST', body: formData, headers: _authHdr(),
                });
                // A 2xx was assumed here, so a rejected upload (too large,
                // blocked extension, collision) looked exactly like a success
                // that had not appeared in the listing yet.
                if (!resp.ok) detail = await _errorDetail(resp);
            } catch (e) {
                detail = e.message || String(e);
            }

            if (detail) {
                // One rejection almost always applies to the rest of the batch
                // (same size cap, same extension rule), so stop instead of
                // firing the identical error once per file.
                entry.state = 'error';
                entry.detail = detail;
                notify('error', `Upload failed — ${file.name}: ${detail}`);
                break;
            }
            _wsUploads = _wsUploads.filter(u => u !== entry);
        }
        await loadWorkspace({ path: _wsCurrentPath });
    });
    input.click();
}

// ---------------------------------------------------------------------------
// Memory tab
// ---------------------------------------------------------------------------

async function loadMemory() {
    const container = document.getElementById('fp-memory');
    if (!container) return;

    try {
        const data = await get('/api/memory/files');
        _memoryFiles = data.files || [];
    } catch (e) {
        _memoryFiles = [];
        notify('error', `Could not list memory files: ${e.message || e}`);
    }

    renderMemory();
}

function renderMemory() {
    const container = document.getElementById('fp-memory');
    if (!container) return;
    disposeActiveEditor();
    clear(container);

    if (_state.viewMode === 'viewer' && _state.currentFile) {
        renderViewer(container);
        return;
    }
    if (_state.viewMode === 'editor' && _state.currentFile) {
        renderMemoryEditor(container);
        return;
    }

    // Section header with stats
    const totalEntries = _memoryFiles.reduce((sum, f) => sum + (f.entry_count || 0), 0);
    container.appendChild(el('div', { class: 'fp-section-header' }, [
        el('div', {}, [
            el('span', { class: 'fp-section-label' }, [text('Memory')]),
            el('div', { class: 'fp-section-sub' }, [text(`${_memoryFiles.length} files \u00b7 ${totalEntries} entries`)]),
        ]),
    ]));
    container.appendChild(_buildTabDesc(
        'Persistent knowledge the agent builds up across sessions.',
        'Memory files are markdown documents in data/memories/. The agent writes to them during distillation and memory tool calls. Use search to retrieve past observations, decisions, or any context it has retained.',
    ));

    // Search bar — searches ENTRIES, across every file.
    const searchInput = el('input', {
        class: 'fp-search-input',
        type: 'text',
        placeholder: 'Search memory\u2026',
        'aria-label': 'Search memory entries',
        value: _memoryQuery,
    });
    searchInput.addEventListener('input', () => {
        if (_searchTimer) clearTimeout(_searchTimer);
        _searchTimer = setTimeout(() => searchMemory(searchInput.value.trim()), 300);
    });
    container.appendChild(el('div', { class: 'fp-search-bar' }, [searchInput]));

    // Filter box over the FILE list. A corpus of a hundred files is a wall of
    // names; this narrows it without spending a search. Hidden while a search
    // is running, because then the list underneath is results, not files. (S9)
    if (!_memoryQuery && _memoryFiles.length > 1) {
        const filterInput = el('input', {
            class: 'fp-search-input fp-filter-input',
            type: 'text',
            placeholder: 'Filter files by name\u2026',
            'aria-label': 'Filter the memory file list',
            value: _memoryFilter,
        });
        filterInput.addEventListener('input', () => {
            _memoryFilter = filterInput.value.trim();
            if (_memoryFilterTimer) clearTimeout(_memoryFilterTimer);
            // In place: re-rendering the tab would take the focus with it.
            _memoryFilterTimer = setTimeout(_renderMemoryList, 120);
        });
        container.appendChild(el('div', { class: 'fp-search-bar fp-filter-bar' }, [filterInput]));
    }

    // Results area (shared between search results and file list)
    _memoryListEl = el('div', { class: 'fp-memory-list', id: 'fp-memory-list' });
    container.appendChild(_memoryListEl);
    _renderMemoryList();

    if (_memoryQuery) {
        requestAnimationFrame(() => {
            searchInput.focus();
            searchInput.setSelectionRange(searchInput.value.length, searchInput.value.length);
        });
    }
}

function _renderMemoryList() {
    const listEl = _memoryListEl || document.getElementById('fp-memory-list');
    if (!listEl) return;
    clear(listEl);
    if (_memoryQuery) renderSearchResults(listEl);
    else renderMemoryFiles(listEl);
}

function _matchesMemoryFilter(f) {
    const q = _memoryFilter.toLowerCase();
    if (!q) return true;
    return f.name.toLowerCase().includes(q)
        || (f.description || '').toLowerCase().includes(q)
        || String(f.keywords || '').toLowerCase().includes(q)
        || (f.space_label || '').toLowerCase().includes(q);
}

function renderMemoryFiles(listEl) {
    if (_memoryFiles.length === 0) {
        listEl.appendChild(_emptyState(
            'Nothing remembered yet — Pernix writes memory files as it distils sessions, '
            + 'and whenever you ask it to remember something.',
            {
                label: 'Start a conversation',
                onClick: () => {
                    // On a phone the panel is a full-screen overlay, so the
                    // composer it is sending you to is behind it. Beside it at
                    // >=900px, where closing would be the wrong favour.
                    if (isCompact()) toggleFilePanel();
                    document.getElementById('msg-input')?.focus();
                },
            },
        ));
        return;
    }

    const visible = _memoryFiles.filter(_matchesMemoryFilter);
    if (visible.length === 0) {
        listEl.appendChild(_emptyState(
            `No memory file matches "${_memoryFilter}".`,
            { label: 'Clear the filter', onClick: () => { _memoryFilter = ''; renderMemory(); } },
        ));
        return;
    }

    for (const f of visible) {
        const editBtn = el('button', {
            class: 'fp-icon-btn fp-memory-edit',
            title: `Open ${f.name}.md in the editor`,
            'aria-label': `Open ${f.name} in the editor`,
        }, [icon('edit', { size: 12 })]);
        editBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            openMemoryFile(f.name, { edit: true });
        });

        const item = el('div', { class: 'fp-memory-item' }, [
            el('div', { class: 'fp-memory-row' }, [
                el('div', { class: 'fp-memory-name' }, [text(f.name)]),
                editBtn,
            ]),
            el('div', { class: 'fp-memory-desc' }, [text(f.description || '')]),
            el('div', { class: 'fp-memory-meta' }, [
                // Space badge (v33): pernix.space.<slug>.* files carry their
                // space's label + color from /api/memory/files.
                f.space ? el('span', {
                    class: 'space-chip-labeled',
                    style: `--space-color: ${f.space_color || 'var(--text-dim)'}`,
                    title: `Space memory bucket (${f.space})`,
                }, [text(f.space_label || f.space)]) : null,
                el('span', {}, [text(`${f.entry_count || 0} entries`)]),
                f.updated ? el('span', { title: 'Last written' }, [text(formatDate(f.updated))]) : text(''),
                f.keywords ? el('span', {}, [text(f.keywords)]) : text(''),
            ]),
        ]);
        // A div with a click handler is not a control to a keyboard or a
        // screen reader; the delete/edit button inside handles its own keys.
        _makeActivatable(item, `Open the memory file ${f.name}`, () => openMemoryFile(f.name));
        listEl.appendChild(item);
    }
}

/**
 * Search memory entries. `append` fetches the NEXT page and adds to what is
 * already on screen — the Load more path — instead of replacing it.
 */
async function searchMemory(query, { append = false } = {}) {
    if (!append) _memoryQuery = query;

    if (!_memoryQuery) {
        _memoryResults = [];
        _memoryHasMore = false;
        renderMemory();
        return;
    }

    const offset = append ? _memoryResults.length : 0;
    const seq = ++_memorySeq;
    try {
        const data = await get(
            `/api/memory/search?q=${encodeURIComponent(_memoryQuery)}&limit=${MEMORY_PAGE}&offset=${offset}`,
        );
        if (seq !== _memorySeq) return; // stale response
        const page = data.results || [];
        _memoryResults = append ? [..._memoryResults, ...page] : page;
        _memoryHasMore = !!data.has_more;
    } catch (e) {
        if (seq !== _memorySeq) return;
        if (!append) _memoryResults = [];
        _memoryHasMore = false;
        notify('error', `Memory search failed: ${e.message || e}`);
    }

    // A fresh search re-renders the tab (the filter box comes and goes with
    // the query); a Load more only touches the list.
    if (append) _renderMemoryList();
    else renderMemory();
}

// The raw number is meaningless without the scale it belongs to — the store
// documents > 3.0 as strong, 1.0–3.0 as usable, below 1.0 as noise. Say that
// instead, and keep the number in the title for anyone tuning search. (S9)
function _scoreBucket(score) {
    if (score >= 3) return { label: 'strong', cls: 'strong' };
    if (score >= 1) return { label: 'good', cls: 'good' };
    return { label: 'weak', cls: 'weak' };
}

function renderSearchResults(listEl) {
    if (_memoryResults.length === 0) {
        listEl.appendChild(_emptyState(
            `Nothing in memory matches "${_memoryQuery}" — memory search is over what the agent `
            + 'wrote down, not over your chat transcripts.',
            { label: 'Clear the search', onClick: () => searchMemory('') },
        ));
        return;
    }

    for (const r of _memoryResults) {
        const bucket = _scoreBucket(r.score);
        const item = el('div', { class: 'fp-search-result' }, [
            el('div', { class: 'fp-search-result-header' }, [
                el('span', { class: 'fp-search-result-file' }, [text(r.file)]),
                el('span', {
                    class: `fp-score-chip score-${bucket.cls}`,
                    title: `Relevance ${r.score} — the store scores above 3 as a strong match, `
                         + '1 to 3 as usable, below 1 as noise.',
                }, [text(bucket.label)]),
            ]),
            el('div', { class: 'fp-search-result-content' }, [text(r.content || '')]),
        ]);
        _makeActivatable(item, `Open the memory file ${r.file}`, () => openMemoryFile(r.file));
        listEl.appendChild(item);
    }

    if (_memoryHasMore) {
        const more = el('button', {
            class: 'btn btn--secondary btn--sm fp-load-more',
            type: 'button',
        }, [text('Load more')]);
        more.addEventListener('click', async () => {
            more.disabled = true;
            more.textContent = 'Loading\u2026';
            await searchMemory(_memoryQuery, { append: true });
        });
        listEl.appendChild(more);
    }
}

/**
 * Open a memory file in the viewer, or straight into the editor. The version
 * comes back with the content and is what a later save hands to the server —
 * same optimistic-concurrency contract as the workspace. (S9)
 *
 * `revision` is a digest of the bytes just read and is the exact half of that
 * contract: an mtime compare carries a millisecond of slack for the float
 * round-trip, and two writes landing inside that slack look identical to
 * it. Sent alongside base_mtime, which older servers still answer. (S05)
 */
async function openMemoryFile(name, { edit = false } = {}) {
    if (!guardDirty(() => openMemoryFile(name, { edit }))) return;
    try {
        const data = await get(`/api/memory/files/${encodeURIComponent(name)}`);
        if (data.error) { notify('error', data.error); return; }
        _state.currentFile = {
            path: name,
            content: data.content,
            source: 'memory-file',
            type: 'text',
            name: name + '.md',
            mtime: data.mtime ?? null,
            revision: data.revision ?? null,
        };
        _state.originalContent = data.content;
        _state.dirty = false;
        _state.viewMode = edit ? 'editor' : 'viewer';
        renderMemory();
    } catch (e) {
        notify('error', `Could not open memory file ${name}: ${e.message || e}`);
    }
}

function renderMemoryEditor(container) {
    const file = _state.currentFile;
    if (!file) return;

    const backBtn = el('button', {
        class: 'fp-toolbar-back', title: 'Back',
        'aria-label': 'Back to the memory file, discarding unsaved changes',
    }, [icon('arrow-left')]);
    const leave = () => {
        if (!guardDirty(leave)) return;
        disposeActiveEditor();
        _state.viewMode = 'viewer';
        _state.dirty = false;
        renderMemory();
    };
    backBtn.addEventListener('click', leave);

    const saveBtn = el('button', { class: 'fp-btn save-btn', disabled: true }, [text('save')]);
    saveBtn.addEventListener('click', () => { if (_state.dirty) saveMemoryFile(container); });

    const cancelBtn = el('button', { class: 'fp-btn' }, [text('cancel')]);
    cancelBtn.addEventListener('click', leave);

    const pathLabel = el('span', { class: 'fp-toolbar-path' }, [text(file.name)]);
    container.appendChild(el('div', { class: 'fp-toolbar' }, [
        backBtn,
        pathLabel,
        el('div', { class: 'fp-toolbar-actions' }, [saveBtn, cancelBtn]),
    ]));

    const statusEl = el('div', { class: 'fp-editor-status' }, [text('Ready')]);
    const editorWrap = el('div', { class: 'fp-editor' });
    const editorHost = el('div', { class: 'fp-editor-host' });
    editorWrap.appendChild(editorHost);
    editorWrap.appendChild(statusEl);
    container.appendChild(editorWrap);

    function onDirtyChange(dirty) {
        _state.dirty = dirty;
        saveBtn.disabled = !dirty;
        saveBtn.className = `fp-btn save-btn${dirty ? ' dirty' : ''}`;
        statusEl.className = `fp-editor-status${dirty ? ' dirty' : ''}`;
        statusEl.textContent = dirty ? 'Modified' : 'Ready';
        pathLabel.textContent = dirty ? `\u25CF ${file.name}` : file.name;
    }

    createCodeEditor(editorHost, file.content, 'markdown', (value) => {
        onDirtyChange(value !== _state.originalContent);
    }).then(inst => {
        _activeEditor = inst;
        inst.addSaveCommand(() => saveMemoryFile(container));
        inst.focus();
    });

    editorHost.addEventListener('keydown', (e) => {
        if (e.key === 's' && (e.ctrlKey || e.metaKey)) {
            e.preventDefault();
            saveMemoryFile(container);
        }
    });
}

// Reload half of a memory conflict — same contract as the workspace one.
async function _reloadMemoryFile(container) {
    const file = _state.currentFile;
    if (!file) return;
    const statusEl = container.querySelector('.fp-editor-status');
    try {
        const data = await get(`/api/memory/files/${encodeURIComponent(file.path)}`);
        if (data.error) throw new Error(data.error);
        file.content = data.content;
        file.mtime = data.mtime ?? null;
        file.revision = data.revision ?? null;
        file.diskMtime = null;
        file.diskRevision = null;
        _state.originalContent = file.content;
        _state.dirty = false;
        renderMemory();
    } catch (e) {
        if (statusEl) {
            statusEl.className = 'fp-editor-status error';
            statusEl.textContent = `Reload failed: ${e.message}`;
        }
        notify('error', `Could not reload ${file.name}: ${e.message}`);
    }
}

async function saveMemoryFile(container, { force = false } = {}) {
    const file = _state.currentFile;
    if (!file || !_activeEditor) return;

    const statusEl = container.querySelector('.fp-editor-status');
    const saveBtn = container.querySelector('.save-btn');
    const pathLabel = container.querySelector('.fp-toolbar-path');
    const content = _activeEditor.getValue();

    if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = 'saving\u2026'; }
    if (statusEl) { statusEl.className = 'fp-editor-status'; statusEl.textContent = 'Saving\u2026'; }

    try {
        const body = { content };
        // Overwrite = resend without a base version, which is the server's own
        // opt-out and therefore literally last-writer-wins again.
        if (!force) {
            if (file.revision != null) body.base_revision = file.revision;
            if (file.mtime != null) body.base_mtime = file.mtime;
        }
        const resp = await fetch(`/api/memory/files/${encodeURIComponent(file.path)}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json', ..._authHdr() },
            body: JSON.stringify(body),
        });
        if (resp.status === 409) {
            let payload = {};
            try { payload = await resp.json(); } catch { /* body is optional */ }
            // The base version stays what this editor read. Adopting the
            // server's — payload.mtime is the *current disk* version, i.e.
            // the other writer's — turned the 409 into a one-shot warning:
            // the next plain save matched, returned 200, and the newer
            // content died silently. (S05)
            file.diskMtime = payload.mtime ?? null;
            file.diskRevision = payload.revision ?? null;
            if (statusEl) {
                statusEl.className = 'fp-editor-status error';
                statusEl.textContent = 'Changed on disk';
            }
            _showSaveConflict(container, {
                onReload: () => _reloadMemoryFile(container),
                onOverwrite: () => saveMemoryFile(container, { force: true }),
            });
            return;
        }
        if (!resp.ok) throw new Error(await _errorDetail(resp));
        const saved = await resp.json().catch(() => ({}));
        // The version the server committed for THIS content, not a stat it
        // took afterwards — so the next save is based on bytes that were
        // really ours. (S05)
        if (saved.mtime != null) file.mtime = saved.mtime;
        file.revision = saved.revision ?? null;
        file.diskMtime = null;
        file.diskRevision = null;

        file.content = content;
        _state.originalContent = content;
        _state.dirty = false;

        if (saveBtn) { saveBtn.className = 'fp-btn save-btn'; saveBtn.textContent = 'save'; }
        if (pathLabel) pathLabel.textContent = file.name;
        if (statusEl) {
            statusEl.className = 'fp-editor-status saved';
            statusEl.textContent = 'Saved';
            setTimeout(() => {
                statusEl.className = 'fp-editor-status';
                statusEl.textContent = 'Ready';
            }, 1500);
        }
        // The entry count and the last-written stamp both just changed.
        try {
            const data = await get('/api/memory/files');
            _memoryFiles = data.files || _memoryFiles;
        } catch { /* the list refreshes on the next visit */ }
    } catch (e) {
        if (saveBtn) { saveBtn.disabled = false; saveBtn.className = 'fp-btn save-btn dirty'; saveBtn.textContent = 'save'; }
        if (statusEl) {
            statusEl.className = 'fp-editor-status error';
            statusEl.textContent = `Error: ${e.message}`;
        }
    }
}

function renderHkbContent(content) {
    const pre = document.createElement('pre');
    pre.style.margin = '0';
    pre.style.fontFamily = 'var(--mono)';
    pre.style.fontSize = 'var(--text-xs)';
    pre.style.lineHeight = '1.55';
    pre.style.whiteSpace = 'pre-wrap';
    pre.style.wordBreak = 'break-word';

    // Highlight hyperkb markers
    const lines = content.split('\n');
    for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        let span;
        if (line.startsWith('>>>') || line.startsWith('<<<')) {
            span = el('span', { class: 'fp-hkb-entry' }, [text(line)]);
        } else if (line.startsWith('@')) {
            span = el('span', { class: 'fp-hkb-meta' }, [text(line)]);
        } else if (line.trim() === '---') {
            span = el('span', { class: 'fp-hkb-sep' }, [text(line)]);
        } else {
            span = document.createTextNode(line);
        }
        pre.appendChild(span);
        if (i < lines.length - 1) pre.appendChild(document.createTextNode('\n'));
    }
    return pre;
}

// ---------------------------------------------------------------------------
// Skills tab
// ---------------------------------------------------------------------------

async function loadSkills() {
    try {
        const [skillsData, proposalsData] = await Promise.all([
            get('/api/skills'),
            get('/api/skills/proposals?status=pending&limit=20').catch(() => ({ proposals: [] })),
        ]);
        _skills = skillsData.skills || [];
        _pendingProposals = proposalsData.proposals || [];
    } catch {
        _skills = [];
        _pendingProposals = [];
    }
    renderSkills();
}

function renderSkills() {
    const container = document.getElementById('fp-skills');
    if (!container) return;
    disposeActiveEditor();
    clear(container);

    if (_state.viewMode === 'viewer' && _state.currentFile) {
        renderSkillViewer(container);
        return;
    }
    if (_state.viewMode === 'editor' && _state.currentFile) {
        renderSkillEditor(container);
        return;
    }

    // Section header
    const refreshBtn = el('button', {
        class: 'fp-icon-btn', title: 'Refresh', 'aria-label': 'Refresh the skills list',
    }, [text('\u21bb')]);
    refreshBtn.addEventListener('click', loadSkills);

    container.appendChild(el('div', { class: 'fp-section-header' }, [
        el('div', {}, [
            el('span', { class: 'fp-section-label' }, [text('Skills')]),
            el('div', { class: 'fp-section-sub' }, [text(
                `${_skills.length} installed \u00b7 ${_skills.filter(s => s.enabled).length} enabled`
            )]),
        ]),
        el('div', { class: 'fp-section-actions' }, [refreshBtn]),
    ]));
    container.appendChild(_buildTabDesc(
        'Capability packages the agent can discover and invoke.',
        'Skills live in data/skills/ — each a self-contained package with instructions and optional scripts. Scout auto-detects the most relevant skill each turn and can inject it into context. Disable to remove a skill from consideration without deleting it.',
    ));

    // Pending skill improvement proposals banner
    if (_pendingProposals.length > 0) {
        const banner = el('div', { class: 'fp-proposals-banner' });
        banner.appendChild(el('div', { class: 'fp-proposals-banner-title' }, [
            text(`\u{1F4A1} ${_pendingProposals.length} skill improvement proposal${_pendingProposals.length > 1 ? 's' : ''}`),
        ]));
        for (const proposal of _pendingProposals) {
            const row = el('div', { class: 'fp-proposal-row' });
            // Historical rows may still carry source_origin='workflow' from
            // before the workflow engine was removed; they render by their
            // stored origin name rather than being relabelled.
            const origin = proposal.source_origin || 'session';
            const originLabel = origin === 'session'
                ? `SESSION \u00b7 ${(proposal.session_id || '').slice(0, 8)}`
                : `${origin.toUpperCase()} \u00b7 ${(proposal.session_id || '').slice(0, 8) || '?'}`;
            const info = el('div', { class: 'fp-proposal-info' }, [
                el('span', { class: `fp-proposal-origin fp-proposal-origin-${origin}` }, [text(originLabel)]),
                el('span', { class: 'fp-proposal-skill' }, [text(proposal.skill_name)]),
                el('span', { class: 'fp-proposal-section' }, [text(proposal.section ? ` \u00b7 ${proposal.section}` : '')]),
                el('span', { class: 'fp-proposal-problem' }, [text(` — ${(proposal.problem || '').slice(0, 80)}${(proposal.problem || '').length > 80 ? '\u2026' : ''}`)]),
            ]);
            const reviewBtn = el('button', { class: 'fp-btn fp-btn-xs' }, [text('review')]);
            reviewBtn.addEventListener('click', async () => {
                try {
                    const skillData = await get(`/api/skills/${encodeURIComponent(proposal.skill_name)}`);
                    _state.currentFile = {
                        path: proposal.skill_name,
                        content: skillData.raw_content || '',
                        source: 'skill',
                        type: 'text',
                        name: 'SKILL.md',
                        mtime: skillData.mtime ?? null,
                        skillData,
                        pendingProposal: proposal,
                    };
                    _state.viewMode = 'viewer';
                    renderSkills();
                } catch (e) {
                    // Inline on the button — the skill may have been deleted
                    // since the proposal was written — plus the reason, which
                    // "skill not found" alone cannot carry.
                    reviewBtn.textContent = 'skill not found';
                    reviewBtn.disabled = true;
                    notify('error', `Could not open ${proposal.skill_name}: ${e.message || e}`);
                }
            });
            row.appendChild(info);
            row.appendChild(reviewBtn);
            banner.appendChild(row);
        }
        container.appendChild(banner);
    }

    // Search input
    const skillSearch = el('input', {
        class: 'fp-search-input',
        type: 'text',
        placeholder: 'Search skills…',
        value: _skillsSearchQuery,
    });
    skillSearch.addEventListener('input', () => {
        _skillsSearchQuery = skillSearch.value.trim();
        if (_skillsSearchTimer) clearTimeout(_skillsSearchTimer);
        _skillsSearchTimer = setTimeout(_renderSkillsFiltered, 150);
    });
    container.appendChild(el('div', { class: 'fp-search-bar' }, [skillSearch]));

    _skillsListEl = el('div', {});
    container.appendChild(_skillsListEl);
    _renderSkillsFiltered();
}

function _renderSkillsFiltered() {
    if (!_skillsListEl) return;
    clear(_skillsListEl);

    const q = _skillsSearchQuery.toLowerCase();
    const visible = q
        ? _skills.filter(s =>
            s.name.toLowerCase().includes(q) ||
            (s.description || '').toLowerCase().includes(q) ||
            (s.tags || []).some(t => t.toLowerCase().includes(q))
          )
        : [..._skills];

    if (visible.length === 0) {
        _skillsListEl.appendChild(q
            ? _emptyState(
                `No skill matches "${_skillsSearchQuery}".`,
                { label: 'Clear the search', onClick: () => { _skillsSearchQuery = ''; renderSkills(); } },
            )
            : _emptyState(
                'No skills installed — drop a skill folder into data/skills/, or ask the agent '
                + 'to write one for a task you keep repeating.',
                { label: 'Reload', onClick: loadSkills },
            ));
        return;
    }

    const listEl = el('div', { class: 'fp-skills-list' });
    for (const skill of visible) {
        const item = el('div', { class: `fp-skill-item${skill.enabled ? '' : ' disabled'}` });

        const toggle = el('button', {
            class: `fp-skill-toggle${skill.enabled ? ' on' : ''}`,
            title: skill.enabled ? 'Disable skill' : 'Enable skill',
            'aria-label': `${skill.enabled ? 'Disable' : 'Enable'} the skill ${skill.name}`,
            'aria-pressed': String(!!skill.enabled),
        }, [text(skill.enabled ? 'on' : 'off')]);
        toggle.addEventListener('click', async (e) => {
            e.stopPropagation();
            await toggleSkill(skill.name, !skill.enabled);
        });

        const deleteBtn = el('button', {
            class: 'fp-tree-action danger',
            title: 'Delete skill',
            'aria-label': `Delete the skill ${skill.name}`,
        }, [text('\u00d7')]);
        deleteBtn.addEventListener('click', async (e) => {
            e.stopPropagation();
            await deleteSkill(skill.name);
        });

        const nameChildren = [
            text(skill.name),
            el('span', { class: 'fp-skill-version' }, [text(`v${skill.version}`)]),
        ];
        const pendingCount = skill.pending_proposals_count || 0;
        if (pendingCount > 0) {
            nameChildren.push(el('span', {
                class: 'fp-skill-pending-badge',
                title: `${pendingCount} pending proposal${pendingCount === 1 ? '' : 's'} — see banner above to review`,
            }, [text(`⚠ ${pendingCount} pending`)]));
        }
        if (skill.valid === false) {
            const issues = (skill.validation_issues || []).join('\n');
            nameChildren.push(el('span', {
                class: 'fp-skill-pending-badge',
                title: issues || 'Skill failed validation',
            }, [text('✗ broken')]));
        }
        item.appendChild(el('div', { class: 'fp-skill-header' }, [
            el('div', { class: 'fp-skill-name' }, nameChildren),
            el('div', { class: 'fp-skill-actions' }, [toggle, deleteBtn]),
        ]));

        item.appendChild(el('div', { class: 'fp-skill-desc' }, [text(skill.description)]));

        if (skill.tags && skill.tags.length > 0) {
            const tagsEl = el('div', { class: 'fp-skill-tags' });
            for (const tag of skill.tags.slice(0, 6)) {
                tagsEl.appendChild(el('span', { class: 'fp-skill-tag' }, [text(tag)]));
            }
            item.appendChild(tagsEl);
        }

        if (skill.performance && skill.performance.uses > 0) {
            const p = skill.performance;
            const perfText = p.failures > 0
                ? `${p.uses} uses · ⚠ ${p.failures} failure${p.failures !== 1 ? 's' : ''}`
                : `${p.uses} uses`;
            item.appendChild(el('div', {
                class: `fp-perf-line${p.failures > 0 ? ' fp-perf-warn' : ''}`,
            }, [text(perfText)]));
        }

        item.addEventListener('click', () => viewSkill(skill.name));
        listEl.appendChild(item);
    }
    _skillsListEl.appendChild(listEl);
}

async function viewSkill(name) {
    try {
        const data = await get(`/api/skills/${encodeURIComponent(name)}`);
        _state.currentFile = {
            path: name,
            content: data.raw_content || '',
            source: 'skill',
            type: 'text',
            name: 'SKILL.md',
            mtime: data.mtime ?? null,
            skillData: data,
        };
        _state.viewMode = 'viewer';
        renderSkills();
    } catch (e) {
        notify('error', `Could not open skill ${name}: ${e.message || e}`);
    }
}

function renderSkillProposalHistory(container, data) {
    const history = data.proposal_history || [];
    if (!history.length) return;
    const labels = { applied: 'Applied', auto_applied: 'Applied automatically', applying: 'Unfinished change', rolled_back: 'Rolled back' };
    const section = el('div', { class: 'fp-proposal-callout' });
    section.appendChild(el('div', { class: 'fp-proposal-callout-label' }, [text('Recent skill changes')]));
    for (const proposal of history) {
        const row = el('div', { class: 'fp-proposal-callout-row' }, [
            text(`${labels[proposal.status] || proposal.status} · ${proposal.section || 'Notes'}: ${proposal.problem || ''}`),
        ]);
        if (proposal.status !== 'rolled_back' && proposal.can_rollback) {
            const button = el('button', { class: 'fp-btn', type: 'button' }, [text('Roll back')]);
            button.addEventListener('click', async () => {
                button.disabled = true;
                try {
                    await post(`/api/skills/proposals/${encodeURIComponent(proposal.id)}/rollback`, {});
                    await viewSkill(data.name);
                } catch (error) {
                    notify('error', `Could not roll back: ${error.message || error}`);
                } finally {
                    button.disabled = false;
                }
            });
            row.appendChild(button);
        } else if (proposal.status !== 'rolled_back') {
            row.appendChild(el('span', {}, [text(' · Older change: restore its backup manually.')]));
        }
        section.appendChild(row);
    }
    container.appendChild(section);
}

function renderSkillViewer(container) {
    const file = _state.currentFile;
    if (!file || !file.skillData) return;
    const data = file.skillData;

    // Toolbar
    const backBtn = el('button', {
        class: 'fp-toolbar-back', title: 'Back', 'aria-label': 'Back to the skills list',
    }, [icon('arrow-left')]);
    backBtn.addEventListener('click', () => _backToTree(renderSkills));

    const editBtn = el('button', { class: 'fp-btn' }, [text('edit')]);
    editBtn.addEventListener('click', () => {
        _state.viewMode = 'editor';
        _state.originalContent = file.content;
        _state.dirty = false;
        renderSkills();
    });

    const toolbar = el('div', { class: 'fp-toolbar' }, [
        backBtn,
        el('span', { class: 'fp-toolbar-path' }, [text(data.name + '/SKILL.md')]),
        el('div', { class: 'fp-toolbar-actions' }, [editBtn]),
    ]);
    container.appendChild(toolbar);

    // Pending proposal callout (if this skill has a pending proposal being reviewed)
    const proposal = file.pendingProposal;
    if (proposal) {
        const callout = el('div', { class: 'fp-proposal-callout' });
        callout.appendChild(el('div', { class: 'fp-proposal-callout-label' }, [text('Skill Improvement Proposal')]));
        callout.appendChild(el('div', { class: 'fp-proposal-callout-row' }, [
            el('span', { class: 'fp-proposal-callout-key' }, [text('Problem: ')]),
            el('span', {}, [text(proposal.problem || '')]),
        ]));
        if (proposal.section) {
            callout.appendChild(el('div', { class: 'fp-proposal-callout-row' }, [
                el('span', { class: 'fp-proposal-callout-key' }, [text('Section: ')]),
                el('span', {}, [text(proposal.section)]),
            ]));
        }
        callout.appendChild(el('div', { class: 'fp-proposal-callout-row' }, [
            el('span', { class: 'fp-proposal-callout-key' }, [text('Suggestion: ')]),
        ]));
        callout.appendChild(el('div', { class: 'fp-proposal-callout-change' }, [text(proposal.proposed_change || '')]));

        const actions = el('div', { class: 'fp-proposal-callout-actions' });

        const editBtn = el('button', { class: 'fp-btn' }, [text('edit skill')]);
        editBtn.addEventListener('click', async () => {
            // Mark approved and open Monaco editor
            try {
                await post(`/api/skills/proposals/${proposal.id}/approve`, {});
            } catch (e) { /* non-fatal */ }
            _state.viewMode = 'editor';
            _state.originalContent = file.content;
            _state.dirty = false;
            renderSkills();
        });

        const applyBtn = el('button', { class: 'fp-btn primary', type: 'button' }, [text('apply')]);
        applyBtn.title = 'Insert the suggested change into this skill\'s SKILL.md under the referenced section. Re-run the skill to validate the fix.';
        applyBtn.addEventListener('click', async () => {
            const go = await confirmDanger({
                title: `Apply this change to ${proposal.skill_name}?`,
                body: [
                    `The suggested text is inserted into ${proposal.skill_name}/SKILL.md under `
                    + `${proposal.section ? `"${proposal.section}"` : 'a new section'}.`,
                    'Nothing re-runs automatically — invoke the skill again to see whether it helped. '
                    + 'The file stays editable here afterwards.',
                ],
                verb: 'Apply change',
                cancelLabel: 'Not now',
            });
            if (!go) return;
            try {
                const res = await post(`/api/skills/proposals/${proposal.id}/apply`, {});
                _pendingProposals = _pendingProposals.filter(p => p.id !== proposal.id);
                file.pendingProposal = null;
                const delta = (res.bytes_after || 0) - (res.bytes_before || 0);
                console.log(`[skills] proposal applied: +${delta} bytes into ${res.skill_md_path}`);
                // Reload the body and the recovery actions together.
                await loadSkills();
                await viewSkill(proposal.skill_name);
            } catch (e) {
                notify('error', `Could not apply the proposal: ${e.message || e}`);
            }
        });

        const rejectBtn = el('button', { class: 'fp-btn fp-btn-danger' }, [text('reject')]);
        rejectBtn.addEventListener('click', async () => {
            try {
                await post(`/api/skills/proposals/${proposal.id}/reject`, {});
                _pendingProposals = _pendingProposals.filter(p => p.id !== proposal.id);
                file.pendingProposal = null;
                renderSkills();
            } catch (e) {
                notify('error', `Could not reject the proposal: ${e.message || e}`);
            }
        });

        actions.appendChild(editBtn);
        actions.appendChild(applyBtn);
        actions.appendChild(rejectBtn);
        callout.appendChild(actions);
        container.appendChild(callout);
    }

    renderSkillProposalHistory(container, data);

    // Skill info card
    const info = el('div', { class: 'fp-skill-info' });
    info.appendChild(el('div', { class: 'fp-skill-info-name' }, [text(data.name)]));
    info.appendChild(el('div', { class: 'fp-skill-desc' }, [text(data.description)]));

    if (data.tags && data.tags.length > 0) {
        const tagsEl = el('div', { class: 'fp-skill-tags' });
        for (const tag of data.tags) {
            tagsEl.appendChild(el('span', { class: 'fp-skill-tag' }, [text(tag)]));
        }
        info.appendChild(tagsEl);
    }

    // Resources summary
    const res = data.resources || {};
    const resParts = [];
    if (res.scripts) resParts.push(`${res.scripts.length} scripts`);
    if (res.references) resParts.push(`${res.references.length} references`);
    if (res.assets) resParts.push(`${res.assets.length} assets`);
    if (resParts.length > 0) {
        info.appendChild(el('div', { class: 'fp-skill-resources' }, [text(resParts.join(' \u00b7 '))]));
    }

    container.appendChild(info);

    // Instructions content (rendered as markdown)
    if (data.instructions) {
        const viewer = el('div', { class: 'fp-viewer' });
        const contentWrap = el('div', { class: 'fp-viewer-md' });
        contentWrap.appendChild(renderMarkdown(data.instructions));
        viewer.appendChild(contentWrap);
        container.appendChild(viewer);
    }
}

function renderSkillEditor(container) {
    const file = _state.currentFile;
    if (!file) return;

    // Toolbar
    const backBtn = el('button', {
        class: 'fp-toolbar-back', title: 'Back', 'aria-label': 'Back to the skill, discarding unsaved changes',
    }, [icon('arrow-left')]);
    backBtn.addEventListener('click', () => {
        if (!guardDirty(() => backBtn.click())) return;
        disposeActiveEditor();
        _state.viewMode = 'viewer';
        _state.dirty = false;
        renderSkills();
    });

    const saveBtn = el('button', { class: 'fp-btn save-btn', disabled: true }, [text('save')]);
    saveBtn.addEventListener('click', () => { if (_state.dirty) saveSkill(container); });

    const cancelBtn = el('button', { class: 'fp-btn' }, [text('cancel')]);
    cancelBtn.addEventListener('click', () => {
        if (!guardDirty(() => cancelBtn.click())) return;
        disposeActiveEditor();
        _state.viewMode = 'viewer';
        _state.dirty = false;
        renderSkills();
    });

    const pathLabel = el('span', { class: 'fp-toolbar-path' }, [text(`${file.path}/SKILL.md`)]);

    const toolbar = el('div', { class: 'fp-toolbar' }, [
        backBtn,
        pathLabel,
        el('div', { class: 'fp-toolbar-actions' }, [saveBtn, cancelBtn]),
    ]);
    container.appendChild(toolbar);

    const statusEl = el('div', { class: 'fp-editor-status' }, [text('Ready')]);
    const editorWrap = el('div', { class: 'fp-editor' });
    const editorHost = el('div', { class: 'fp-editor-host' });
    editorWrap.appendChild(editorHost);
    editorWrap.appendChild(statusEl);
    container.appendChild(editorWrap);

    function onDirtyChange(dirty) {
        _state.dirty = dirty;
        saveBtn.disabled = !dirty;
        saveBtn.className = `fp-btn save-btn${dirty ? ' dirty' : ''}`;
        statusEl.className = `fp-editor-status${dirty ? ' dirty' : ''}`;
        statusEl.textContent = dirty ? 'Modified' : 'Ready';
        pathLabel.textContent = dirty ? `\u25CF ${file.path}/SKILL.md` : `${file.path}/SKILL.md`;
    }

    createCodeEditor(editorHost, file.content, 'markdown', (value) => {
        onDirtyChange(value !== _state.originalContent);
    }).then(inst => {
        _activeEditor = inst;
        inst.addSaveCommand(() => saveSkill(container));
        inst.focus();
    });

    editorHost.addEventListener('keydown', (e) => {
        if (e.key === 's' && (e.ctrlKey || e.metaKey)) {
            e.preventDefault();
            saveSkill(container);
        }
    });
}

// Reload half of a SKILL.md conflict — same contract as the workspace one.
async function _reloadSkillFile(container) {
    const file = _state.currentFile;
    if (!file) return;
    const statusEl = container.querySelector('.fp-editor-status');
    try {
        const data = await get(`/api/skills/${encodeURIComponent(file.path)}`);
        file.content = data.raw_content || '';
        file.mtime = data.mtime ?? null;
        file.skillData = data;
        _state.originalContent = file.content;
        _state.dirty = false;
        renderSkills();
    } catch (e) {
        if (statusEl) {
            statusEl.className = 'fp-editor-status error';
            statusEl.textContent = `Reload failed: ${e.message}`;
        }
        notify('error', `Could not reload ${file.path}/SKILL.md: ${e.message}`);
    }
}

async function saveSkill(container, { force = false } = {}) {
    const file = _state.currentFile;
    if (!file || !_activeEditor) return;

    const statusEl = container.querySelector('.fp-editor-status');
    const saveBtn = container.querySelector('.save-btn');
    const pathLabel = container.querySelector('.fp-toolbar-path');
    const content = _activeEditor.getValue();

    if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = 'saving\u2026'; }
    if (statusEl) { statusEl.className = 'fp-editor-status'; statusEl.textContent = 'Saving\u2026'; }

    try {
        const body = { content };
        if (!force && file.mtime != null) body.base_mtime = file.mtime;
        const resp = await fetch(`/api/skills/${encodeURIComponent(file.path)}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json', ..._authHdr() },
            body: JSON.stringify(body),
        });
        if (resp.status === 409) {
            let payload = {};
            try { payload = await resp.json(); } catch { /* body is optional */ }
            // Same rule as the workspace and memory editors: report the disk
            // version, never adopt it as this draft's base. (S05)
            file.diskMtime = payload.mtime ?? null;
            if (statusEl) {
                statusEl.className = 'fp-editor-status error';
                statusEl.textContent = 'Changed on disk';
            }
            _showSaveConflict(container, {
                onReload: () => _reloadSkillFile(container),
                onOverwrite: () => saveSkill(container, { force: true }),
            });
            return;
        }
        if (!resp.ok) throw new Error(`Save failed: ${resp.statusText}`);
        const saved = await resp.json().catch(() => ({}));
        if (saved.mtime != null) file.mtime = saved.mtime;

        file.content = content;
        _state.originalContent = content;
        _state.dirty = false;

        if (saveBtn) { saveBtn.className = 'fp-btn save-btn'; saveBtn.textContent = 'save'; }
        if (pathLabel) pathLabel.textContent = `${file.path}/SKILL.md`;
        if (statusEl) {
            statusEl.className = 'fp-editor-status saved';
            statusEl.textContent = 'Saved';
            setTimeout(() => {
                statusEl.className = 'fp-editor-status';
                statusEl.textContent = 'Ready';
            }, 1500);
        }
    } catch (e) {
        if (saveBtn) { saveBtn.disabled = false; saveBtn.className = 'fp-btn save-btn dirty'; saveBtn.textContent = 'save'; }
        if (statusEl) {
            statusEl.className = 'fp-editor-status error';
            statusEl.textContent = `Error: ${e.message}`;
        }
    }
}

async function toggleSkill(name, enabled) {
    try {
        const resp = await fetch(`/api/skills/${encodeURIComponent(name)}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ..._authHdr() },
            body: JSON.stringify({ enabled }),
        });
        // fetch() only rejects on a network error, so a 404/500 used to leave
        // the toggle looking flipped after a reload that quietly undid it.
        if (!resp.ok) throw new Error(await _errorDetail(resp));
        await loadSkills();
    } catch (e) {
        notify('error', `Could not ${enabled ? 'enable' : 'disable'} ${name}: ${e.message || e}`);
        await loadSkills();
    }
}

async function deleteSkill(name) {
    const go = await confirmDanger({
        title: `Delete the skill "${name}"?`,
        body: [
            `Its whole directory under data/skills/ goes — SKILL.md, scripts, references, assets.`,
            'The agent stops being able to invoke it. This cannot be undone; disabling it instead '
            + 'takes it out of consideration and keeps the files.',
        ],
        verb: 'Delete skill',
        cancelLabel: 'Keep it',
    });
    if (!go) return;
    try {
        await del(`/api/skills/${encodeURIComponent(name)}`);
        if (_state.currentFile?.path === name) {
            _state.currentFile = null;
            _state.viewMode = 'tree';
        }
        await loadSkills();
    } catch (e) {
        notify('error', `Could not delete skill ${name}: ${e.message || e}`);
    }
}

// ---------------------------------------------------------------------------
// Resize
// ---------------------------------------------------------------------------

function initResize(handle) {
    let startX = 0;
    let startWidth = 0;
    let dragging = false;

    // Pointer events, so one listener serves a mouse, a finger and a pencil.
    // The compact tier makes the panel full-screen: no edge to drag there.
    // On a docked tablet the handle is a 24px strip with a grip (touch.css).
    handle.addEventListener('pointerdown', (e) => {
        if (isCompact() || (e.pointerType === 'mouse' && e.button !== 0)) return;
        e.preventDefault();
        dragging = true;
        startX = e.clientX;
        startWidth = _panel.offsetWidth;
        // Capture, so a finger that outruns the strip keeps reporting here.
        try { handle.setPointerCapture(e.pointerId); } catch { /* pointer gone */ }
        handle.classList.add('dragging');
        document.body.classList.add('fp-resizing');
    });
    handle.addEventListener('pointermove', (e) => {
        if (!dragging) return;
        const delta = startX - e.clientX;
        const newWidth = Math.round(Math.min(
            Math.max(MIN_WIDTH, startWidth + delta),
            window.innerWidth * 0.6
        ));
        _panel.style.width = newWidth + 'px';
        _state.width = newWidth;
    });
    const endDrag = (e) => {
        if (!dragging) return;
        dragging = false;
        try { if (handle.hasPointerCapture(e.pointerId)) handle.releasePointerCapture(e.pointerId); } catch { /* gone */ }
        // The stylesheet's min/max may have held the panel short of the
        // number asked for; store what is actually on screen. Read it while
        // body.fp-resizing still turns the width transition off: once the
        // class goes, the last inline width would animate in and this read
        // would catch it halfway.
        _state.width = Math.round(_panel.offsetWidth) || _state.width;
        handle.classList.remove('dragging');
        document.body.classList.remove('fp-resizing');
        saveState();
    };
    handle.addEventListener('pointerup', endDrag);
    handle.addEventListener('pointercancel', endDrag);
    // Safari before pointer-capture-aware touch-action: stop the page
    // scrolling under a drag that started on the strip.
    handle.addEventListener('touchmove', (e) => { if (dragging) e.preventDefault(); }, { passive: false });

    // Double-click resets to default
    handle.addEventListener('dblclick', () => {
        _state.width = DEFAULT_WIDTH;
        _panel.style.width = DEFAULT_WIDTH + 'px';
        saveState();
    });
}

// ---------------------------------------------------------------------------
// Jobs tab
// ---------------------------------------------------------------------------

async function loadJobs() {
    if (_jobRenderTimer) { clearTimeout(_jobRenderTimer); _jobRenderTimer = null; }
    clearElapsedTimers();
    renderJobs();
}

async function renderJobs() {
    const container = document.getElementById('fp-jobs');
    if (!container) return;
    clear(container);

    container.appendChild(_buildTabDesc(
        'Scheduled tasks and agent run history.',
        'Scheduled jobs run the agent on a cron schedule without user input. Active shows currently running worker sessions. History records past runs — open any entry to browse its full transcript.',
    ));

    // Live snooze activity line — fed by snooze.activity SSE events (which
    // previously reached the browser and were discarded). Surfaces dream,
    // RLM run cleanup, and the other idle-time activities.
    if (_lastSnoozeActivity && _lastSnoozeActivity.detail) {
        container.appendChild(el('div', { class: 'fp-snooze-activity' }, [
            el('span', { class: 'fp-snooze-activity-icon' }, [icon('moon', { size: 12 })]),
            text(` Snooze: ${_lastSnoozeActivity.detail}`),
        ]));
    }

    // Search input (filters visible items across all sub-tabs)
    const jobSearch = el('input', {
        class: 'fp-search-input',
        type: 'text',
        placeholder: 'Filter jobs…',
        value: _jobsSearchQuery,
    });
    jobSearch.addEventListener('input', () => {
        _jobsSearchQuery = jobSearch.value.trim();
        if (_jobsSearchTimer) clearTimeout(_jobsSearchTimer);
        _jobsSearchTimer = setTimeout(_refreshJobsContent, 200);
    });
    container.appendChild(el('div', { class: 'fp-search-bar' }, [jobSearch]));

    // Sub-tab bar
    const subTabs = [
        { key: 'scheduled', label: 'Scheduled' },
        { key: 'active', label: 'Active' },
        { key: 'history', label: 'History' },
    ];

    const subTabBar = el('div', { class: 'fp-jobs-subtabs' });
    for (const st of subTabs) {
        const btn = el('button', {
            class: `fp-jobs-subtab${st.key === _jobsSubTab ? ' active' : ''}`,
        }, [text(st.label)]);
        btn.addEventListener('click', () => {
            _jobsSubTab = st.key;
            clearElapsedTimers();
            renderJobs();
        });
        subTabBar.appendChild(btn);
    }

    const refreshBtn = el('button', {
        class: 'fp-icon-btn', title: 'Refresh', 'aria-label': 'Refresh the jobs list',
    }, [icon('refresh')]);
    refreshBtn.addEventListener('click', () => loadJobs());

    const subTabRow = el('div', { class: 'fp-jobs-header-row' }, [subTabBar, refreshBtn]);
    container.appendChild(subTabRow);

    // Stable content wrapper — updated in-place by _refreshJobsContent
    _jobsContentEl = el('div', { class: 'fp-jobs-content' });
    container.appendChild(_jobsContentEl);

    await _refreshJobsContent();
}

async function _refreshJobsContent() {
    if (!_jobsContentEl) return;
    clear(_jobsContentEl);
    _jobsContentEl.appendChild(el('div', { class: 'jobs-empty' }, [text('Loading...')]));

    try {
        const builders = { active: buildActiveTab, scheduled: buildScheduledTab, history: buildHistoryTab };
        const built = await builders[_jobsSubTab]();
        clear(_jobsContentEl);

        // Apply text filter to .jobs-item elements if a query is active
        if (_jobsSearchQuery) {
            const q = _jobsSearchQuery.toLowerCase();
            built.querySelectorAll('.jobs-item').forEach(item => {
                const matches = item.textContent.toLowerCase().includes(q);
                item.style.display = matches ? '' : 'none';
            });
        }

        _jobsContentEl.appendChild(built);
    } catch (e) {
        clear(_jobsContentEl);
        _jobsContentEl.appendChild(el('div', { class: 'jobs-empty' }, [text(`Error: ${e.message}`)]));
    }
}

function _onJobEvent(e) {
    // Track live snooze activity regardless of which tab is visible, so the
    // banner is current the moment the jobs tab renders.
    const { type, data } = e?.detail || {};
    if (type === 'snooze.activity') _lastSnoozeActivity = data || null;
    else if (type === 'snooze.done' || type === 'snooze.start') _lastSnoozeActivity = null;

    if (_state.tab !== 'jobs') return;
    const container = document.getElementById('fp-jobs');
    if (!container) return;
    // Don't destroy in-progress edit forms
    if (container.querySelector('.jobs-edit-form')) return;
    // Don't destroy add form with dirty inputs
    const addForm = container.querySelector('.jobs-add-form');
    if (addForm) {
        const inputs = addForm.querySelectorAll('input, textarea');
        if ([...inputs].some(i => i.value.trim() !== '')) return;
    }
    // Debounce: coalesce rapid SSE bursts (snooze.activity, job.started, etc.)
    // into a single render — prevents visible flicker on the jobs panel.
    if (_jobRenderTimer) clearTimeout(_jobRenderTimer);
    _jobRenderTimer = setTimeout(() => renderJobs(), 150);
}

// ---------------------------------------------------------------------------
// Tab description — shared helper used by all tabs
// ---------------------------------------------------------------------------

// An empty state that says what is missing AND what to do about it. "No
// skills installed" and "Empty directory" leave a reader at a dead end: they
// describe a state and offer no way out of it. One sentence, then the next
// action — as a real button wherever there is one to press. (F11)
function _emptyState(sentence, action = null) {
    const kids = [el('div', { class: 'fp-empty-line' }, [text(sentence)])];
    if (action) {
        const btn = el('button', {
            class: 'btn btn--secondary btn--sm',
            type: 'button',
        }, [text(action.label)]);
        btn.addEventListener('click', action.onClick);
        kids.push(btn);
    }
    return el('div', { class: 'fp-empty' }, kids);
}

function _buildTabDesc(brief, full) {
    let open = false;
    const fullEl = el('div', { class: 'fp-tab-desc-full' }, [text(full)]);
    const toggle = el('button', { class: 'fp-tab-desc-toggle' }, [text('more \u203a')]);
    toggle.addEventListener('click', () => {
        open = !open;
        fullEl.classList.toggle('open', open);
        toggle.textContent = open ? 'less \u2039' : 'more \u203a';
    });
    return el('div', { class: 'fp-tab-desc' }, [
        el('div', { class: 'fp-tab-desc-brief' }, [
            el('span', {}, [text(brief)]),
            toggle,
        ]),
        fullEl,
    ]);
}

// ---------------------------------------------------------------------------
// Tools tab
// ---------------------------------------------------------------------------

async function loadTools() {
    try {
        const [toolsData, settingsData] = await Promise.all([
            get('/api/tools'),
            get('/api/settings'),
        ]);
        _tools = toolsData.tools || [];
        _autoApproveDangerous = settingsData.auto_approve_dangerous || false;
    } catch {
        _tools = [];
        _autoApproveDangerous = false;
    }
    renderTools();
}

function renderTools() {
    const container = document.getElementById('fp-tools');
    if (!container) return;
    clear(container);

    // Header
    const refreshBtn = el('button', {
        class: 'fp-icon-btn', title: 'Refresh', 'aria-label': 'Refresh the tools list',
    }, [icon('refresh')]);
    refreshBtn.addEventListener('click', loadTools);

    const sortSelect = el('select', {
        class: 'fp-ws-sort', title: 'Sort tools by…', 'aria-label': 'Sort tools by',
    }, [
        el('option', { value: 'name',     ...(_toolsSortBy === 'name'     ? { selected: '' } : {}) }, [text('Name')]),
        el('option', { value: 'safety',   ...(_toolsSortBy === 'safety'   ? { selected: '' } : {}) }, [text('Safety')]),
        el('option', { value: 'category', ...(_toolsSortBy === 'category' ? { selected: '' } : {}) }, [text('Category')]),
        el('option', { value: 'status',   ...(_toolsSortBy === 'status'   ? { selected: '' } : {}) }, [text('Status')]),
        el('option', { value: 'uses',     ...(_toolsSortBy === 'uses'     ? { selected: '' } : {}) }, [text('Uses')]),
        el('option', { value: 'failures', ...(_toolsSortBy === 'failures' ? { selected: '' } : {}) }, [text('Failures')]),
    ]);
    sortSelect.addEventListener('change', () => {
        _toolsSortBy = sortSelect.value;
        _renderToolsFiltered();
    });

    const enabledCount = _tools.filter(t => t.enabled).length;
    container.appendChild(el('div', { class: 'fp-section-header' }, [
        el('div', {}, [
            el('span', { class: 'fp-section-label' }, [text('Tools')]),
            el('div', { class: 'fp-section-sub' }, [text(
                `${_tools.length} registered · ${enabledCount} enabled`,
            )]),
        ]),
        el('div', { class: 'fp-section-actions' }, [sortSelect, refreshBtn]),
    ]));
    container.appendChild(_buildTabDesc(
        'Registered capabilities the agent can call during a turn.',
        'Tools are the agent\'s hands — file operations, shell commands, web access, memory, orchestration, and more. Disable to remove a tool from the active schema without deleting it. Adjust the safety level to control whether the dangerous-tool gate applies.',
    ));

    // Run Dangerously banner — shown when auto_approve_dangerous is on
    if (_autoApproveDangerous) {
        const tip = el('div', { class: 'fp-danger-banner-tip' }, [
            el('strong', {}, [text('Run Dangerously is ON')]),
            el('br', {}),
            text(
                'All dangerous-tool approvals are bypassed. Shell commands, file writes, and ' +
                'web requests execute without confirmation in every session, including workers ' +
                'and cron jobs. Click to open Security settings.'
            ),
        ]);
        const helpBtn = el('button', { class: 'fp-danger-banner-help', 'aria-label': 'More info' }, [text('?')]);
        const banner = el('div', { class: 'fp-danger-mode-banner' }, [
            el('div', { class: 'fp-danger-banner-inner' }, [
                el('span', { class: 'fp-danger-banner-icon' }, [icon('warning', { size: 15 })]),
                el('span', { class: 'fp-danger-banner-text' }, [
                    text('Run Dangerously mode is enabled — all tool approvals are bypassed'),
                ]),
                el('span', { class: 'fp-danger-banner-help-wrap' }, [helpBtn, tip]),
            ]),
        ]);
        banner.addEventListener('click', (e) => {
            // ? button shows tooltip via CSS hover — clicking it shouldn't open settings
            if (e.target === helpBtn || helpBtn.contains(e.target)) return;
            openSettings({ tab: 'security' });
        });
        container.appendChild(banner);
    }

    // Search
    const searchInput = el('input', {
        class: 'fp-search-input',
        type: 'text',
        placeholder: 'Search tools…',
        value: _toolsSearchQuery,
    });
    searchInput.addEventListener('input', () => {
        _toolsSearchQuery = searchInput.value.trim();
        if (_toolsSearchTimer) clearTimeout(_toolsSearchTimer);
        // Update the list in-place: don't call renderTools() which would destroy
        // the search input and steal focus on every keystroke.
        _toolsSearchTimer = setTimeout(_renderToolsFiltered, 150);
    });
    container.appendChild(el('div', { class: 'fp-search-bar' }, [searchInput]));

    // Stable wrapper for the filtered list — only this gets cleared on re-filter.
    _toolsListEl = el('div', {});
    container.appendChild(_toolsListEl);
    _renderToolsFiltered();
}

function _renderToolsFiltered() {
    if (!_toolsListEl) return;
    clear(_toolsListEl);

    const q = _toolsSearchQuery.toLowerCase();
    const safetyOrder = { dangerous: 0, caution: 1, safe: 2 };
    let visible = q
        ? _tools.filter(t =>
            t.name.toLowerCase().includes(q) ||
            (t.description || '').toLowerCase().includes(q) ||
            (t.category || '').toLowerCase().includes(q) ||
            (t.tags || []).some(tag => tag.toLowerCase().includes(q))
          )
        : [..._tools];
    visible.sort((a, b) => {
        if (_toolsSortBy === 'safety') {
            const d = (safetyOrder[a.safety_level] ?? 3) - (safetyOrder[b.safety_level] ?? 3);
            return d !== 0 ? d : a.name.localeCompare(b.name);
        }
        if (_toolsSortBy === 'category') {
            const d = (a.category || '').localeCompare(b.category || '');
            return d !== 0 ? d : a.name.localeCompare(b.name);
        }
        if (_toolsSortBy === 'status') {
            if (a.enabled !== b.enabled) return a.enabled ? -1 : 1;
            return a.name.localeCompare(b.name);
        }
        if (_toolsSortBy === 'uses' || _toolsSortBy === 'failures') {
            // Descending — the most-used / most-failing tools are the ones
            // worth looking at; never-observed tools sink to the bottom.
            const key = _toolsSortBy === 'uses' ? 'uses' : 'failures';
            const d = (b.performance?.[key] || 0) - (a.performance?.[key] || 0);
            return d !== 0 ? d : a.name.localeCompare(b.name);
        }
        return a.name.localeCompare(b.name);
    });

    if (visible.length === 0) {
        _toolsListEl.appendChild(q
            ? _emptyState(
                `No tool matches "${_toolsSearchQuery}".`,
                { label: 'Clear the search', onClick: () => { _toolsSearchQuery = ''; renderTools(); } },
            )
            : _emptyState(
                'No tools registered — the registry loads at startup, so an empty list usually '
                + 'means the server is still coming up.',
                { label: 'Reload', onClick: loadTools },
            ));
        return;
    }

    const listEl = el('div', { class: 'fp-skills-list' });
    for (const tool of visible) {
        const item = el('div', { class: `fp-skill-item${tool.enabled ? '' : ' disabled'}` });

        // Toggle
        const toggle = el('button', {
            class: `fp-skill-toggle${tool.enabled ? ' on' : ''}`,
            title: tool.enabled ? 'Disable tool' : 'Enable tool',
            'aria-label': `${tool.enabled ? 'Disable' : 'Enable'} the tool ${tool.name}`,
            'aria-pressed': String(!!tool.enabled),
        }, [text(tool.enabled ? 'on' : 'off')]);
        toggle.addEventListener('click', async (e) => {
            e.stopPropagation();
            try {
                const resp = await fetch('/api/tools/toggle', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', ..._authHdr() },
                    body: JSON.stringify({ name: tool.name, enabled: !tool.enabled }),
                });
                if (!resp.ok) throw new Error(await _errorDetail(resp));
                await loadTools();
            } catch (err) {
                notify('error', `Could not ${tool.enabled ? 'disable' : 'enable'} ${tool.name}: ${err.message || err}`);
                await loadTools();
            }
        });

        // Safety level select
        const level = tool.safety_level || 'safe';
        // The value to fall back to when a change is rejected — the last one
        // the server actually acknowledged, not the one this row rendered with.
        let acceptedLevel = level;
        const safetySelect = el('select', {
            class: `fp-tool-safety sl-${level}`,
            title: 'Safety level — controls whether auto_approve_dangerous gate applies',
            'aria-label': `Safety level for ${tool.name}`,
        });
        for (const lvl of ['safe', 'caution', 'dangerous']) {
            const opt = el('option', { value: lvl }, [text(lvl)]);
            if (lvl === level) opt.selected = true;
            safetySelect.appendChild(opt);
        }
        // A rejected change used to repaint the colour but leave the select
        // showing the level the user picked — the UI claiming a safety level
        // the server never took. Put the VALUE back too. (F1/S8)
        const revertSafety = (why) => {
            safetySelect.value = acceptedLevel;
            safetySelect.className = `fp-tool-safety sl-${acceptedLevel}`;
            notify('error', `Safety level for ${tool.name} not changed: ${why}`);
        };
        safetySelect.addEventListener('change', async (e) => {
            e.stopPropagation();
            const newLevel = e.target.value;
            safetySelect.className = `fp-tool-safety sl-${newLevel}`;
            try {
                const res = await fetch('/api/tools/set-safety', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', ..._authHdr() },
                    body: JSON.stringify({ name: tool.name, safety_level: newLevel }),
                });
                if (!res.ok) { revertSafety(await _errorDetail(res)); return; }
                const data = await res.json().catch(() => ({}));
                if (data.error) { revertSafety(String(data.error)); return; }
                acceptedLevel = newLevel;
            } catch (err) {
                revertSafety(err.message || String(err));
            }
        });

        // Category badge
        const catBadge = tool.category
            ? el('span', { class: 'fp-skill-version' }, [text(tool.category)])
            : null;

        item.appendChild(el('div', { class: 'fp-skill-header' }, [
            el('div', { class: 'fp-skill-name' }, [
                text(tool.name),
                ...(catBadge ? [catBadge] : []),
            ]),
            el('div', { class: 'fp-skill-actions' }, [safetySelect, toggle]),
        ]));

        // Description
        if (tool.description) {
            item.appendChild(el('div', { class: 'fp-skill-desc' }, [text(tool.description)]));
        }

        // Tags
        if (tool.tags && tool.tags.length > 0) {
            const tagsEl = el('div', { class: 'fp-skill-tags' });
            for (const tag of tool.tags.slice(0, 6)) {
                tagsEl.appendChild(el('span', { class: 'fp-skill-tag' }, [text(tag)]));
            }
            item.appendChild(tagsEl);
        }

        // Performance indicator
        if (tool.performance && tool.performance.uses > 0) {
            const p = tool.performance;
            const perfText = p.failures > 0
                ? `${p.uses} uses · ⚠ ${p.failures} failure${p.failures !== 1 ? 's' : ''}`
                : `${p.uses} uses`;
            item.appendChild(el('div', {
                class: `fp-perf-line${p.failures > 0 ? ' fp-perf-warn' : ''}`,
            }, [text(perfText)]));
        }

        listEl.appendChild(item);
    }
    _toolsListEl.appendChild(listEl);
}

// ---------------------------------------------------------------------------
// MCP tab — external tool servers (Model Context Protocol)
// ---------------------------------------------------------------------------

let _mcpData = null;
let _mcpShowAdd = false;
let _mcpBusy = false;
let _mcpDraft = '';          // form text survives re-renders (status refreshes)
let _mcpEditTarget = null;   // server name when the form is editing, null = adding
let _mcpFormJustOpened = false;
let _mcpRefreshTimer = null;

async function loadMcp() {
    try {
        _mcpData = await get('/api/mcp/servers');
    } catch {
        _mcpData = null;
    }
    renderMcp();
}

const _MCP_STATUS_META = {
    ready:      { cls: 'ok',   label: 'connected' },
    connecting: { cls: 'wait', label: 'connecting…' },
    idle:       { cls: 'wait', label: 'idle (suspended)' },
    degraded:   { cls: 'err',  label: 'unreachable' },
    disabled:   { cls: 'off',  label: 'disabled' },
    stopped:    { cls: 'off',  label: 'stopped' },
    offline:    { cls: 'off',  label: 'offline (MCP disabled)' },
};

function renderMcp() {
    const container = document.getElementById('fp-mcp');
    if (!container) return;
    clear(container);

    const refreshBtn = el('button', {
        class: 'fp-icon-btn', title: 'Refresh', 'aria-label': 'Refresh the MCP server list',
    }, [icon('refresh')]);
    refreshBtn.addEventListener('click', loadMcp);
    const addBtn = el('button', {
        class: 'fp-icon-btn', title: 'Add server', 'aria-label': 'Add an MCP server',
    }, [icon('plus')]);
    addBtn.addEventListener('click', () => {
        if (_mcpShowAdd && _mcpEditTarget === null) {
            _mcpShowAdd = false;                    // toggle a plain add form closed
        } else {
            _mcpShowAdd = true;                     // (re)open as a fresh add
            if (_mcpEditTarget !== null) _mcpDraft = '';
            _mcpEditTarget = null;
            _mcpFormJustOpened = true;
        }
        renderMcp();
    });

    const servers = _mcpData?.servers || [];
    // A connecting server settles within seconds — refresh once on its own
    // instead of making the user hammer the refresh button.
    if (_mcpRefreshTimer) { clearTimeout(_mcpRefreshTimer); _mcpRefreshTimer = null; }
    if (servers.some(s => s.status === 'connecting') && _state.tab === 'mcp') {
        _mcpRefreshTimer = setTimeout(() => { _mcpRefreshTimer = null; loadMcp(); }, 3000);
    }
    const connected = servers.filter(s => s.status === 'ready').length;
    container.appendChild(el('div', { class: 'fp-section-header' }, [
        el('div', {}, [
            el('span', {
                class: 'fp-section-label',
                title: 'Model Context Protocol servers',
            }, [text('Servers (MCP)')]),
            el('div', { class: 'fp-section-sub' }, [text(
                _mcpData ? `${servers.length} configured · ${connected} connected` : 'unavailable',
            )]),
        ]),
        el('div', { class: 'fp-section-actions' }, [addBtn, refreshBtn]),
    ]));
    container.appendChild(_buildTabDesc(
        'External tool servers speaking the Model Context Protocol.',
        'Each connected server\'s tools register as mcp_<server>_<tool> and show up in the Tools ' +
        'tab with the normal enable/safety controls. Paste a standard mcpServers config from ' +
        'Claude Code, Cursor, or VS Code — it works verbatim. Secrets belong in .env, referenced ' +
        'as "${VAR}", never pasted into the config.',
    ));

    if (_mcpData && _mcpData.mcp_enabled === false) {
        const banner = el('div', { class: 'fp-danger-mode-banner' }, [
            el('div', { class: 'fp-danger-banner-inner' }, [
                el('span', { class: 'fp-danger-banner-icon' }, [icon('ban', { size: 15 })]),
                el('span', { class: 'fp-danger-banner-text' }, [
                    text('MCP is disabled — servers will not connect. Click to open Settings.'),
                ]),
            ]),
        ]);
        banner.addEventListener('click', () => openSettings());
        container.appendChild(banner);
    }

    if (_mcpShowAdd) container.appendChild(_buildMcpAddForm());

    if (!_mcpData) {
        container.appendChild(_emptyState(
            'Could not read the MCP status — the server may still be starting.',
            { label: 'Try again', onClick: loadMcp },
        ));
        return;
    }
    if (servers.length === 0) {
        container.appendChild(_emptyState(
            'No servers configured — add one by pasting a standard mcpServers config, '
            + 'or ask the agent to run mcp_add_server.',
            {
                label: 'Add a server',
                onClick: () => { _mcpShowAdd = true; _mcpEditTarget = null; _mcpFormJustOpened = true; renderMcp(); },
            },
        ));
        return;
    }

    const listEl = el('div', { class: 'fp-skills-list' });
    for (const s of servers) listEl.appendChild(_buildMcpServerItem(s));
    container.appendChild(listEl);
}

function _buildMcpServerItem(s) {
    const meta = _MCP_STATUS_META[s.status] || { cls: 'off', label: s.status };
    const item = el('div', { class: `fp-skill-item${s.enabled ? '' : ' disabled'}` });

    const toggle = el('button', {
        class: `fp-skill-toggle${s.enabled ? ' on' : ''}`,
        title: s.enabled ? 'Disable server (unregisters its tools)' : 'Enable server',
        'aria-label': `${s.enabled ? 'Disable' : 'Enable'} the MCP server ${s.name}`,
        'aria-pressed': String(!!s.enabled),
    }, [text(s.enabled ? 'on' : 'off')]);
    toggle.addEventListener('click', async (e) => {
        e.stopPropagation();
        if (_mcpBusy) return;
        _mcpBusy = true;
        try { await post(`/api/mcp/servers/${encodeURIComponent(s.name)}/toggle`, { enabled: !s.enabled }); }
        catch (err) { notify('error', `Could not ${s.enabled ? 'disable' : 'enable'} ${s.name}: ${err.message || err}`); }
        _mcpBusy = false;
        await loadMcp();
    });

    const editBtn = el('button', {
        class: 'fp-icon-btn', title: 'Edit server config',
        'aria-label': `Edit the config for ${s.name}`,
    }, [icon('edit')]);
    editBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const cfg = _mcpData?.configs?.[s.name];
        if (!cfg) return;
        _mcpEditTarget = s.name;
        _mcpDraft = JSON.stringify({ mcpServers: { [s.name]: cfg } }, null, 2);
        _mcpShowAdd = true;
        _mcpFormJustOpened = true;
        renderMcp();
    });

    const reloadBtn = el('button', {
        class: 'fp-icon-btn', title: 'Reconnect + re-discover tools',
        'aria-label': `Reconnect ${s.name} and re-discover its tools`,
    }, [icon('refresh')]);
    reloadBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        if (_mcpBusy) return;
        _mcpBusy = true;
        reloadBtn.textContent = '…';
        try { await post(`/api/mcp/servers/${encodeURIComponent(s.name)}/reload`, {}); }
        catch (err) { notify('error', `Could not reconnect ${s.name}: ${err.message || err}`); }
        _mcpBusy = false;
        await loadMcp();
    });

    const delBtn = el('button', {
        class: 'fp-icon-btn', title: 'Remove server',
        'aria-label': `Remove the MCP server ${s.name}`,
    }, [icon('x')]);
    delBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const tools = s.tool_count || 0;
        const go = await confirmDanger({
            title: `Remove the server "${s.name}"?`,
            body: [
                tools
                    ? `Its ${tools} tool${tools === 1 ? '' : 's'} are unregistered immediately; the agent `
                      + 'can no longer call them.'
                    : 'Its entry is deleted and any tools it registered are unregistered.',
                'The config is removed from data/mcp_servers.json — you would have to paste it again. '
                + 'Disabling the server instead keeps the config and just stops it.',
            ],
            verb: 'Remove server',
            cancelLabel: 'Keep it',
        });
        if (!go) return;
        try { await del(`/api/mcp/servers/${encodeURIComponent(s.name)}`); }
        catch (err) { notify('error', `Could not remove ${s.name}: ${err.message || err}`); }
        await loadMcp();
    });

    item.appendChild(el('div', { class: 'fp-skill-header' }, [
        el('div', { class: 'fp-skill-name' }, [
            el('span', { class: `fp-mcp-dot ${meta.cls}`, title: meta.label }),
            text(s.name),
            el('span', { class: 'fp-skill-version' }, [text(s.transport)]),
            el('span', { class: 'fp-skill-version' }, [text(`safety: ${s.safety}`)]),
        ]),
        el('div', { class: 'fp-skill-actions' }, [editBtn, reloadBtn, delBtn, toggle]),
    ]));

    const statusBits = [meta.label];
    if (s.server_info) statusBits.push(s.server_info);
    if (s.tool_count) statusBits.push(`${s.tool_count} tools`);
    if (s.last_used) statusBits.push(`used ${timeAgo(s.last_used)}`);
    item.appendChild(el('div', { class: 'fp-skill-desc' }, [
        text(`${statusBits.join(' · ')}${s.target ? ` — ${s.target}` : ''}`),
    ]));
    if (s.error && (s.status === 'degraded' || s.status === 'stopped')) {
        item.appendChild(el('div', { class: 'fp-mcp-error' }, [text(s.error)]));
    }
    if (s.tools && s.tools.length) {
        const tagsEl = el('div', { class: 'fp-skill-tags' });
        for (const t of s.tools.slice(0, 8)) tagsEl.appendChild(el('span', { class: 'fp-skill-tag' }, [text(t)]));
        if (s.tools.length > 8) tagsEl.appendChild(el('span', { class: 'fp-skill-tag' }, [text(`+${s.tools.length - 8} more`)]));
        item.appendChild(tagsEl);
    }
    return item;
}

function _normalizeMcpPaste(raw) {
    // Accept a full {"mcpServers": {...}} blob or a bare {name: entry} map.
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object' && parsed.mcpServers) return { mcpServers: parsed.mcpServers };
    if (parsed && typeof parsed === 'object') {
        const values = Object.values(parsed);
        if (values.length && values.every(v => v && typeof v === 'object' && (v.command || v.url))) {
            return { mcpServers: parsed };
        }
    }
    throw new Error('Expected {"mcpServers": {...}} or {"<name>": {"command"|"url": ...}}');
}

function _buildMcpAddForm() {
    const editing = _mcpEditTarget !== null;
    const ta = el('textarea', {
        class: 'fp-mcp-add-input',
        rows: String(Math.min(16, Math.max(8, _mcpDraft.split('\n').length + 1))),
        placeholder: '{\n  "mcpServers": {\n    "github": {\n      "url": "https://api.githubcopilot.com/mcp/",\n      "headers": { "Authorization": "Bearer ${GITHUB_MCP_TOKEN}" }\n    }\n  }\n}',
        spellcheck: 'false',
    });
    ta.value = _mcpDraft;
    ta.addEventListener('input', () => { _mcpDraft = ta.value; });

    const result = el('div', { class: 'fp-mcp-add-result' });
    const setResult = (msg, isErr) => {
        result.textContent = msg;
        result.classList.toggle('err', !!isErr);
    };

    const buttons = [];
    const setBusy = (busy, activeBtn, busyLabel) => {
        for (const b of buttons) b.disabled = busy;
        if (activeBtn) activeBtn.textContent = busy ? busyLabel : activeBtn.dataset.label;
    };

    const testBtn = el('button', { class: 'fp-mcp-add-btn', 'data-label': 'Test' }, [text('Test')]);
    testBtn.addEventListener('click', async () => {
        let body;
        try { body = _normalizeMcpPaste(ta.value); } catch (e) { setResult(e.message, true); return; }
        setBusy(true, testBtn, 'Testing…');
        setResult('Connecting to the server without saving…');
        try {
            const res = await post('/api/mcp/test', body);
            setResult(res.ok
                ? `OK — ${res.server_info || 'server'} exposes ${res.tools.length} tool(s): ${res.tools.slice(0, 10).join(', ')}${res.tools.length > 10 ? '…' : ''}`
                : `Failed: ${res.error}`, !res.ok);
        } catch (e) { setResult(`Test failed: ${e.message || e}`, true); }
        setBusy(false, testBtn);
    });

    const saveBtn = el('button', {
        class: 'fp-mcp-add-btn primary',
        'data-label': editing ? 'Save changes' : 'Save & Connect',
    }, [text(editing ? 'Save changes' : 'Save & Connect')]);
    saveBtn.addEventListener('click', async () => {
        let body;
        try { body = _normalizeMcpPaste(ta.value); } catch (e) { setResult(e.message, true); return; }
        if (editing && !(_mcpEditTarget in (body.mcpServers || {}))) {
            setResult(`This form is editing '${_mcpEditTarget}' but the config names ${Object.keys(body.mcpServers).join(', ')} — renaming creates a new server; remove the old one after.`, true);
        }
        setBusy(true, saveBtn, 'Connecting…');
        try {
            const res = await post('/api/mcp/servers', body);
            const lines = Object.entries(res.results || {}).map(([name, r]) =>
                `${name}: ${r.ok ? r.status : (r.error || r.status)}`);
            const allOk = Object.values(res.results || {}).every(r => r.ok);
            setResult(lines.join(' · ') || 'saved', !allOk);
            if (allOk) {
                _mcpShowAdd = false; _mcpDraft = ''; _mcpEditTarget = null;
                await loadMcp();
                return;
            }
        } catch (e) { setResult(`Save failed: ${e.message || e}`, true); }
        // On failure the form stays open with the message — no re-render,
        // which would wipe both the result line and the user's edits' focus.
        setBusy(false, saveBtn);
    });

    const cancelBtn = el('button', { class: 'fp-mcp-add-btn', 'data-label': 'Cancel' }, [text('Cancel')]);
    cancelBtn.addEventListener('click', () => {
        _mcpShowAdd = false; _mcpDraft = ''; _mcpEditTarget = null;
        renderMcp();
    });
    buttons.push(testBtn, saveBtn, cancelBtn);

    const form = el('div', { class: 'fp-mcp-add' }, [
        el('div', { class: 'fp-mcp-add-title' }, [
            text(editing ? `Edit server: ${_mcpEditTarget}` : 'Add MCP server'),
        ]),
        el('div', { class: 'fp-mcp-add-hint' }, [
            text(editing
                ? 'Adjust the entry and Save — the server reconnects with the new config. Secrets stay in .env as "${VAR}".'
                : 'Paste a standard mcpServers config (Claude Code / Cursor format works verbatim). Secrets go in .env, referenced as "${VAR}".'),
        ]),
        ta,
        el('div', { class: 'fp-mcp-add-actions' }, [testBtn, saveBtn, cancelBtn]),
        result,
    ]);
    if (_mcpFormJustOpened) {
        _mcpFormJustOpened = false;
        requestAnimationFrame(() => { ta.focus(); form.scrollIntoView({ block: 'nearest' }); });
    }
    return form;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function renderCurrentTab() {
    if (_state.tab === 'workspace') renderWorkspace();
    else if (_state.tab === 'memory') renderMemory();
    else if (_state.tab === 'skills') renderSkills();
    else if (_state.tab === 'tools') renderTools();
    else if (_state.tab === 'mcp') renderMcp();
    else if (_state.tab === 'jobs') renderJobs();
}

function sessionTypeDot(sessionType) {
    const typeMap = {
        normal: 'chat',
        worker: 'worker',
        cron: 'cron',
        rlm: 'rlm',
        snooze: 'snooze',
        canary: 'canary',
    };
    const cls = typeMap[sessionType] || 'chat';
    return el('span', { class: `session-dot ${cls}`, title: sessionType || 'session' });
}

function formatDate(epoch) {
    if (!epoch) return '';
    const d = new Date(epoch * 1000);
    const now = new Date();
    const diff = now - d;
    if (diff < 86400000) return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    if (diff < 86400000 * 365) return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
    return d.toLocaleDateString([], { year: 'numeric', month: 'short', day: 'numeric' });
}

function formatSize(bytes) {
    if (bytes == null) return '';
    if (bytes < 1024) return `${bytes}B`;
    if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)}K`;
    return `${(bytes / 1048576).toFixed(1)}M`;
}

function timeAgo(isoOrEpoch) {
    if (!isoOrEpoch) return '';
    const date = typeof isoOrEpoch === 'number'
        ? new Date(isoOrEpoch * 1000)
        : new Date(isoOrEpoch);
    const seconds = Math.floor((Date.now() - date.getTime()) / 1000);
    if (seconds < 60) return 'just now';
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
    if (seconds < 604800) return `${Math.floor(seconds / 86400)}d ago`;
    return date.toLocaleDateString();
}
