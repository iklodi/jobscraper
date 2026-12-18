// Deep links: '#job=<id>' opens that job. Read once on load and on a hash
// change - never on the periodic refresh, which used to reopen the linked job
// every 30 seconds. Older emails link '?job_id=<id>'; that becomes the hash.
function linkedJobId() {
    const m = window.location.hash.match(/^#job=(.+)$/);
    return m ? decodeURIComponent(m[1]) : null;
}

function openLinkedJob() {
    const id = linkedJobId();
    if (id) openJobDetails(id);
}

// Show which job is open in the address bar, replacing - not adding to - the
// history, so Back still leaves the dashboard rather than stepping through jobs.
function setJobHash(jobId) {
    const url = window.location.pathname + (jobId ? '#job=' + encodeURIComponent(jobId) : '');
    if (url !== window.location.pathname + window.location.hash) history.replaceState(null, '', url);
}

document.addEventListener('DOMContentLoaded', () => {
    const legacy = new URLSearchParams(window.location.search).get('job_id');
    if (legacy) history.replaceState(null, '', window.location.pathname + '#job=' + encodeURIComponent(legacy));
    window.addEventListener('hashchange', openLinkedJob);
    Promise.all([loadApplyPolicy(), loadTracks()]).then(fetchJobs).then(openLinkedJob);
    pollScraperStatus();

    const modal = document.getElementById('job-modal');
    // Scoped to this modal: there is more than one .close-btn on the page now.
    const closeBtn = document.querySelector('#job-modal .close-btn');

    if (closeBtn) closeBtn.addEventListener('click', closeModal);
    window.addEventListener('click', (e) => {
        if (e.target === modal) closeModal();
        if (e.target === document.getElementById('add-job-modal')) closeAddJob();
        if (e.target === document.getElementById('settings-modal')) closeSettings();
    });
});

window.closeModal = function() {
    document.getElementById('job-modal').classList.remove('active');
    setJobHash(null);
    if (window.currentPollInterval) {
        clearInterval(window.currentPollInterval);
    }
}

// A column's filters - the text box, and on To Do a minimum score - apply
// together, to every job in the column, not only the cards drawn so far: the
// board is rebuilt from the jobs that pass (renderBoard), so the count, Load
// More and Select all follow them. Typing waits a moment before redrawing.
let filterTimer;
window.filterColumn = function(control) {
    const column = control.closest('.kanban-column');
    const scoreSelect = column.querySelector('.score-filter');
    if (scoreSelect) {
        try { localStorage.setItem('minScore:' + column.id, scoreSelect.value); } catch (e) {}
    }
    clearTimeout(filterTimer);
    filterTimer = setTimeout(renderBoard, control.tagName === 'SELECT' ? 0 : 200);
}

// Typing, pasting or clearing the box: any change of its text filters.
document.addEventListener('input', e => {
    if (e.target.matches && e.target.matches('input.column-filter')) window.filterColumn(e.target);
});

// The column's own filters, read from its controls: (job) => keep it?
function columnFilter(column) {
    const text = (column?.querySelector('input.column-filter')?.value || '').trim().toLowerCase();
    const scoreSelect = column?.querySelector('.score-filter');
    const minScore = scoreSelect && scoreSelect.value ? Number(scoreSelect.value) : null;
    const active = !!text || minScore !== null;
    const keep = (job, status) => {
        if (minScore !== null && Number(job.score || 0) < minScore) return false;
        if (!text) return true;
        // What the card shows: company, id, score, title and its tags.
        const tags = jobMetaTags(job, status).replace(/<[^>]*>/g, ' ');
        return `${job.company} #${job.job_id} ${job.score ? fmtScore(job.score) : ''}/10 ${job.title} ${tags}`
            .toLowerCase().includes(text);
    };
    return { active, keep };
}

// Kept for callers that redraw after a fetch: filters are part of the redraw now.
function reapplyFilters() {}

// The board-wide track filter: one search track, "Other", or the jobs not
// filed yet. It applies to every column, together with each column's own.
const NO_TRACK = '__none__';
let trackFilter = '';
let configuredTracks = [];
try { trackFilter = localStorage.getItem('trackFilter') || ''; } catch (e) {}

function trackMatches(track) {
    if (!trackFilter) return true;
    return trackFilter === NO_TRACK ? !track : track === trackFilter;
}

// The board is rebuilt: the track decides which jobs are in each column, so
// the column counts, the phone strip and Load More all follow it.
window.setTrackFilter = function(value) {
    trackFilter = value;
    try { localStorage.setItem('trackFilter', value); } catch (e) {}
    renderBoard();
}

async function loadTracks() {
    try { configuredTracks = await (await fetch('/api/tracks')).json(); } catch (e) { configuredTracks = []; }
}

// The filter's options, with how many jobs on the board are in each: the
// configured tracks in their order, then any other name jobs carry.
function renderTrackFilter() {
    const select = document.getElementById('track-filter');
    if (!select) return;
    const counts = {};
    let unfiled = 0;
    allJobs.forEach(job => {
        if (job.track) counts[job.track] = (counts[job.track] || 0) + 1; else unfiled++;
    });
    const names = [...configuredTracks];
    Object.keys(counts).forEach(name => { if (!names.includes(name)) names.push(name); });
    const esc = t => String(t).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
    select.innerHTML = `<option value="">All tracks (${allJobs.length})</option>`
        + names.map(name => `<option value="${esc(name)}">${esc(name)} (${counts[name] || 0})</option>`).join('')
        + `<option value="${NO_TRACK}">Not filed yet (${unfiled})</option>`;
    if (trackFilter && ![...select.options].some(o => o.value === trackFilter)) trackFilter = '';
    select.value = trackFilter;
}

// --- Board search ---------------------------------------------------------
// The search box looks through every job on the board - the advert, the
// scoring reasoning and the notes too, not only what the cards show - with
// accents ignored and places under their other names (search.py does the
// matching). The filters narrow it further. While either is set, the board
// shows the results, in the columns they are in; empty columns are hidden.
let searchJobs = [];
let searchNotes = [];
let searchTotal = 0;
let searchTimer;
let searchSeq = 0;
const SEARCH_FILTER_IDS = ['sf-min-score', 'sf-max-score', 'sf-days', 'sf-min-salary', 'sf-arrangement',
                           'sf-recruiter', 'sf-language', 'sf-archived'];

function findJob(jobId) {
    return allJobs.find(j => j.job_id === jobId) || searchJobs.find(j => j.job_id === jobId);
}

function searchParams() {
    const params = new URLSearchParams();
    const q = (document.getElementById('board-search')?.value || '').trim();
    if (q) params.set('q', q);
    const checked = name => [...document.querySelectorAll(`input[name="${name}"]:checked`)].map(i => i.value);
    if (checked('sf-column').length) params.set('columns', checked('sf-column').join(','));
    if (checked('sf-source').length) params.set('sources', checked('sf-source').join(','));
    const value = id => { const el = document.getElementById(id); return el ? (el.type === 'checkbox' ? (el.checked ? '1' : '') : el.value.trim()) : ''; };
    const names = { 'sf-min-score': 'min_score', 'sf-max-score': 'max_score', 'sf-days': 'days',
                    'sf-min-salary': 'min_salary', 'sf-arrangement': 'arrangement',
                    'sf-recruiter': 'recruiter', 'sf-language': 'language', 'sf-archived': 'archived' };
    SEARCH_FILTER_IDS.forEach(id => { const v = value(id); if (v) params.set(names[id], v); });
    return params;
}

function activeFilterCount() {
    const params = searchParams();
    params.delete('q');
    return [...params.keys()].length;
}

function searchActive() {
    return [...searchParams().keys()].length > 0;
}

async function runSearch() {
    const seq = ++searchSeq;
    const params = searchParams();
    try { sessionStorage.setItem('boardSearch', params.toString()); } catch (e) {}
    const count = activeFilterCount();
    const badge = document.getElementById('search-filter-count');
    if (badge) badge.textContent = count ? `(${count})` : '';
    if (![...params.keys()].length) { searchJobs = []; searchNotes = []; return; }
    try {
        const res = await fetch('/api/search?' + params.toString());
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        if (seq !== searchSeq) return;              // a newer search has started
        searchJobs = data.jobs || [];
        searchNotes = data.notes || [];
        searchTotal = data.total || 0;
    } catch (e) {
        if (seq !== searchSeq) return;
        searchJobs = []; searchNotes = [`Search failed: ${e.message}`]; searchTotal = 0;
    }
}

window.onSearchInput = function(immediate = false) {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(async () => { await runSearch(); columnLimits = {}; renderBoard(); },
                             immediate ? 0 : 300);
};

window.toggleSearchFilters = function() {
    const panel = document.getElementById('search-filters');
    panel.hidden = !panel.hidden;
    document.getElementById('search-filters-btn').classList.toggle('active', !panel.hidden);
};

window.toggleSearchHelp = function() {
    const help = document.getElementById('search-help');
    help.hidden = !help.hidden;
};

window.resetSearchFilters = function() {
    document.querySelectorAll('#search-filters input[type=checkbox]').forEach(i => { i.checked = false; });
    document.querySelectorAll('#search-filters select').forEach(s => { s.value = ''; });
    document.querySelectorAll('#search-filters input[type=number]').forEach(i => { i.value = ''; });
    window.onSearchInput(true);
};

window.clearSearch = function() {
    const box = document.getElementById('board-search');
    if (box) box.value = '';
    window.resetSearchFilters();
};

// The job's languages, from the board, for the language filter.
function renderSearchLanguages() {
    const select = document.getElementById('sf-language');
    if (!select) return;
    const current = select.value;
    const langs = [...new Set(allJobs.map(j => j.jd_language).filter(Boolean))].sort();
    select.innerHTML = '<option value="">Any</option>' + langs.map(l => `<option>${l.replace(/</g, '&lt;')}</option>`).join('');
    if (current && !langs.includes(current)) select.insertAdjacentHTML('beforeend', `<option>${current.replace(/</g, '&lt;')}</option>`);
    select.value = current;
}

// What matched, on the card: where, a passage around it, and whether only by
// a similar spelling.
function searchHitHtml(job) {
    const m = job.match;
    if (!m) return '';            // only search results carry a match
    const where = (m.fields || []).length ? `Found in ${m.fields.join(', ')}` : '';
    const similar = m.similar ? ' <span class="search-similar" title="Matched by a similar spelling">≈ similar spelling</span>' : '';
    if (!where && !m.snippet) return '';
    return `<div class="search-hit">${m.snippet ? `<div class="search-snippet">${m.snippet}</div>` : ''}
            <div class="search-where">${where}${similar}</div></div>`;
}

function renderSearchSummary(grouped) {
    const box = document.getElementById('search-summary');
    if (!box) return;
    const clear = document.getElementById('search-clear-btn');
    if (clear) clear.hidden = !searchActive();
    if (!searchActive()) { box.hidden = true; return; }
    const shown = Object.values(grouped).reduce((n, list) => n + list.length, 0);
    const cols = Object.values(grouped).filter(list => list.length).length;
    const capped = searchTotal > searchJobs.length ? ` (the first ${searchJobs.length} of ${searchTotal})` : '';
    const esc = t => String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;');
    box.innerHTML = `<span><b>${shown}</b> ${shown === 1 ? 'job' : 'jobs'} in ${cols} ${cols === 1 ? 'column' : 'columns'}${capped}</span>`
        + (searchNotes.length ? `<span class="search-notes">${searchNotes.map(esc).join(' · ')}</span>` : '');
    box.hidden = false;
}

// "/" jumps to the search box; Escape there clears it.
document.addEventListener('keydown', e => {
    const box = document.getElementById('board-search');
    if (!box) return;
    if (e.key === '/' && !e.target.closest('input, textarea, select, [contenteditable]')
            && !document.getElementById('job-modal')?.classList.contains('active')) {
        e.preventDefault();
        box.focus();
        box.select();
    } else if (e.key === 'Escape' && e.target === box && box.value) {
        box.value = '';
        window.onSearchInput(true);
    }
});

// A search survives reloading the page (in this tab only).
document.addEventListener('DOMContentLoaded', () => {
    let saved = '';
    try { saved = sessionStorage.getItem('boardSearch') || ''; } catch (e) {}
    if (!saved) return;
    const params = new URLSearchParams(saved);
    const box = document.getElementById('board-search');
    if (box && params.get('q')) box.value = params.get('q');
    const lists = { columns: 'sf-column', sources: 'sf-source' };
    Object.entries(lists).forEach(([key, name]) => (params.get(key) || '').split(',').forEach(v => {
        const el = document.querySelector(`input[name="${name}"][value="${v}"]`);
        if (el) el.checked = true;
    }));
    const names = { min_score: 'sf-min-score', max_score: 'sf-max-score', days: 'sf-days',
                    min_salary: 'sf-min-salary', arrangement: 'sf-arrangement', recruiter: 'sf-recruiter',
                    language: 'sf-language', archived: 'sf-archived' };
    Object.entries(names).forEach(([key, id]) => {
        const el = document.getElementById(id);
        const v = params.get(key);
        if (!el || !v) return;
        if (el.type === 'checkbox') el.checked = true;
        else {
            if (el.tagName === 'SELECT' && ![...el.options].some(o => o.value === v)) el.insertAdjacentHTML('beforeend', `<option>${v.replace(/</g, '&lt;')}</option>`);
            el.value = v;
        }
    });
});

// Restore a remembered minimum score once the page has loaded.
document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('.score-filter').forEach(select => {
        try {
            const saved = localStorage.getItem('minScore:' + select.closest('.kanban-column').id);
            if (saved !== null) select.value = saved;
        } catch (e) {}
    });
});


// Jobs from Adzuna's API carry its prefix in their id.
function isAdzuna(job) {
    return String(job.job_id || '').startsWith('adzuna-');
}


// Apply Now honours policies.never_submit_without_review in profile.yaml. When
// submitting is off the button stays visible but disabled, and says why - a
// disabled button swallows hover, so the explanation sits on a wrapper.
window.applyPolicy = { submit_allowed: true, reason: '' };

function applyNowButton(jobId, label = '📤 Apply Now') {
    const btn = `<button class="btn btn-primary" onclick="triggerApply('${jobId}')"`;
    if (window.applyPolicy.submit_allowed) return `${btn}>${label}</button>`;
    const why = window.applyPolicy.reason.replace(/"/g, '&quot;');
    return `<span class="btn-blocked" title="${why}">${btn} disabled>${label}</button></span>`;
}

// Wrap a control so it is disabled and says why - a disabled button swallows
// hover, so the tooltip lives on the wrapper.
function blockControl(el, why) {
    if (!el || el.parentElement.classList.contains('btn-blocked')) return;
    el.disabled = true;
    const wrap = document.createElement('span');
    wrap.className = 'btn-blocked';
    wrap.title = why;
    el.parentNode.insertBefore(wrap, el);
    wrap.appendChild(el);
}

window.modeInfo = { mode: 'full', apply_available: true, add_url_available: true };

function fillNowButton(jobId, label = '📝 Fill Now') {
    const btn = `<button class="btn" onclick="triggerFill('${jobId}')"`;
    if (window.applyPolicy.fill_allowed !== false) return `${btn}>${label}</button>`;
    const why = window.applyPolicy.reason.replace(/"/g, '&quot;');
    return `<span class="btn-blocked" title="${why}">${btn} disabled>${label}</button></span>`;
}

async function loadApplyPolicy() {
    try {
        window.modeInfo = await (await fetch('/api/mode')).json();
    } catch (e) { /* server enforces it regardless */ }
    const badge = document.getElementById('mode-badge');
    if (badge) {
        const safe = window.modeInfo.mode === 'safe';
        badge.textContent = safe ? '🛡️ Safe mode' : '⚠️ Full mode';
        badge.className = 'mode-badge ' + (safe ? 'mode-safe' : 'mode-full');
        badge.title = safe
            ? 'Your logged-in LinkedIn account is never automated. See DISCLAIMER.md.'
            : 'Automates your logged-in LinkedIn account - at your own risk. Set JOBSCRAPER_MODE=safe to avoid it. See DISCLAIMER.md.';
    }
    if (!window.modeInfo.add_url_available) blockControl(document.getElementById('add-job-btn'), window.modeInfo.add_url_reason);
    if (!window.modeInfo.apply_available) {
        // Fill Now needs the same session as Apply Now, so both wait for #15.
        window.applyPolicy = { submit_allowed: false, fill_allowed: false, reason: window.modeInfo.apply_reason };
        blockControl(document.getElementById('run-fill-btn'), window.modeInfo.apply_reason);
    } else try {
        window.applyPolicy = await (await fetch('/api/apply/policy')).json();
        window.applyPolicy.fill_allowed = true;
    } catch (e) { /* keep the permissive default; the server enforces it anyway */ }
    if (!window.applyPolicy.submit_allowed) blockControl(document.getElementById('run-apply-btn'), window.applyPolicy.reason);
}

let allJobs = [];

async function saveApplyUrl(jobId) {
    const input = document.getElementById(`apply-url-${jobId}`);
    const status = document.getElementById(`apply-url-status-${jobId}`);
    try {
        const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/apply-url`, {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({url: input.value.trim()}),
        });
        const data = await res.json();
        status.textContent = res.ok ? (data.apply_url ? 'Saved - applying starts from this page.' : 'Cleared.') : data.error;
        status.style.color = res.ok ? '#34d399' : '#f87171';
        if (res.ok) fetchJobs();
    } catch (e) {
        status.textContent = 'Could not save: ' + e;
        status.style.color = '#f87171';
    }
}

async function fetchJobs() {
    try {
        const response = await fetch('/api/jobs');
        allJobs = await response.json();
        renderTrackFilter();
        renderSearchLanguages();
        if (searchActive()) await runSearch();
        renderBoard();
        renderStats();
    } catch (error) {
        console.error('Error fetching jobs:', error);
    }
}

function renderStats() {
    const statsContainer = document.getElementById('stats-container');
    const total = allJobs.length;
    const pending = allJobs.filter(j => j.status === 'new').length;
    const active = allJobs.filter(j => ['to_apply', 'approved', 'ready_to_submit', 'easy_apply', 'applied', 'interviewing'].includes(j.status)).length;
    
    statsContainer.innerHTML = `
        <div class="stat-pill">Total: ${total}</div>
        <div class="stat-pill">Pending AI: ${pending}</div>
        <div class="stat-pill">Active Pipeline: ${active}</div>
    `;
}

let columnLimits = {};

window.loadMore = function(status) {
    columnLimits[status] = (columnLimits[status] || 100) + 100;
    renderBoard();
};

// The jobs each column shows once the filters are applied (track, the
// column's own, the search), as renderBoard last drew them.
let shownJobs = {};

function renderBoard() {
    const columns = {
        'new': document.querySelector('#col-new .kanban-cards'),
        'to_apply': document.querySelector('#col-backlog .kanban-cards'),
        'approved': document.querySelector('#col-approved .kanban-cards'),
        'applied': document.querySelector('#col-applied .kanban-cards'),
        'interviewing': document.querySelector('#col-interviewing .kanban-cards'),
        'declined': document.querySelector('#col-declined .kanban-cards'),
        'rejected': document.querySelector('#col-rejected .kanban-cards')
    };

    // Clear existing cards
    Object.values(columns).forEach(col => {
        if(col) col.innerHTML = '';
    });

    // Group jobs by status
    const groupedJobs = {
        'new': [], 'to_apply': [], 'approved': [], 'applied': [], 'interviewing': [], 'declined': [], 'rejected': []
    };

    // While a search is on, the board shows its results instead (search.py):
    // every column of the board, archived jobs too if asked for.
    const searching = searchActive();
    (searching ? searchJobs : allJobs).forEach(job => {
        if (!trackMatches(job.track)) return;     // the board-wide track filter
        let status = job.status;
        if (['generated', 'synced', 'backlog'].includes(status)) {
            status = 'to_apply';
        }
        if (status === 'scored') {
            status = 'rejected';
        }
        // A filled form (open in Chrome, waiting to be sent) and an Easy Apply
        // job are still approved work waiting on the candidate: they stay in
        // Approved, with a tag, until moved by hand.
        // 'applying' is no longer set (the applier leaves the status alone and
        // the card is tagged instead); a run from the command line, or an older
        // one, may still set it: such a job is approved work.
        // A failed application is approved work too, with a red tag: there
        // is no Failed column.
        if (['ready_to_submit', 'easy_apply', 'applying', 'failed'].includes(status)) {
            status = 'approved';
        }
        if (groupedJobs[status]) {
            groupedJobs[status].push(job);
        } else {
            groupedJobs['new'].push(job);
        }
    });
    
    // Every board newest first, by when the job was last touched - a move
    // between columns or a note - so whatever you just handled is on top.
    // Applied cards still *display* the date the application went out, which
    // is the same moment today but does not move when a note is added later.
    // A column's sort control can order it by date added, score or salary
    // instead (columnSort); jobs without a score or salary go last.
    const stamp = (job) => job.updated_at || job.created_at || '';
    Object.keys(groupedJobs).forEach(status => {
        const col = columns[status]?.closest('.kanban-column');
        const { key, ascending } = columnSort(col);
        const value = SORT_KEYS[key] || SORT_KEYS.updated;
        groupedJobs[status].sort((a, b) => {
            const va = value(a), vb = value(b);
            if (va === null && vb === null) return stamp(b).localeCompare(stamp(a));
            if (va === null) return 1;
            if (vb === null) return -1;
            const order = typeof va === 'string' ? va.localeCompare(vb) : va - vb;
            return (ascending ? order : -order) || stamp(b).localeCompare(stamp(a));
        });
    });

    // Render columns with limits
    Object.entries(columns).forEach(([status, col]) => {
        if (col) {
            const filter = columnFilter(col.closest('.kanban-column'));
            // Clear filters shows only while one of the column's filters is set.
            const clearButton = col.closest('.kanban-column').querySelector('.btn-clear-filters');
            if (clearButton) clearButton.hidden = !filter.active;
            const inTrack = groupedJobs[status] || [];
            const jobsInCol = filter.active ? inTrack.filter(job => filter.keep(job, status)) : inTrack;
            // A search shows only the columns it found something in.
            col.closest('.kanban-column').classList.toggle('search-empty', searching && !jobsInCol.length);
            groupedJobs[status] = jobsInCol;          // what the selection may keep
            const totalCount = jobsInCol.length;
            const limit = columnLimits[status] || 100;
            
            // Slice the array up to the limit
            const visibleJobs = jobsInCol.slice(0, limit);
            visibleJobs.forEach(job => {
                col.appendChild(createCard(job, status));
            });
            
            // Add Load More button if needed
            if (totalCount > limit) {
                const remaining = totalCount - limit;
                const loadBtn = document.createElement('button');
                loadBtn.className = 'btn btn-primary';
                loadBtn.style.width = '100%';
                loadBtn.style.marginTop = '10px';
                loadBtn.innerText = `Load More (${remaining} remaining)`;
                loadBtn.onclick = () => loadMore(status);
                col.appendChild(loadBtn);
            }

            // The header counts every job that passes the filters, drawn or
            // behind Load More; "n of m" while the column's own filter is on.
            const h2 = col.parentElement.querySelector('h2');
            if (h2) {
                let baseText = h2.getAttribute('data-title');
                if (!baseText) {
                    baseText = h2.innerText.replace(/\s*\(\d+( of \d+)?\)$/, '');
                    h2.setAttribute('data-title', baseText);
                }
                h2.dataset.count = totalCount;
                h2.innerText = `${baseText} (${filter.active ? `${totalCount} of ${inTrack.length}` : totalCount})`;
            }
        }
    });

    shownJobs = groupedJobs;                 // what the filters let through, for the export
    setupDragAndDrop();
    renderSearchSummary(groupedJobs);
    renderColumnNav();
    Object.keys(columns).forEach(status => {
        const ids = new Set((groupedJobs[status] || []).map(j => j.job_id));
        selectionFor(status).forEach(id => { if (!ids.has(id)) selectionFor(status).delete(id); });
        renderSelectionBar(status);
    });
}


// Phones: a strip of the column names with their counts. Tapping one scrolls
// the board to that column; swiping the board marks the column in view. The
// strip is hidden on wider screens by CSS.
function renderColumnNav() {
    const nav = document.getElementById('column-nav');
    const board = document.getElementById('kanban-board');
    if (!nav || !board) return;
    const columns = [...board.querySelectorAll('.kanban-column:not(.search-empty)')];
    nav.innerHTML = columns.map((col, i) => {
        const h2 = col.querySelector('h2');
        const name = h2 ? (h2.getAttribute('data-title') || h2.innerText) : col.id;
        const count = h2 ? h2.dataset.count : undefined;
        return `<button type="button" data-index="${i}">${name.replace(/\s*\(Backlog\)/i, '')}${count !== undefined ? ` ${count}` : ''}</button>`;
    }).join('');
    nav.querySelectorAll('button').forEach(btn => btn.addEventListener('click', () => {
        const col = columns[Number(btn.dataset.index)];
        board.scrollTo({ left: col.offsetLeft, behavior: 'smooth' });
    }));
    if (!board.dataset.navWatched) {
        board.dataset.navWatched = '1';
        let timer;
        board.addEventListener('scroll', () => {
            clearTimeout(timer);
            timer = setTimeout(markColumnInView, 80);
        }, { passive: true });
    }
    markColumnInView();
}

function markColumnInView() {
    const nav = document.getElementById('column-nav');
    const board = document.getElementById('kanban-board');
    if (!nav || !board || getComputedStyle(nav).display === 'none') return;
    const columns = [...board.querySelectorAll('.kanban-column:not(.search-empty)')];
    if (!columns.length) return;
    const left = board.scrollLeft;
    let best = 0;
    columns.forEach((col, i) => {
        if (Math.abs(col.offsetLeft - left) < Math.abs(columns[best].offsetLeft - left)) best = i;
    });
    nav.querySelectorAll('button').forEach((btn, i) => btn.classList.toggle('active', i === best));
    const active = nav.querySelector('button.active');
    if (active) active.scrollIntoView({ block: 'nearest', inline: 'nearest' });
}

// "2026-09-20 14:38:42.834506" -> "20 Sep 2026, 14:38". The value is written
// by the server in local time, so it is parsed as local, not UTC.
function formatStamp(raw) {
    if (!raw) return '';
    const d = new Date(String(raw).split('.')[0].replace(' ', 'T'));
    if (isNaN(d)) return String(raw).slice(0, 16);
    return d.toLocaleString(undefined, { day: 'numeric', month: 'short', year: 'numeric',
                                         hour: '2-digit', minute: '2-digit' });
}

// Where a job's link points, for the button that opens it.
function listingSite(job) {
    if (isAdzuna(job)) return 'Adzuna';
    if (String(job.job_id || '').startsWith('jobroom-')) return 'Job-Room';
    let host = '';
    try { host = new URL(job.link).hostname; } catch (e) { return 'the listing'; }
    return /(^|\.)linkedin\.com$/i.test(host) ? 'LinkedIn' : host.replace(/^www\./, '');
}

// Where a job came from, for every card, in one word. Adzuna asks for "Jobs by
// Adzuna": it is in the tooltip and the detail view's heading.
function jobSource(job) {
    const src = job.source || '';
    const id = String(job.job_id || '');
    if (isAdzuna(job)) return { label: 'Adzuna', cls: 'meta-adzuna', title: 'Jobs by Adzuna' + (src ? ` - search: ${src.replace(/^adzuna:\s*/, '')}` : '') };
    if (id.startsWith('ats-')) {
        const ats = id.split('-')[1] || '';
        return { label: ats.charAt(0).toUpperCase() + ats.slice(1), cls: 'meta-source', title: "The employer's own job feed" };
    }
    if (id.startsWith('jobroom-')) return { label: 'Job-Room', cls: 'meta-source', title: 'Job-Room (job-room.ch, SECO)' + (src ? ` - search: ${src.replace(/^job-room:\s*/, '')}` : '') };
    if (src.startsWith('alert')) return { label: 'Alert', cls: 'meta-source', title: src.replace(/^alert:\s*/, 'Job alert: ') };
    if (src.startsWith('employer alert')) return { label: 'Employer alert', cls: 'meta-source', title: src.replace(/^employer alert:\s*/, "The employer's own job alert: ") };
    if (src.startsWith('listing page')) return { label: 'Watched page', cls: 'meta-source', title: src.replace(/^listing page:\s*/, "A watched listing page: ") };
    if (src === 'link' || id.startsWith('url-')) return { label: 'Link', cls: 'meta-source', title: 'Added with the + button' };
    return { label: 'LinkedIn', cls: 'meta-linkedin', title: 'LinkedIn search' };
}

// The tags a card shows. The detail view shows these too, plus the rest.
// The advert's closing date, in red, while the application is still to be
// sent: "Apply by 16 Dec", "Deadline today", "Deadline passed 13 Dec".
function deadlineTag(job) {
    if (!job.deadline || ['applied', 'interviewing', 'declined', 'rejected', 'scored'].includes(job.status)) return '';
    const day = new Date(job.deadline + 'T00:00:00');
    if (isNaN(day)) return '';
    const today = new Date(); today.setHours(0, 0, 0, 0);
    const days = Math.round((day - today) / 86400000);
    const date = day.toLocaleDateString(undefined, { day: 'numeric', month: 'short',
        ...(day.getFullYear() !== today.getFullYear() ? { year: 'numeric' } : {}) });
    const text = days < 0 ? `Deadline passed ${date}` : days === 0 ? 'Deadline today'
        : days === 1 ? `Apply by tomorrow, ${date}` : `Apply by ${date}`;
    const title = days < 0 ? 'The closing date in the advert has passed' : `Closing date in the advert: ${days} day${days === 1 ? '' : 's'} left`;
    return `<span class="meta-tag meta-deadline${days < 0 ? ' meta-deadline-passed' : ''}" title="${title}">⏰ ${text}</span>`;
}

function jobMetaTags(job, columnStatus) {
    // "~" marks the scorer's estimate; a figure the advert states has none.
    const salaryRaw = job.estimated_salary ? job.estimated_salary : 'Unknown';
    const salaryStr = (salaryRaw === 'Unknown' || Number(job.salary_stated) || /^\s*(~|≈|unknown)/i.test(salaryRaw))
        ? salaryRaw : '~' + salaryRaw;
    const recruiterStr = job.is_recruiter ? '🤝 Recruiter' : (job.is_recruiter === 0 ? '🎯 Direct' : '');

    let metaHtml = '';
    // A job abroad shows its country's flag in place of the pin.
    if (job.location) metaHtml += job.flag
        ? `<span class="meta-tag" title="${String(job.flag_country || '').replace(/"/g, '&quot;')}">${job.flag} ${job.location}</span>`
        : `<span class="meta-tag">📍 ${job.location}</span>`;
    if (salaryStr !== 'Unknown') metaHtml += `<span class="meta-tag">💰 ${salaryStr}</span>`;
    if (recruiterStr) metaHtml += `<span class="meta-tag">${recruiterStr}</span>`;
    // Promoted listings are paid placements, so the evaluator marks them down.
    if (job.is_promoted) metaHtml += `<span class="meta-tag meta-promoted" title="Promoted (paid) listing">📢 Promoted</span>`;
    if (job.track) metaHtml += `<span class="meta-tag meta-track" title="Search track">🧭 ${String(job.track).replace(/</g, '&lt;')}</span>`;
    // Every card says where the job came from (Adzuna's terms require its label).
    const origin = jobSource(job);
    metaHtml += `<span class="meta-tag ${origin.cls}" title="${origin.title.replace(/"/g, '&quot;')}">${origin.label}</span>`;
    if (job.writing_assets) metaHtml += `<span class="meta-tag meta-writing">⏳ Writing documents...</span>`;
    if (job.waiting_login) metaHtml += `<button class="meta-tag meta-login" title="The applier stopped at the employer's sign-in page and left it open. Log in there, then press this to carry on." onclick="event.stopPropagation(); continueApply('${job.job_id}')">🔑 Log in, then Continue ▶</button>`;
    if (job.applying || job.status === 'applying') metaHtml += `<span class="meta-tag meta-writing" title="The applier is filling this job's form now">⏳ Applying...</span>`;
    if (job.apply_queued && !job.applying) metaHtml += `<span class="meta-tag meta-writing" title="Waiting its turn: the applier takes it when the job before it is done">⏳ Queued for the applier</span>`;
    if (job.status === 'easy_apply') metaHtml += `<span class="meta-tag meta-easy" title="Easy Apply is never automated">✋ Easy Apply - by hand</span>`;
    metaHtml += deadlineTag(job);
    if (job.status === 'failed') metaHtml += `<span class="meta-tag meta-failed" title="The application could not be filled or sent; the job's notes say why">✗ Failed</span>`;
    if (job.status === 'ready_to_submit') metaHtml += `<span class="meta-tag meta-filled" title="The applier filled the form; it is open in Chrome, waiting for you to check and send it">📝 Form filled - send it in Chrome</span>`;
    // On the Applied board the date that matters is when it went out.
    if (columnStatus === 'applied' && (job.applied_at || job.created_at)) {
        metaHtml += `<span class="meta-tag meta-applied-at" title="Applied on">📮 ${
            formatStamp(job.applied_at || job.created_at)}</span>`;
    }
    return metaHtml;
}

// Everything known about a job, for the detail view: the card's tags plus
// what there is no room for on the card.
const STATUS_NAMES = { new: 'New', to_apply: 'To Do', generated: 'To Do', approved: 'Approved',
    ready_to_submit: 'Approved (form filled)', easy_apply: 'Approved (Easy Apply)', applied: 'Applied',
    interviewing: 'Interviewing', failed: 'Approved (failed)',
    declined: 'Declined by the employer', rejected: 'Discarded', scored: 'Discarded (below the bar)', generating: 'Writing documents',
    evaluating: 'Scoring', applying: 'Applying' };

function jobDetailTags(job) {
    const esc = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
    let html = `<span class="meta-tag" title="Job id">#${esc(job.job_id)}</span>`;
    if (job.score) html += `<span class="meta-tag" title="Score">⭐ ${fmtScore(job.score)}/10</span>`;
    html += `<span class="meta-tag" title="Column">📋 ${esc(STATUS_NAMES[job.status] || job.status)}</span>`;
    html += jobMetaTags(job, job.status === 'applied' ? 'applied' : '');
    if (job.created_at) html += `<span class="meta-tag" title="Added">🗓 Added ${formatStamp(job.created_at)}</span>`;
    const detail = jobSource(job).title;
    if (detail && !['LinkedIn search', 'Added with the + button', "The employer's own job feed"].includes(detail))
        html += `<span class="meta-tag" title="Search or alert">🔎 ${esc(detail)}</span>`;
    if (job.jd_language) html += `<span class="meta-tag" title="Advert language">🌐 ${esc(job.jd_language)}</span>`;
    if (job.hiring_manager_name) html += `<span class="meta-tag" title="Hiring manager">👤 ${esc(job.hiring_manager_name)}</span>`;
    if (job.apply_type) html += `<span class="meta-tag" title="How to apply">${job.apply_type === 'easy_apply' ? '✋ Easy Apply' : '↗️ Applies on the employer site'}</span>`;
    return html;
}

function createCard(job, columnStatus) {
    const card = document.createElement('div');
    card.className = 'card';
    card.draggable = true;
    card.dataset.id = job.job_id;
    card.dataset.score = job.score || 0;
    card.dataset.track = job.track || '';
    const metaHtml = jobMetaTags(job, columnStatus);

    card.innerHTML = `
        <div class="card-header">
            <input type="checkbox" class="card-select" title="Select for a bulk action"
                   ${isSelected(columnStatus, job.job_id) ? 'checked' : ''}
                   onchange="toggleCardSelection('${columnStatus}', '${job.job_id}', this.checked)">
            <span class="card-company">${job.company} <span style="font-size: 0.7em; color: rgba(255,255,255,0.5); font-weight: normal;">#${job.job_id}</span></span>
            ${job.score ? `<span class="card-score">${fmtScore(job.score)}/10</span>` : ''}
        </div>
        <div class="card-title">${job.title}</div>
        <div class="card-meta">
            ${metaHtml}
        </div>
        ${searchHitHtml(job)}
        <div class="card-actions">
            <button class="btn btn-primary" onclick="openJobDetails('${job.job_id}')">View Details</button>
        </div>
    `;
    // Clicking anywhere on the card selects it (or unselects it) for a bulk
    // action; only View Details opens it. Controls inside the card - the
    // buttons, links and the box itself - keep their own behaviour.
    card.addEventListener('click', (e) => {
        if (e.target.closest('button, a, input, select, textarea, label')) return;
        if (window.getSelection && String(window.getSelection()).length) return;   // selecting text
        toggleCardSelection(columnStatus, job.job_id, !isSelected(columnStatus, job.job_id));
    });

    return card;
}

// The board holds only what the cards show (/api/jobs); the advert, the
// reasoning, notes, factors, history and files come with the job itself,
// fetched when its details open. A failed fetch shows what the card has.
async function openJobDetails(jobId) {
    let job = findJob(jobId);
    try {
        const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (res.ok) {
            const full = await res.json();
            // A job only the search found (an archived one) is not put on the board.
            if (job) Object.assign(job, full); else job = full;
        }
    } catch (e) {}
    if (!job) return;
    renderJobDetails(job);
}

function renderJobDetails(job) {
    const jobId = job.job_id;

    const modalBody = document.getElementById('modal-body');
    let isProcessing = !!job.writing_assets || job.status === 'generating' || job.status === 'evaluating';
    let actionSection = '';
    
    if (isProcessing) {
        actionSection = `<div style="padding: 15px; margin-bottom: 20px; background: rgba(0,150,255,0.1); border-left: 3px solid var(--primary-color); border-radius: 4px;">
            ⏳ <strong>${job.status === 'evaluating' ? 'Re-evaluating job' : 'Writing documents'}...</strong><br>
            <small>This usually takes one to three minutes. The job stays in its column; the data will update automatically.</small>
            ${job.status === 'evaluating' ? '' : `<ol id="writing-steps" class="writing-steps">${writingStepsHtml(job)}</ol>
            <button class="btn" id="stop-writing-${jobId}" style="margin-top: 8px;" onclick="stopWriting('${jobId}')"
                ${(job.writing_steps || []).some(s => s[1].startsWith('Stopping')) ? 'disabled' : ''}>⏹ Stop</button>`}
        </div>`;
    } else {
        // The applier writes its screenshots into the same folder as the CV
        // and cover letter, so split them out: documents to send, versus the
        // record of what was actually sent.
        const allFiles = job.files || [];
        const shots = allFiles.filter(f => f.name.endsWith('.png'));
        const docs = allFiles.filter(f => !f.name.endsWith('.png'));

        let filesHtml = '';
        if (docs.length > 0) {
            const sortedFiles = [...docs].sort((a, b) => {
                const isCV = name => /(^|_)(CV|Resume)(_|\.)/.test(name);
                const aIsCV = isCV(a.name);
                const bIsCV = isCV(b.name);
                if (aIsCV && !bIsCV) return -1;
                if (!aIsCV && bIsCV) return 1;
                return a.name.localeCompare(b.name);
            });
            filesHtml = `
                <div class="detail-section">
                    <h4>Generated Assets</h4>
                    <div class="file-list">
                        ${sortedFiles.map(f => {
                            let typeClass = '';
                            if (f.name.endsWith('.docx')) typeClass = 'file-link-docx';
                            else if (f.name.endsWith('.pdf')) typeClass = 'file-link-pdf';
                            return `<a href="${f.url}" class="file-link ${typeClass}" target="_blank">📄 ${f.name}</a>`;
                        }).join('')}
                    </div>
                </div>
            `;
        }

        let traceHtml = '';
        if (shots.length > 0) {
            // Trace shots are named <job>_<NN>_<label>.png, so the number is the
            // running order. Older runs have no number; those sort to the end.
            const stepOf = n => {
                const m = n.match(/_(\d{2})_/);
                return m ? parseInt(m[1], 10) : 999;
            };
            const labelOf = n => {
                const m = n.match(/_\d{2}_(.+)\.png$/);
                return m ? m[1].replace(/_/g, ' ') : n.replace(/\.png$/, '');
            };
            const ordered = [...shots].sort((a, b) => stepOf(a.name) - stepOf(b.name)
                                                   || a.name.localeCompare(b.name));
            traceHtml = `
                <div class="detail-section">
                    <h4>Application Trace (${ordered.length} step${ordered.length === 1 ? '' : 's'})</h4>
                    <div class="trace-grid">
                        ${ordered.map(f => {
                            const step = stepOf(f.name);
                            return `<a href="${f.url}" target="_blank" class="trace-shot" title="${f.name}">
                                <img src="${f.url}" alt="${labelOf(f.name)}" loading="lazy">
                                <span class="trace-caption">${step < 999 ? step + '. ' : ''}${labelOf(f.name)}</span>
                            </a>`;
                        }).join('')}
                    </div>
                </div>
            `;
        }
        
        let contextButtonsHtml = '';
        if (['generated', 'synced', 'backlog', 'to_apply'].includes(job.status)) {
            contextButtonsHtml = `
                <button class="btn btn-primary" style="background-color: #22c55e; border-color: #22c55e;" onclick="changeJobStatus('${job.job_id}', 'approved')">✓ Approve</button>
                ${applyNowButton(job.job_id)}
                ${fillNowButton(job.job_id)}
                <button class="btn btn-primary" style="background-color: #ef4444; border-color: #ef4444;" onclick="changeJobStatus('${job.job_id}', 'rejected')">✗ Discard</button>
            `;
        } else if (job.status === 'approved') {
            contextButtonsHtml = `
                ${applyNowButton(job.job_id)}
                ${fillNowButton(job.job_id)}
                <button class="btn btn-applied" onclick="showApplyOptions('${job.job_id}')">Mark as Applied</button>
                <button class="btn" style="background-color: #ef4444; border-color: #ef4444; color: white;" onclick="showFailedOptions('${job.job_id}')">Mark as Failed</button>
                <button class="btn btn-primary" style="background-color: #ef4444; border-color: #ef4444;" onclick="changeJobStatus('${job.job_id}', 'rejected')">✗ Discard</button>
            `;
        } else if (job.status === 'easy_apply') {
            // Not automated, by design: it would run inside LinkedIn on the
            // candidate's own account. So: a link, and the bookkeeping buttons.
            contextButtonsHtml = `
                <a class="btn btn-primary" href="${job.link}" target="_blank" rel="noopener">🔗 Apply on LinkedIn</a>
                <button class="btn btn-applied" onclick="showApplyOptions('${job.job_id}')">✓ Applied - Mark as Applied</button>
                <button class="btn" style="background-color: #ef4444; border-color: #ef4444; color: white;" onclick="showFailedOptions('${job.job_id}')">Mark as Failed</button>
                <button class="btn btn-primary" style="background-color: #ef4444; border-color: #ef4444;" onclick="changeJobStatus('${job.job_id}', 'rejected')">✗ Discard</button>
            `;
        } else if (job.status === 'ready_to_submit') {
            contextButtonsHtml = `
                <button class="btn btn-applied" onclick="showApplyOptions('${job.job_id}')">✓ Submitted - Mark as Applied</button>
                ${applyNowButton(job.job_id, '📤 Apply Now (retry)')}
                ${fillNowButton(job.job_id, '📝 Fill Now (retry)')}
                <button class="btn" style="background-color: #ef4444; border-color: #ef4444; color: white;" onclick="showFailedOptions('${job.job_id}')">Mark as Failed</button>
                <button class="btn btn-primary" style="background-color: #ef4444; border-color: #ef4444;" onclick="changeJobStatus('${job.job_id}', 'rejected')">✗ Discard</button>
            `;
        } else if (job.status === 'failed') {
            contextButtonsHtml = `
                ${applyNowButton(job.job_id)}
                ${fillNowButton(job.job_id)}
                <button class="btn btn-primary" style="background-color: #22c55e; border-color: #22c55e;" onclick="changeJobStatus('${job.job_id}', 'approved')">Clear the Failed mark</button>
            `;
        } else if (['rejected', 'scored'].includes(job.status)) {
            // A discarded job the candidate wants after all: straight to
            // Approved, where its documents are written.
            contextButtonsHtml = `
                <button class="btn btn-primary" style="background-color: #22c55e; border-color: #22c55e;" onclick="changeJobStatus('${job.job_id}', 'approved')">✓ Approve</button>
            `;
        } else if (job.status === 'applied') {
            contextButtonsHtml = `
                <button class="btn btn-primary" onclick="changeJobStatus('${job.job_id}', 'interviewing')">Mark as Interviewing</button>
                <button class="btn" onclick="showDeclinedOptions('${job.job_id}')">Mark as Declined</button>
            `;
        } else if (job.status === 'interviewing') {
            contextButtonsHtml = `
                <button class="btn" onclick="showDeclinedOptions('${job.job_id}')">Mark as Declined</button>
            `;
        } else if (job.status === 'declined') {
            contextButtonsHtml = `
                <button class="btn" onclick="changeJobStatus('${job.job_id}', 'applied')">Back to Applied</button>
                <button class="btn" onclick="changeJobStatus('${job.job_id}', 'interviewing')">Back to Interviewing</button>
            `;
        }

        actionSection = `
            ${filesHtml}
            ${traceHtml}
            <div class="detail-section">
                ${contextButtonsHtml ? `<div style="display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 15px;">${contextButtonsHtml}</div>` : ''}
                
                <div id="apply-options-${job.job_id}" style="display: none; margin-top: 15px; margin-bottom: 15px;">
                    <textarea id="apply-notes-${job.job_id}" placeholder="Application details/notes..." style="width: 100%; height: 80px; padding: 10px; border-radius: 8px; border: 1px solid rgba(255,255,255,0.1); background: rgba(0,0,0,0.2); color: white; margin-bottom: 10px; font-family: inherit; resize: vertical;"></textarea>
                    <button class="btn btn-applied" onclick="submitApplied('${job.job_id}')">Save & Mark Applied</button>
                </div>
                
                <div id="declined-options-${job.job_id}" style="display: none; margin-top: 15px; margin-bottom: 15px;">
                    <textarea id="declined-notes-${job.job_id}" placeholder="Why the employer declined (their reason, or your guess)..." style="width: 100%; height: 80px; padding: 10px; border-radius: 8px; border: 1px solid rgba(185,28,28,0.4); background: rgba(0,0,0,0.2); color: white; margin-bottom: 10px; font-family: inherit; resize: vertical;"></textarea>
                    <button class="btn" style="background-color: #b91c1c; border-color: #b91c1c; color: white;" onclick="submitDeclined('${job.job_id}')">Save & Mark Declined</button>
                </div>

                <div id="failed-options-${job.job_id}" style="display: none; margin-top: 15px; margin-bottom: 15px;">
                    <textarea id="failed-notes-${job.job_id}" placeholder="Reason for failure..." style="width: 100%; height: 80px; padding: 10px; border-radius: 8px; border: 1px solid rgba(239,68,68,0.3); background: rgba(0,0,0,0.2); color: white; margin-bottom: 10px; font-family: inherit; resize: vertical;"></textarea>
                    <button class="btn" style="background-color: #ef4444; border-color: #ef4444; color: white;" onclick="submitFailed('${job.job_id}')">Save & Mark Failed</button>
                </div>
                
                <div style="display: flex; gap: 10px; flex-wrap: wrap;">
                    <button class="btn btn-primary" onclick="showRegenOptions('${job.job_id}', 'regenerate')">Regenerate Assets</button>
                    <button class="btn" onclick="showRegenOptions('${job.job_id}', 'reevaluate')">Re-evaluate Job</button>
                    ${(job.files || []).some(f => f.name.endsWith('.docx')) ? `<button class="btn" onclick="refreshDates('${job.job_id}', this)" title="Puts today's date in the existing cover letter and in the file names. Nothing is written again.">Refresh dates</button>` : ''}
                    ${(job.files || []).some(f => f.name.endsWith('.docx')) ? `<button class="btn" onclick="convertPdf('${job.job_id}', this)" title="Makes the PDFs again from the Word documents as they are now, for example after editing them by hand. Nothing is rewritten.">Convert to PDF</button>` : ''}
                </div>
                <div id="regen-options-${job.job_id}" style="display: none; margin-top: 15px;">
                    <div class="regen-languages" id="regen-languages-${job.job_id}">
                        <div class="regen-documents">
                            <span>Write again:</span>
                            <label><input type="checkbox" id="regen-cv-${job.job_id}" checked> CV</label>
                            <label><input type="checkbox" id="regen-cl-${job.job_id}" checked> Cover letter</label>
                        </div>
                        <label>CV language
                            <select id="regen-cv-lang-${job.job_id}">${languageOptions(`Default (${job.jd_language || 'posting language'})`, job.jd_language)}</select>
                        </label>
                        <label>Cover letter language
                            <select id="regen-cl-lang-${job.job_id}">${languageOptions(`Default (${job.jd_language || 'posting language'})`, job.jd_language)}</select>
                        </label>
                    </div>
                    <textarea id="regen-instructions-${job.job_id}" placeholder="Optional custom instructions for the AI (e.g. 'Emphasize my cloud architecture skills more')..." style="width: 100%; height: 80px; padding: 10px; border-radius: 8px; border: 1px solid rgba(255,255,255,0.1); background: rgba(0,0,0,0.2); color: white; margin-bottom: 10px; font-family: inherit; resize: vertical;"></textarea>
                    <button class="btn btn-primary" onclick="submitRegen('${job.job_id}')" id="regen-submit-btn-${job.job_id}">Start</button>
                    <input type="hidden" id="regen-mode-${job.job_id}" value="">
                </div>
            </div>
        `;
    }

    // Where the applier starts. In safe mode it never opens LinkedIn, so a job
    // that came in with only a LinkedIn link needs the employer's page here.
    let applyLinkHtml = '';
    if (['to_apply', 'generated', 'approved', 'failed', 'ready_to_submit'].includes(job.status)) {
        const onlyLinkedIn = /(^|\.)linkedin\.com$/i.test((() => { try { return new URL(job.link).hostname; } catch (e) { return ''; } })());
        const needed = window.modeInfo.mode === 'safe' && onlyLinkedIn && !job.apply_url;
        const hint = needed
            ? (job.apply_type === 'easy_apply'
                ? 'This posting only takes LinkedIn Easy Apply, which is never automated.'
                : "Needed in safe mode: open the posting on LinkedIn, follow its Apply button, and paste the employer's page here.")
            : "Optional. Fill Now and Apply Now start from this page instead of the posting.";
        const current = (job.apply_url || '').replace(/"/g, '&quot;');
        applyLinkHtml = `
            <div class="detail-section">
                <h4>Employer application link</h4>
                <div style="display: flex; gap: 8px;">
                    <input type="url" id="apply-url-${job.job_id}" value="${current}" placeholder="https://careers.example.com/job/..." style="flex: 1;">
                    <button class="btn" onclick="saveApplyUrl('${job.job_id}')">Save</button>
                </div>
                <p id="apply-url-status-${job.job_id}" style="font-size: 0.85rem; color: ${needed ? '#fbbf24' : 'var(--text-secondary)'}; margin-top: 6px;">${hint}</p>
            </div>
        `;
    }

    let notesHtml = '';
    if (job.application_notes) {
        notesHtml = `
            <div class="detail-section">
                <h4>Latest Application Notes</h4>
                <p style="white-space: pre-wrap; font-size: 0.95rem; line-height: 1.5; color: var(--text-primary);">${job.application_notes.replace(/</g, "&lt;").replace(/>/g, "&gt;")}</p>
            </div>
        `;
    }

    let historyHtml = '';
    // The instructions last sent with each kind of request (history is
    // newest first), so the dialog can offer them again.
    lastInstructions[job.job_id] = {};
    (job.history || []).forEach(h => {
        const mode = { regenerate_requested: 'regenerate', reevaluate_requested: 'reevaluate' }[h.event_type];
        const m = mode && (h.note || '').match(/(?:^|\n)Instructions: ([\s\S]*)$/);
        if (m && !(mode in lastInstructions[job.job_id])) lastInstructions[job.job_id][mode] = m[1];
    });
    if (job.history && job.history.length > 0) {
        let historyItems = job.history.map(h => {
            let dateStr = 'Unknown Date';
            if (h.created_at) {
                // Remove the microsecond part if present to ensure proper parsing
                const cleanDate = h.created_at.split('.')[0];
                dateStr = new Date(cleanDate + 'Z').toLocaleString(); 
            }
            if (h.event_type === 'status_change') {
                return `<li><strong>${dateStr}:</strong> Moved to <em>${h.new_status}</em></li>`;
            } else if (h.event_type === 'writing_stopped') {
                return `<li><strong>${dateStr}:</strong> Writing stopped; the earlier documents were kept</li>`;
            } else if (h.event_type === 'regenerate_requested' || h.event_type === 'reevaluate_requested') {
                // What was asked on the dashboard, with the instructions given.
                const what = h.event_type === 'regenerate_requested' ? 'Regeneration requested' : 'Re-evaluation requested';
                const detail = h.note ? `<div style="white-space: pre-wrap; padding-left: 10px; border-left: 2px solid rgba(96,165,250,0.5); margin-top: 4px;">${h.note.replace(/</g, "&lt;").replace(/>/g, "&gt;")}</div>` : '';
                return `<li style="margin-top: 5px;"><strong>${dateStr}:</strong> ${what}${detail}</li>`;
            } else if (h.event_type === 'note_added') {
                return `<li style="margin-top: 5px;"><strong>${dateStr}:</strong> Note saved: <div style="white-space: pre-wrap; padding-left: 10px; border-left: 2px solid rgba(255,255,255,0.1); margin-top: 4px;">${h.note.replace(/</g, "&lt;").replace(/>/g, "&gt;")}</div></li>`;
            }
            return '';
        }).join('');
        
        historyHtml = `
            <div class="detail-section">
                <h4>Timeline</h4>
                <ul style="font-size: 0.9rem; line-height: 1.5; color: var(--text-secondary); padding-left: 20px;">
                    ${historyItems}
                </ul>
            </div>
        `;
    }

    modalBody.innerHTML = `
        <h2>${job.title}</h2>
        <h3>${job.company} • ${job.location}${job.is_promoted ? ' • 📢 Promoted listing' : ''}${isAdzuna(job) ? ' • Jobs by Adzuna' : ''}</h3>
        <div class="card-meta" style="margin: 0.6rem 0 1.2rem;">${jobDetailTags(job)}</div>

        ${job.waiting_login ? `<div style="padding: 15px; margin-bottom: 20px; background: rgba(251,191,36,0.1); border-left: 3px solid #fbbf24; border-radius: 4px;">
            🔑 <strong>The employer wants you to sign in.</strong> The applier left its page open in the
            browser it is running: log in or register there, then
            <button class="btn btn-primary" onclick="continueApply('${job.job_id}')">Continue ▶</button>
            <br><small>The applier carries on from that page. It goes on with other queued jobs meanwhile.</small>
        </div>` : ''}
        ${actionSection}

        ${applyLinkHtml}
        
        ${notesHtml}
        
        ${historyHtml}
        
        <div class="detail-section">
            <h4>AI Reasoning</h4>
            ${job.likely_clients ? `<p class="likely-clients" title="The recruiter does not name its client: the scorer's guess from the advert, not a fact">🕵️ <strong>Likely end client (a guess):</strong> ${String(job.likely_clients).replace(/&/g, '&amp;').replace(/</g, '&lt;')}</p>` : ''}
            ${reasoningHtml(job.reasoning)}
            ${factorBreakdown(job)}
        </div>
        
        ${jobChatHtml(job)}

        <div class="detail-section">
            <h4>Original Listing</h4>
            ${job.link
                ? `<a href="${job.link}" target="_blank" class="btn">View on ${listingSite(job)}</a>`
                : `<p>Added from ${job.source === 'pdf' ? 'an uploaded PDF' : 'pasted text'}: there is no listing to open. Paste the employer's application link above for Fill Now.</p>`}
        </div>
        
        <div class="detail-section">
            <details>
                <summary style="cursor: pointer; color: var(--text-secondary); font-weight: 500; text-transform: uppercase; letter-spacing: 0.05em; font-size: 0.85rem; outline: none;">View Job Description</summary>
                <div style="margin-top: 1rem; white-space: pre-wrap; font-size: 0.9rem; line-height: 1.5; color: var(--text-secondary); max-height: 300px; overflow-y: auto; padding-right: 10px;">
                    ${job.description ? job.description.replace(/</g, "&lt;").replace(/>/g, "&gt;")
                      : (job.status === 'new'
                          ? `Not fetched yet${job.fetch_attempts ? ` (${job.fetch_attempts} failed attempt${job.fetch_attempts > 1 ? 's' : ''})` : ''}: the next nightly run reads it from the listing. The job is scored once it has one.`
                          : 'No description available.')}
                </div>
            </details>
        </div>
    `;

    document.getElementById('job-modal').classList.add('active');
    setJobHash(job.job_id);
    
    // Polling logic
    if (window.currentPollInterval) clearInterval(window.currentPollInterval);
    if (isProcessing) {
        const poll = async () => {
            try {
                const res = await fetch(`/api/jobs/${jobId}`);
                if (res.ok) {
                    const updatedJob = await res.json();
                    if (!updatedJob.writing_assets && updatedJob.status !== 'generating' && updatedJob.status !== 'evaluating') {
                        const idx = allJobs.findIndex(j => j.job_id === jobId);
                        if (idx > -1) Object.assign(allJobs[idx], updatedJob);
                        renderBoard();
                        renderJobDetails(idx > -1 ? allJobs[idx] : updatedJob);
                    } else {
                        // Still at it: show the steps so far.
                        const list = document.getElementById('writing-steps');
                        if (list) list.innerHTML = writingStepsHtml(updatedJob);
                    }
                }
            } catch (e) {}
        };
        poll();
        window.currentPollInterval = setInterval(poll, 2000);
    }
}

// Regenerate's language dropdowns: English, the home country's languages
// (/api/locale) and the job's own first, then every language alphabetically
// (those again included).
let MAIN_LANGUAGES = ['English'];
fetch('/api/locale').then(r => r.json()).then(d => { MAIN_LANGUAGES = d.main_languages || MAIN_LANGUAGES; })
    .catch(() => {});
const ALL_LANGUAGES = [
    'Arabic', 'Bulgarian', 'Catalan', 'Chinese (Simplified)', 'Croatian', 'Czech', 'Danish',
    'Dutch', 'English', 'Estonian', 'Finnish', 'French', 'German', 'Greek', 'Hebrew', 'Hindi',
    'Hungarian', 'Icelandic', 'Indonesian', 'Italian', 'Japanese', 'Korean', 'Latvian',
    'Lithuanian', 'Luxembourgish', 'Norwegian', 'Polish', 'Portuguese', 'Romanian', 'Romansh',
    'Russian', 'Serbian', 'Slovak', 'Slovenian', 'Spanish', 'Swedish', 'Thai', 'Turkish',
    'Ukrainian', 'Vietnamese'
];

function languageOptions(defaultLabel, jobLanguage) {
    const esc = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
    const opts = names => names.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('');
    const own = ALL_LANGUAGES.find(l => l.toLowerCase() === String(jobLanguage || '').trim().toLowerCase());
    const main = own && !MAIN_LANGUAGES.includes(own) ? [...MAIN_LANGUAGES, own] : MAIN_LANGUAGES;
    return `<option value="">${esc(defaultLabel)}</option>`
        + `<optgroup label="Main languages">${opts(main)}</optgroup>`
        + `<optgroup label="All languages">${opts(ALL_LANGUAGES)}</optgroup>`;
}

const lastInstructions = {};

window.showRegenOptions = function(jobId, mode) {
    document.getElementById(`regen-options-${jobId}`).style.display = 'block';
    // Offer the instructions sent last time with this kind of request.
    const box = document.getElementById(`regen-instructions-${jobId}`);
    const previous = (lastInstructions[jobId] || {})[mode];
    if (box && !box.value.trim() && previous) box.value = previous;
    // Languages only mean something when documents are written.
    document.getElementById(`regen-languages-${jobId}`).style.display = mode === 'regenerate' ? '' : 'none';
    document.getElementById(`regen-mode-${jobId}`).value = mode;
    document.getElementById(`regen-submit-btn-${jobId}`).innerText = mode === 'regenerate' ? 'Start Regeneration' : 'Start Re-evaluation';
}

// The PDFs again from the Word documents as they are: no rewriting.
window.convertPdf = async function(jobId, btn) {
    const label = btn.innerText;
    btn.disabled = true;
    btn.innerText = 'Converting...';
    try {
        const res = await fetch(`/api/jobs/${jobId}/convert-pdf`, { method: 'POST' });
        const data = await res.json();
        if (!data.success) alert(data.error || 'The documents could not be converted.');
    } catch (e) {
        alert('The documents could not be converted: ' + e);
    }
    btn.disabled = false;
    btn.innerText = label;
    openJobDetails(jobId);
}

// Today's date in the existing letter and the file names: no rewriting.
window.refreshDates = async function(jobId, btn) {
    const label = btn.innerText;
    btn.disabled = true;
    btn.innerText = 'Refreshing dates...';
    try {
        const res = await fetch(`/api/jobs/${jobId}/refresh-dates`, { method: 'POST' });
        const data = await res.json();
        if (!data.success) alert(data.error || 'The dates could not be refreshed.');
        else if (!data.changed || /Note:/.test(data.message)) alert(data.message);
    } catch (e) {
        alert('The dates could not be refreshed: ' + e);
    }
    btn.disabled = false;
    btn.innerText = label;
    openJobDetails(jobId);
}

window.submitRegen = async function(jobId) {
    const mode = document.getElementById(`regen-mode-${jobId}`).value;
    const instructions = document.getElementById(`regen-instructions-${jobId}`).value;
    const body = { instructions };
    if (mode === 'regenerate') {
        // Both ticked by default; the one left out is kept as it is.
        body.documents = [['cv', 'regen-cv'], ['cover_letter', 'regen-cl']]
            .filter(([, id]) => document.getElementById(`${id}-${jobId}`).checked).map(([name]) => name);
        if (!body.documents.length) { alert('Tick the CV, the cover letter or both.'); return; }
        body.cv_language = document.getElementById(`regen-cv-lang-${jobId}`).value;
        body.cl_language = document.getElementById(`regen-cl-lang-${jobId}`).value;
    }
    
    try {
        await fetch(`/api/jobs/${jobId}/${mode}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        
        // Update local status to trigger loading UI immediately
        // Regenerating keeps the status (the card stays put) and tags it;
        // re-evaluating holds the job in 'evaluating' while it is scored.
        const idx = allJobs.findIndex(j => j.job_id === jobId);
        if (idx > -1) {
            if (mode === 'regenerate') allJobs[idx].writing_assets = true;
            else allJobs[idx].status = 'evaluating';
            renderBoard();
        }
        // A job the board does not hold (opened by link or found by the
        // search) shows its progress too: the server already has it marked.
        openJobDetails(jobId);
    } catch (e) {
        alert("Failed to start task: " + e);
    }
}

window.manualRefresh = async function(btn) {
    const originalText = btn.innerText;
    btn.innerText = '⏳ Refreshing...';
    btn.disabled = true;
    await fetchJobs();
    
    reapplyFilters();

    setTimeout(() => {
        btn.innerText = originalText;
        btn.disabled = false;
    }, 500);
}

// Export: the applications sent in a period, as a CSV (exports.py).
let exportOptions = null;
const EXPORT_NOTES = {
    orp: 'For the unemployment office: the fields of Job-Room\'s proof-of-search form, with instructions for an assistant to enter them. Exporting the same selection again keeps what was marked as entered.',
    full: 'Every field of each job, with the date applied, the employer\'s address, contact and workload.',
    custom: 'The fields you tick, in the order shown.',
};
const exportChoice = (name) => (document.querySelector('input[name="' + name + '"]:checked') || {}).value;
const exportLocalDate = (d) => d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');

function exportStoredFields() {
    try { return JSON.parse(localStorage.getItem('exportFields') || 'null'); } catch (e) { return null; }
}

function exportTickedFields() {
    return Array.from(document.querySelectorAll('#export-fields input:checked')).map(i => i.value);
}

window.exportPickFields = function(which) {
    const wanted = which === 'default' ? new Set(exportOptions.default_fields) : null;
    document.querySelectorAll('#export-fields input').forEach(i => {
        i.checked = which === 'all' ? true : which === 'none' ? false : wanted.has(i.value);
    });
};

// The board's column a job is in (renderBoard's grouping).
function exportColumnOf(job) {
    const status = job.status;
    if (['generated', 'synced', 'backlog'].includes(status)) return 'to_apply';
    if (status === 'scored') return 'rejected';
    if (['ready_to_submit', 'easy_apply', 'applying', 'failed'].includes(status)) return 'approved';
    return document.querySelector('.kanban-column[data-status="' + status + '"]') ? status : 'new';
}

// The jobs "On the board" exports: those of the ticked columns, all of them
// or only those the current filters show.
function exportBoardJobs() {
    const boxes = Array.from(document.querySelectorAll('#export-columns input'));
    const ticked = boxes.filter(i => i.checked).map(i => i.value);
    const columns = new Set(ticked);
    const filtered = document.getElementById('export-filtered').checked;
    const jobs = filtered ? Object.entries(shownJobs).flatMap(([status, list]) => columns.has(status) ? list : [])
        : allJobs.filter(job => columns.has(exportColumnOf(job)));
    const name = ticked.length === boxes.length ? 'all' : ticked.join('+');
    const names = boxes.filter(i => i.checked).map(i => i.parentElement.textContent.trim());
    document.getElementById('export-columns-summary').textContent =
        !ticked.length ? 'No column' : ticked.length === boxes.length ? 'All columns' : names.join(', ');
    return { ids: jobs.map(j => j.job_id), columns: ticked.length, label: name + (filtered ? '-filtered' : '') };
}

// Until the columns are picked by hand they follow the format: the ORP
// format wants every application of the period, and those since answered
// sit in Interviewing and Declined.
let exportColumnsPicked = false;
const EXPORT_COLUMNS = { orp: ['applied', 'interviewing', 'declined'] };

window.exportColumnsTouched = function() {
    exportColumnsPicked = true;
    exportChanged();
};

window.exportPickColumns = function(on) {
    document.querySelectorAll('#export-columns input').forEach(i => { i.checked = on; });
    exportColumnsTouched();
};

window.exportChanged = function() {
    const format = exportChoice('export-format'), period = exportChoice('export-period');
    document.getElementById('export-format-note').textContent = EXPORT_NOTES[format] || '';
    document.getElementById('export-fields-box').hidden = format !== 'custom';
    if (!exportColumnsPicked) {
        const wanted = new Set(EXPORT_COLUMNS[format] || ['applied']);
        document.querySelectorAll('#export-columns input').forEach(i => { i.checked = wanted.has(i.value); });
    }
    document.getElementById('export-period-pick').hidden = period === 'any';
    const count = exportBoardJobs().ids.length;
    document.getElementById('export-scope-note').textContent =
        count + ' job' + (count === 1 ? '' : 's') + ' in the chosen columns' +
        (period === 'any' ? '.' : ', of which those applied to in the period are exported.') +
        (format === 'orp' && period === 'any' ? ' The ORP format leaves out jobs never applied to.' : '');
    ['month', 'year', 'dates'].forEach(p => {
        document.getElementById('export-pick-' + p).hidden = p !== period;
    });
};

window.openExport = async function() {
    const status = document.getElementById('export-status');
    status.hidden = true;
    document.getElementById('export-modal').classList.add('active');
    if (!exportOptions) {
        try {
            exportOptions = await (await fetch('/api/export/options')).json();
        } catch (e) {
            status.textContent = 'The export options could not be loaded.';
            status.hidden = false;
            return;
        }
        const last = new Date(); last.setDate(1); last.setMonth(last.getMonth() - 1);   // last month
        const years = exportOptions.years.includes(last.getFullYear())
            ? exportOptions.years : [last.getFullYear()].concat(exportOptions.years);
        const yearOptions = years.map(y => '<option value="' + y + '">' + y + '</option>').join('');
        const monthName = new Intl.DateTimeFormat(undefined, { month: 'long' });
        document.getElementById('export-month').innerHTML = Array.from({ length: 12 }, (_, m) =>
            '<option value="' + String(m + 1).padStart(2, '0') + '">' + monthName.format(new Date(2000, m, 1)) + '</option>').join('');
        document.getElementById('export-month-year').innerHTML = yearOptions;
        document.getElementById('export-year').innerHTML = yearOptions;
        document.getElementById('export-month').value = String(last.getMonth() + 1).padStart(2, '0');
        document.getElementById('export-month-year').value = last.getFullYear();
        document.getElementById('export-year').value = new Date().getFullYear();
        document.getElementById('export-start').value = exportLocalDate(last);
        document.getElementById('export-end').value = exportLocalDate(new Date(last.getFullYear(), last.getMonth() + 1, 0));
        document.getElementById('export-columns').innerHTML =
            Array.from(document.querySelectorAll('.kanban-column[data-status]')).map(col => {
                const h2 = col.querySelector('h2');
                const name = (h2.getAttribute('data-title') || h2.innerText).replace(/\s*\(.*\)$/, '');
                return '<label><input type="checkbox" value="' + col.dataset.status + '"' +
                    (col.dataset.status === 'applied' ? ' checked' : '') + ' onchange="exportColumnsTouched()"> ' + name + '</label>';
            }).join('');
        const ticked = new Set(exportStoredFields() || exportOptions.default_fields);
        const long = new Set(exportOptions.long_fields);
        document.getElementById('export-fields').innerHTML = exportOptions.fields.map(f =>
            '<label class="' + (long.has(f) ? 'long' : '') + '"' + (long.has(f) ? ' title="A long text"' : '') + '>' +
            '<input type="checkbox" value="' + f + '"' + (ticked.has(f) ? ' checked' : '') + '> ' + f + '</label>').join('');
    }
    exportChanged();
};

// The columns menu closes on a click anywhere else.
document.addEventListener('click', (event) => {
    const menu = document.getElementById('export-columns-menu');
    if (menu && menu.open && !menu.contains(event.target)) menu.open = false;
});

window.closeExport = function() {
    document.getElementById('export-modal').classList.remove('active');
};

window.submitExport = async function() {
    const status = document.getElementById('export-status');
    const button = document.getElementById('export-submit');
    const show = (html) => { status.innerHTML = html; status.hidden = false; };
    const escapeHtml = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
    const format = exportChoice('export-format'), type = exportChoice('export-period');
    const period = { type };
    if (type === 'month') period.month = document.getElementById('export-month-year').value + '-' + document.getElementById('export-month').value;
    if (type === 'year') period.year = document.getElementById('export-year').value;
    if (type === 'dates') {
        period.start = document.getElementById('export-start').value;
        period.end = document.getElementById('export-end').value;
        if (!period.start || !period.end) { show('Pick the first and the last day.'); return; }
        if (period.end < period.start) { show('The last day is before the first.'); return; }
    }
    const body = { format, jobs: { type: 'jobs', ...exportBoardJobs() } };
    if (!body.jobs.columns) { show('Pick at least one column.'); return; }
    delete body.jobs.columns;
    if (!body.jobs.ids.length) { show('No job matches: nothing to export.'); return; }
    if (type !== 'any') body.jobs.period = period;
    if (format === 'custom') {
        body.fields = exportTickedFields();
        if (!body.fields.length) { show('Tick at least one field.'); return; }
        try { localStorage.setItem('exportFields', JSON.stringify(body.fields)); } catch (e) { /* not kept */ }
    }
    button.disabled = true;
    try {
        const response = await fetch('/api/export', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        const data = await response.json();
        if (!data.success) {
            show(escapeHtml(data.error || 'The export failed.'));
        } else {
            let html = data.rows + ' application' + (data.rows === 1 ? '' : 's') + ' written to <code>' +
                escapeHtml(data.path) + '</code>. <a href="' + data.download + '">Download</a>';
            if (!data.rows && type !== 'any') html += '<br>None of the chosen jobs was applied to in the period.';
            if (data.never_applied) html += '<br>' + data.never_applied + ' left out: never applied to.';
            if (data.already_entered) html += '<br>' + data.already_entered + ' already marked as entered.';
            if (data.without_town) html += '<br>' + data.without_town + ' without a town (the assistant looks it up).';
            if (data.instructions) html += '<br>Instructions: <code>' + escapeHtml(data.instructions) + '</code>';
            show(html);
        }
    } catch (e) {
        show('Network error during the export.');
    }
    button.disabled = false;
};

window.pullUpdates = async function(btn) {
    const origText = btn.textContent;
    btn.textContent = '⏳ Pulling...';
    btn.disabled = true;
    try {
        const response = await fetch('/api/system/pull', { method: 'POST' });
        const data = await response.json();
        if (data.success) {
            alert('Successfully pulled updates!\n\n' + data.output);
            window.location.reload();
        } else {
            alert('Failed to pull updates:\n\n' + data.error);
        }
    } catch (e) {
        alert('Network error while pulling updates.');
    }
    btn.textContent = origText;
    btn.disabled = false;
};

// Auto-refresh every 30 seconds unless user is interacting
setInterval(() => {
    const isDragging = document.querySelector('.dragging') !== null;
    const isModalOpen = document.getElementById('job-modal').classList.contains('active');
    const isFilterFocused = document.activeElement && (document.activeElement.classList.contains('column-filter')
        || document.activeElement.id === 'board-search');
    
    if (!isDragging && !isModalOpen && !isFilterFocused) {
        fetchJobs().then(reapplyFilters);
    }
}, 30000);

// A column's Clear filters button: its text box and score filter back to
// showing everything (the board-wide track filter and the sort stay).
window.clearColumnFilters = function(button) {
    const column = button.closest('.kanban-column');
    column.querySelectorAll('input.column-filter').forEach(input => { input.value = ''; });
    const scoreSelect = column.querySelector('.score-filter');
    if (scoreSelect) {
        scoreSelect.value = '';
        try { localStorage.setItem('minScore:' + column.id, ''); } catch (e) {}
    }
    renderBoard();
}

// Selecting cards for a bulk action. Each column keeps its own selection,
// by job id, so it survives the board being redrawn every 30 seconds.
const selections = {};
function selectionFor(status) {
    return selections[status] || (selections[status] = new Set());
}
function isSelected(status, jobId) {
    return selectionFor(status).has(jobId);
}

// What the menu offers for the cards selected in each column - the same moves
// the detail view offers there. `status` moves them; `run` starts something.
const FILL = { label: '📝 Fill Now', run: 'fill' };
const APPLY = { label: '📤 Apply Now', run: 'apply' };
const REEVALUATE = { label: 'Re-evaluate', run: 'reevaluate' };
const REGENERATE = { label: '🔄 Regenerate documents', run: 'regenerate' };
const REJECT = { label: '✗ Discard', status: 'rejected' };
const DECLINED = { label: 'Mark as Declined', status: 'declined' };
const BULK_ACTIONS = {
    new: [REEVALUATE, REJECT],
    to_apply: [{ label: '✓ Approve', status: 'approved' }, FILL, APPLY, REEVALUATE, REJECT],
    approved: [FILL, APPLY, REGENERATE, { label: 'Mark as Applied', status: 'applied' },
               { label: 'Mark as Failed', status: 'failed' }, REJECT],
    applied: [{ label: 'Mark as Interviewing', status: 'interviewing' }, DECLINED],
    interviewing: [{ label: 'Back to Applied', status: 'applied' }, DECLINED],
    declined: [{ label: 'Back to Applied', status: 'applied' }, { label: 'Back to Interviewing', status: 'interviewing' }],
    rejected: [{ label: 'Return to To Do', status: 'to_apply' }, REEVALUATE],
};

function columnFor(status) {
    return document.querySelector(`.kanban-column[data-status="${status}"]`);
}

// The checkbox and menu above a column's cards, created the first time.
function selectionBar(status) {
    const column = columnFor(status);
    if (!column) return null;
    let bar = column.querySelector('.selection-bar');
    if (!bar) {
        bar = document.createElement('div');
        bar.className = 'selection-bar';
        bar.innerHTML = `
            <label class="select-all"><input type="checkbox" onchange="selectAllVisible('${status}', this.checked)"> Select all</label>
            <select class="bulk-actions" onchange="runBulkAction('${status}', this)"></select>`;
        column.insertBefore(bar, column.querySelector('.kanban-cards'));
    }
    return bar;
}

function visibleCards(status) {
    const column = columnFor(status);
    return column ? [...column.querySelectorAll('.kanban-cards .card')].filter(c => c.style.display !== 'none') : [];
}

// Bring the bar in line with the selection: the "Select all" box's state, and
// the menu, which shows only while something is selected.
function renderSelectionBar(status) {
    const bar = selectionBar(status);
    if (!bar) return;
    const selected = selectionFor(status);
    const visible = visibleCards(status);
    const all = bar.querySelector('.select-all input');
    all.checked = visible.length > 0 && visible.every(c => selected.has(c.dataset.id));
    all.indeterminate = !all.checked && selected.size > 0;
    all.disabled = visible.length === 0;
    const menu = bar.querySelector('.bulk-actions');
    // Hidden, not removed, so the cards below never move when it appears.
    menu.style.visibility = selected.size ? '' : 'hidden';
    if (!selected.size) return;
    const actions = (BULK_ACTIONS[status] || []).map((action, i) => {
        let blocked = '';
        if (action.run === 'apply' && !window.applyPolicy.submit_allowed) blocked = window.applyPolicy.reason;
        if (action.run === 'fill' && window.applyPolicy.fill_allowed === false) blocked = window.applyPolicy.reason;
        return `<option value="${i}" ${blocked ? 'disabled' : ''} title="${(blocked || '').replace(/"/g, '&quot;')}">${action.label}</option>`;
    });
    menu.innerHTML = `<option value="">${selected.size} selected - choose an action…</option>` + actions.join('')
        + `<option value="clear">Clear selection</option>`;
}

// Tick the card boxes to match the selection, then redraw the bar.
function syncSelection(status) {
    const column = columnFor(status);
    if (!column) return;
    const selected = selectionFor(status);
    column.querySelectorAll('.card').forEach(card => {
        const box = card.querySelector('.card-select');
        if (box) box.checked = selected.has(card.dataset.id);
        card.classList.toggle('selected', selected.has(card.dataset.id));
    });
    renderSelectionBar(status);
}

window.toggleCardSelection = function(status, jobId, checked) {
    if (checked) selectionFor(status).add(jobId); else selectionFor(status).delete(jobId);
    syncSelection(status);
}

// "Select all" takes only the cards on screen: not those a filter hides, nor
// those behind Load More.
window.selectAllVisible = function(status, checked) {
    const selected = selectionFor(status);
    if (checked) visibleCards(status).forEach(c => selected.add(c.dataset.id));
    else selected.clear();
    syncSelection(status);
}

window.runBulkAction = async function(status, menu) {
    const choice = menu.value;
    menu.value = '';
    if (!choice) return;
    const selected = selectionFor(status);
    if (choice === 'clear') { selected.clear(); syncSelection(status); return; }
    const action = (BULK_ACTIONS[status] || [])[Number(choice)];
    const ids = [...selected];
    if (!action || !ids.length) return;
    const n = ids.length === 1 ? '1 job' : `${ids.length} jobs`;

    if (action.run === 'fill' || action.run === 'apply') {
        // triggerApply asks for its own confirmation.
        if (await triggerApply(ids, action.run === 'apply')) { selected.clear(); syncSelection(status); }
        return;
    }
    let note = null;
    if (action.status === 'declined') {
        note = prompt(`Why did the employer decline ${n === '1 job' ? 'it' : 'them'}? (Saved on each job; leave empty for none.)`);
        if (note === null) return;                 // Cancel
        note = note.trim() || null;
    }
    const question = action.run === 'reevaluate'
        ? `Re-evaluate ${n}? They are scored again one after another; jobs you approved or applied to stay where they are.`
        : action.run === 'regenerate'
        ? `Regenerate the CV and cover letter for ${n}? They are rewritten one after another, in each advert's language, replacing the current documents.`
        : `${action.label.replace(/^[^A-Za-z]+/, '')}: ${n}?`
          + (action.status === 'approved' ? '\n\nDocuments are written for each one that has none, one after another.' : '');
    // Declining already asked for the reason; that answer is the confirmation.
    if (action.status !== 'declined' && !confirm(question)) return;
    try {
        const res = await fetch('/api/jobs/bulk', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(action.run === 'reevaluate' || action.run === 'regenerate'
                ? { job_ids: ids, action: action.run }
                : { job_ids: ids, action: 'status', status: action.status, notes: note })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || res.statusText);
        selected.clear();
        await fetchJobs();
        if (data.skipped) alert(`${data.skipped} of them were skipped: a background run is working on them.`);
        (data.generating || []).forEach(id => {
            const job = findJob(id);
            if (job) job.writing_assets = true;
        });
        if ((data.generating || []).length) {
            renderBoard();
            // Written one after another, so the later ones get longer to wait.
            data.generating.forEach((id, i) => waitForAssets(id, 60 * (i + 1)));
        }
    } catch (e) {
        alert('Could not run the action: ' + e.message);
    }
}

window.changeJobStatus = async function(jobId, newStatus) {
    try {
        const res = await fetch(`/api/jobs/${jobId}/status`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ status: newStatus })
        });
        const data = await res.json().catch(() => ({}));

        const idx = allJobs.findIndex(j => j.job_id === jobId);
        if (idx > -1) {
            allJobs[idx].status = newStatus;
            // Approving commissions the documents; the card stays in Approved
            // and shows that it is working until the files land.
            allJobs[idx].writing_assets = !!data.generating;
            renderBoard();
            renderStats();
            closeModal();
        }
        if (data.generating) waitForAssets(jobId);
    } catch(e) {
        alert("Failed to update status: " + e);
    }
}

// Poll a job whose documents are being written until the server says they
// are done, then redraw so the badge clears and the files show up.
async function waitForAssets(jobId, attempts = 60) {
    for (let i = 0; i < attempts; i++) {
        await new Promise(r => setTimeout(r, 5000));
        let job;
        try {
            job = await (await fetch(`/api/jobs/${jobId}`)).json();
        } catch (e) {
            continue;
        }
        // Done when the server no longer lists it as being written: the
        // first file lands long before the last.
        if (!job.writing_assets) {
            await fetchJobs();
            return;
        }
    }
    const idx = allJobs.findIndex(j => j.job_id === jobId);
    if (idx > -1) { allJobs[idx].writing_assets = false; renderBoard(); }
}

window.showApplyOptions = function(jobId) {
    document.getElementById(`apply-options-${jobId}`).style.display = 'block';
};

window.showFailedOptions = function(jobId) {
    document.getElementById(`failed-options-${jobId}`).style.display = 'block';
};

window.submitApplied = async function(jobId) {
    const notes = document.getElementById(`apply-notes-${jobId}`).value;
    try {
        await fetch(`/api/jobs/${jobId}/status`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ status: 'applied', notes: notes })
        });
        const idx = allJobs.findIndex(j => j.job_id === jobId);
        if (idx > -1) {
            allJobs[idx].status = 'applied';
            allJobs[idx].application_notes = notes;
            renderBoard();
            renderStats();
            closeModal();
        }
    } catch(e) {
        alert("Failed to update status: " + e);
    }
}

window.showDeclinedOptions = function(jobId) {
    document.getElementById(`declined-options-${jobId}`).style.display = 'block';
    document.getElementById(`declined-notes-${jobId}`).focus();
};

// Like Mark as Failed: the reason goes into the job's notes and its history.
window.submitDeclined = async function(jobId) {
    const notes = document.getElementById(`declined-notes-${jobId}`).value.trim();
    if (!notes && !confirm('Mark as declined without a reason?')) return;
    try {
        const res = await fetch(`/api/jobs/${jobId}/status`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(notes ? { status: 'declined', notes } : { status: 'declined' })
        });
        if (!res.ok) throw new Error(res.statusText);
        const idx = allJobs.findIndex(j => j.job_id === jobId);
        if (idx > -1) {
            allJobs[idx].status = 'declined';
            if (notes) allJobs[idx].application_notes = notes;
            renderBoard();
            renderStats();
            closeModal();
        }
    } catch(e) {
        alert("Failed to update status: " + e);
    }
}

window.submitFailed = async function(jobId) {
    const notes = document.getElementById(`failed-notes-${jobId}`).value;
    try {
        await fetch(`/api/jobs/${jobId}/status`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ status: 'failed', notes: notes })
        });
        const idx = allJobs.findIndex(j => j.job_id === jobId);
        if (idx > -1) {
            allJobs[idx].status = 'failed';
            allJobs[idx].application_notes = notes;
            renderBoard();
            renderStats();
            closeModal();
        }
    } catch(e) {
        alert("Failed to update status: " + e);
    }
}

window.triggerScrape = async function(mode = 'full') {
    const btnFull = document.getElementById('run-scraper-btn');
    const btnEval = document.getElementById('run-eval-btn');
    const btnStop = document.getElementById('stop-pipeline-btn');
    const hoverBox = document.getElementById('pipeline-status-hover');
    
    if(btnFull) btnFull.disabled = true;
    if(btnEval) btnEval.disabled = true;
    const btnApplyStart = document.getElementById('run-apply-btn');
    if(btnApplyStart) btnApplyStart.disabled = true;
    if(btnStop) btnStop.style.display = 'inline-block';
    if(btnStop) btnStop.innerText = 'Stop';
    if(btnStop) btnStop.disabled = false;
    if(hoverBox) hoverBox.classList.add('active');
    
    try {
        await fetch('/api/scrape', { 
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode: mode })
        });
        pollScraperStatus();
    } catch (e) {
        alert("Failed to start pipeline: " + e);
        if(btnFull) btnFull.disabled = false;
        if(btnEval) btnEval.disabled = false;
        if(btnStop) btnStop.style.display = 'none';
        if(hoverBox) hoverBox.classList.remove('active');
    }
}

// Fill without sending: same run, the applier just stops at the submit
// button. Everything stays in Approved, form open in Chrome, for a human to send.
window.triggerFill = function(jobId = null) {
    return triggerApply(jobId, false);
}

window.triggerApply = async function(jobId = null, submit = true) {
    const jobIds = jobId === null ? null : [].concat(jobId);
    const what = !jobIds ? "every approved job"
        : jobIds.length === 1 ? "this job" : `these ${jobIds.length} jobs`;
    const scope = submit ? `Apply for ${what} now?` : `Fill in the form for ${what}, without sending?`;
    const detail = submit
        ? "A browser will open the employer's form, fill it from your profile and SUBMIT it."
            + "\n\nIt will not submit if any required field is empty, any question went "
            + "unanswered, or a field refused input - those stay in 'Approved', form open, for you instead."
        : "A browser will open the employer's form and fill it from your profile, then stop at the "
            + "submit button.\n\nNothing is sent. The job stays in 'Approved', form open in Chrome, so you can "
            + "check it and submit yourself.";
    if (!confirm(scope + "\n\n" + detail + "\n\nEvery step is screenshotted.")) return;

    const btnApply = document.getElementById('run-apply-btn');
    const hoverBox = document.getElementById('pipeline-status-hover');
    if (btnApply) btnApply.disabled = true;
    if (hoverBox) hoverBox.classList.add('active');

    try {
        const body = jobIds ? { job_ids: jobIds, submit } : { submit };
        const res = await fetch('/api/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        const data = await res.json();
        if (data.status === 'blocked') {
            alert(data.error);
            if (btnApply) btnApply.disabled = !window.applyPolicy.submit_allowed;
            if (hoverBox) hoverBox.classList.remove('active');
            return false;
        }
        // Queued behind a run already going: it is picked up when the job
        // before it is done - nothing to wait for here.
        if (data.status === 'queued' || data.status === 'already_queued') {
            (jobIds || []).forEach(id => {
                const job = findJob(id);
                if (job && !job.applying) job.apply_queued = true;
            });
            renderBoard();
        }
        if (jobIds) closeModal();
        pollScraperStatus();
        return true;
    } catch (e) {
        alert("Failed to start applications: " + e);
        if (btnApply) btnApply.disabled = !window.applyPolicy.submit_allowed;
        if (hoverBox) hoverBox.classList.remove('active');
    }
}

window.stopScrape = async function() {
    const btnStop = document.getElementById('stop-pipeline-btn');
    if(btnStop) {
        btnStop.disabled = true;
        btnStop.innerText = 'Stopping...';
    }
    try {
        await fetch('/api/scrape/stop', { method: 'POST' });
    } catch(e) {
        alert("Failed to request stop: " + e);
        if(btnStop) btnStop.disabled = false;
        if(btnStop) btnStop.innerText = 'Stop';
    }
}


// A single line in the header saying what the pipeline is doing. The hover
// box it replaces was invisible unless you happened to hover the controls.
window.setPipelineBanner = function(text, kind) {
    const el = document.getElementById('pipeline-banner');
    if (!el) return;
    if (!text) { el.style.display = 'none'; el.className = 'pipeline-banner'; return; }
    el.style.display = 'block';
    el.className = 'pipeline-banner' + (kind ? ' pipeline-banner-' + kind : '');
    el.innerText = text;
}

// Shown once when a run finishes: what happened, and for a single job a link
// straight to it.
window.showRunResult = function(result) {
    const el = document.getElementById('run-result');
    if (!el || !result || !result.headline) return;
    let html = `<strong>${result.ok ? '✓' : '⚠️'} ${result.headline}</strong>`;
    const jobs = result.jobs || [];
    if (result.single && jobs.length === 1) {
        html += ` <a href="#" onclick="closeRunResult(); openJobDetails('${jobs[0].job_id}'); return false;">Open the application</a>`;
    } else if (jobs.length) {
        html += '<ul style="margin:0.5rem 0 0 1rem;">'
              + jobs.map(j => `<li>${j.company} - ${j.word}</li>`).join('') + '</ul>';
    }
    html += `<span class="run-result-close" onclick="closeRunResult()">&times;</span>`;
    el.innerHTML = html;
    el.className = 'run-result ' + (result.ok ? 'run-result-ok' : 'run-result-warn');
    el.style.display = 'block';
    fetchJobs();
}

window.closeRunResult = function() {
    const el = document.getElementById('run-result');
    if (el) el.style.display = 'none';
}

window.pollScraperStatus = async function() {
    const btnFull = document.getElementById('run-scraper-btn');
    const btnEval = document.getElementById('run-eval-btn');
    const btnStop = document.getElementById('stop-pipeline-btn');
    const hoverBox = document.getElementById('pipeline-status-hover');
    const stageEl = document.getElementById('pipeline-status-stage');
    const progEl = document.getElementById('pipeline-status-progress');
    const btnApply = document.getElementById('run-apply-btn');

    if (!btnFull) return;
    try {
        const res = await fetch('/api/scrape/status');
        const data = await res.json();
        
        if (data.is_running) {
            btnFull.disabled = true;
            btnEval.disabled = true;
            if (btnApply) btnApply.disabled = true;
            btnStop.style.display = 'inline-block';
            hoverBox.classList.add('active');

            // A run that has finished its work and is only holding filled forms
            // open is not "still working" - saying Stop there reads as a hang.
            if (data.awaiting_review) {
                btnStop.innerText = '✓ Close forms';
                btnStop.classList.add('btn-done');
            } else {
                btnStop.classList.remove('btn-done');
                if (!data.stop_requested) btnStop.innerText = 'Stop';
            }

            if (data.stop_requested) {
                btnStop.disabled = true;
                btnStop.innerText = 'Stopping...';
            }
            
            if (data.current_stage) {
                stageEl.innerText = data.current_stage
                    + (data.apply_queued ? ` - ${data.apply_queued} more queued` : '');
                if (data.total > 0) {
                    progEl.innerText = `${data.processed} / ${data.total} processed`;
                } else {
                    progEl.innerText = `Working...`;
                }
            }
            // The hover box only shows on hover, so mirror the stage into the
            // header where it is visible without going looking for it.
            setPipelineBanner(data.current_stage, data.awaiting_review ? 'done' : 'busy');

            setTimeout(pollScraperStatus, 2000); // Check every 2s
        } else {
            setPipelineBanner('', null);
            if (data.last_result) showRunResult(data.last_result);
            if (btnFull.disabled) {
                // If it was running and now it's not, refresh the board
                btnFull.disabled = false;
                btnEval.disabled = false;
                if (btnApply) btnApply.disabled = !window.applyPolicy.submit_allowed;
                btnStop.style.display = 'none';
                btnStop.disabled = false;
                btnStop.innerText = 'Stop';
                hoverBox.classList.remove('active');
                fetchJobs();
            } else {
                btnFull.disabled = false;
                btnEval.disabled = false;
                if (btnApply) btnApply.disabled = !window.applyPolicy.submit_allowed;
                btnStop.style.display = 'none';
                hoverBox.classList.remove('active');
            }
        }
    } catch(e) {}
}

function setupDragAndDrop() {
    const cards = document.querySelectorAll('.card');
    const columns = document.querySelectorAll('.kanban-cards');

    cards.forEach(card => {
        card.addEventListener('dragstart', () => {
            card.classList.add('dragging');
        });

        card.addEventListener('dragend', () => {
            card.classList.remove('dragging');
        });
    });

    // The columns outlive every redraw, so their handlers go on once: added
    // on each renderBoard they piled up, and one drop sent dozens of moves.
    columns.forEach(col => {
        if (col.dataset.dropReady) return;
        col.dataset.dropReady = '1';
        col.addEventListener('dragover', e => {
            e.preventDefault();
            const afterElement = getDragAfterElement(col, e.clientY);
            const draggable = document.querySelector('.dragging');
            if (afterElement == null) {
                col.appendChild(draggable);
            } else {
                col.insertBefore(draggable, afterElement);
            }
        });

        col.addEventListener('drop', async e => {
            const draggable = document.querySelector('.dragging');
            if (!draggable) return;
            const newStatus = col.parentElement.dataset.status;
            const jobId = draggable.dataset.id;
            
            // Update backend
            try {
                const response = await fetch(`/api/jobs/${jobId}/status`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ status: newStatus })
                });
                if (!response.ok) {
                    console.error('Failed to update status');
                    // In a real app we'd revert the UI
                } else {
                    // Update local state
                    const jobIndex = allJobs.findIndex(j => j.job_id === jobId);
                    if (jobIndex > -1) {
                        allJobs[jobIndex].status = newStatus;
                        renderStats();
                    }
                }
            } catch (err) {
                console.error(err);
            }
        });
    });
}

function getDragAfterElement(container, y) {
    const draggableElements = [...container.querySelectorAll('.card:not(.dragging)')];

    return draggableElements.reduce((closest, child) => {
        const box = child.getBoundingClientRect();
        const offset = y - box.top - box.height / 2;
        if (offset < 0 && offset > closest.offset) {
            return { offset: offset, element: child };
        } else {
            return closest;
        }
    }, { offset: Number.NEGATIVE_INFINITY }).element;
}

// --- Add a job by URL -------------------------------------------------------

window.openAddJob = function() {
    const modal = document.getElementById('add-job-modal');
    const status = document.getElementById('add-job-status');
    if (status) { status.style.display = 'none'; status.innerHTML = ''; }
    const submit = document.getElementById('add-job-submit');
    if (submit) { submit.disabled = false; submit.innerText = 'Fetch & score'; }
    modal.classList.add('active');
    const input = document.getElementById('add-job-url');
    input.value = '';
    const file = document.getElementById('add-job-file');
    if (file) file.value = '';
    const text = document.getElementById('add-job-text');
    if (text) text.value = '';
    setAddJobPdf(null);
    updateAddJobCount();
    input.focus();
}

// An advert uploaded as a PDF: held until Fetch & score, shown with a way
// to drop it again.
window.addJobPdf = null;
function setAddJobPdf(file) {
    window.addJobPdf = file;
    const el = document.getElementById('add-job-pdf');
    if (!el) return;
    if (!file) { el.style.display = 'none'; el.innerHTML = ''; return; }
    const esc = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
    el.style.display = 'block';
    el.innerHTML = `📄 <strong>${esc(file.name)}</strong> - read as the advert `
        + `<button class="btn" style="padding: 2px 10px;" onclick="setAddJobPdf(null)">Remove</button>`;
}

// The links in the box: one per line, or anywhere in pasted text.
function addJobUrls() {
    const text = document.getElementById('add-job-url').value;
    const found = text.match(/https?:\/\/[^\s"'<>`]+/g) || [];
    return [...new Set(found.map(u => u.replace(/[.,);'"]+$/, '')))];
}

function updateAddJobCount() {
    const el = document.getElementById('add-job-count');
    if (!el) return;
    const n = addJobUrls().length;
    el.innerText = n > 1 ? `${n} links` : '';
    const submit = document.getElementById('add-job-submit');
    if (submit && !submit.disabled) submit.innerText = n > 1 ? `Fetch & score ${n}` : 'Fetch & score';
}
document.addEventListener('input', e => { if (e.target.id === 'add-job-url') updateAddJobCount(); });

// A text file of links (or a saved page of them): its links go into the box,
// one per line, after any already there, so they can be checked before sending.
window.loadAddJobFile = async function(input) {
    const file = input.files && input.files[0];
    if (!file) return;
    if (/\.pdf$/i.test(file.name) || file.type === 'application/pdf') {
        setAddJobPdf(file);                     // the advert itself, not a list of links
        input.value = '';
        return;
    }
    try {
        const text = await file.text();
        const res = await fetch('/api/links/parse', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text: text })
        });
        const urls = (await res.json()).urls || [];
        if (!urls.length) { addJobStatus(`No links found in ${file.name}.`, '#f87171'); return; }
        const box = document.getElementById('add-job-url');
        const known = new Set(addJobUrls());
        const fresh = urls.filter(u => !known.has(u));
        box.value = (box.value.trim() ? box.value.trim() + '\n' : '') + fresh.join('\n');
        updateAddJobCount();
        addJobStatus(`${fresh.length} link(s) added from ${file.name}`
                     + (fresh.length < urls.length ? ` (${urls.length - fresh.length} already in the box)` : '') + '.');
    } catch (e) {
        addJobStatus('Could not read the file: ' + e, '#f87171');
    } finally {
        input.value = '';
    }
}

window.closeAddJob = function() {
    document.getElementById('add-job-modal').classList.remove('active');
}

// The dialog's own buttons step aside while it asks about a job already on file.
function showAddJobActions(show) {
    const actions = document.getElementById('add-job-actions');
    if (actions) actions.style.display = show ? 'flex' : 'none';
}

function addJobStatus(html, colour) {
    showAddJobActions(true);
    const el = document.getElementById('add-job-status');
    el.style.display = 'block';
    el.style.color = colour || 'var(--text-secondary)';
    el.innerHTML = html;
}

window.cancelAddJobChoice = function() {
    const el = document.getElementById('add-job-status');
    el.style.display = 'none';
    el.innerHTML = '';
    showAddJobActions(true);
}

window.submitAddJob = async function(confirmed = false) {
    const urls = addJobUrls();
    const instructions = document.getElementById('add-job-instructions').value.trim();
    const pasted = (document.getElementById('add-job-text')?.value || '').trim();
    // An uploaded PDF, else pasted text, else the links.
    if (window.addJobPdf || pasted) return submitAddJobAdvert(pasted, instructions);
    if (!urls.length) { addJobStatus('Paste a link or the advert text, or upload a PDF first.', '#f87171'); return; }
    if (urls.length > 1) return submitAddJobs(urls, instructions);
    const url = urls[0];

    const submit = document.getElementById('add-job-submit');
    submit.disabled = true;
    submit.innerText = 'Working...';
    addJobStatus('Opening the page...');

    try {
        const res = await fetch('/api/jobs/from-url', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: url, instructions: instructions, confirm: confirmed })
        });
        const data = await res.json();
        if (data.status === 'exists') {
            // Already on file: re-read and re-score it only if asked to.
            const j = data.job;
            const esc = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/'/g, '&#39;');
            const column = STATUS_NAMES[j.status] || j.status;
            const after = j.protected ? `It stays in ${esc(column)}.` : 'It will be put on To Do.';
            addJobStatus(
                `<strong>This job is already in the database:</strong><br>${esc(j.title || 'Role')} at `
                + `${esc(j.company || 'Unknown')} (#${esc(j.job_id)}, ${esc(column)}).<br><br>`
                + `Fetch its description again and re-evaluate it? ${after}<br><br>`
                + '<div class="add-job-choices">'
                + '<button class="btn btn-primary" onclick="submitAddJob(true)">Fetch again &amp; re-evaluate</button>'
                + `<button class="btn" onclick="closeAddJob(); openJobDetails('${esc(j.job_id)}')">Open the existing job</button>`
                + '<button class="btn" onclick="cancelAddJobChoice()">Cancel</button>'
                + '</div>', '#fbbf24');
            showAddJobActions(false);
            submit.disabled = false; submit.innerText = 'Fetch & score';
            return;
        }
        if (data.status === 'already_running') {
            addJobStatus('Another job is being added right now - try again in a moment.', '#fbbf24');
            submit.disabled = false; submit.innerText = 'Fetch & score';
            return;
        }
        if (data.status === 'error') {
            addJobStatus(data.error, '#f87171');
            submit.disabled = false; submit.innerText = 'Fetch & score';
            return;
        }
        pollAddJob();
    } catch (e) {
        addJobStatus('Could not start: ' + e, '#f87171');
        submit.disabled = false; submit.innerText = 'Fetch & score';
    }
}

// One advert given as a PDF or as text: read, scored and put on To Do.
async function submitAddJobAdvert(text, instructions) {
    const submit = document.getElementById('add-job-submit');
    submit.disabled = true;
    submit.innerText = 'Working...';
    try {
        let res;
        if (window.addJobPdf) {
            addJobStatus(`Reading ${window.addJobPdf.name}...`);
            const form = new FormData();
            form.append('file', window.addJobPdf);
            form.append('instructions', instructions);
            res = await fetch('/api/jobs/from-pdf', { method: 'POST', body: form });
        } else {
            addJobStatus('Reading the pasted advert...');
            res = await fetch('/api/jobs/from-text', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text: text, instructions: instructions })
            });
        }
        const data = await res.json();
        if (data.status === 'already_running') {
            addJobStatus('Another job is being added right now - try again in a moment.', '#fbbf24');
        } else if (data.status !== 'started') {
            addJobStatus(data.error || 'Could not start.', '#f87171');
        } else {
            pollAddJob();
            return;
        }
    } catch (e) {
        addJobStatus('Could not start: ' + e, '#f87171');
    }
    submit.disabled = false; submit.innerText = 'Fetch & score';
}

// Several links: queued, read and scored in the background, one after another.
async function submitAddJobs(urls, instructions) {
    const submit = document.getElementById('add-job-submit');
    submit.disabled = true;
    submit.innerText = 'Working...';
    addJobStatus(`Queueing ${urls.length} links...`);
    try {
        const res = await fetch('/api/jobs/from-urls', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text: urls.join('\n'), instructions: instructions })
        });
        const data = await res.json();
        if (data.status === 'started') { pollAddJob(); return; }
        addJobStatus(data.status === 'already_running'
            ? 'Another job is being added right now - try again in a moment.' : data.error,
            data.status === 'already_running' ? '#fbbf24' : '#f87171');
    } catch (e) {
        addJobStatus('Could not start: ' + e, '#f87171');
    }
    submit.disabled = false;
    updateAddJobCount();
}

function bulkAddSummary(result) {
    const esc = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/'/g, '&#39;');
    // A real address, so the job opens in a new tab too; a plain click opens
    // it over this window, which is still there with the list when it closes.
    const link = id => `<a href="#job=${encodeURIComponent(id)}" onclick="if (event.metaKey || event.ctrlKey || `
        + `event.shiftKey) return true; openJobDetails('${esc(id)}'); return false;">`;
    const line = j => {
        const name = j.title && !j.title.startsWith('(to fetch)')
            ? `${esc(j.title)} at ${esc(j.company || 'Unknown')}` : esc(j.company || j.job_id);
        let where;
        if (j.status === 'new') where = 'not read or scored yet - the nightly run tries again';
        else if (j.status === 'rejected') where = 'Discarded (already on the board under another link)';
        else where = (j.score != null ? `${fmtScore(j.score)}/10, ` : '') + esc(STATUS_NAMES[j.status] || j.status);
        return `<li>${link(j.job_id)}${name}</a> - ${where}</li>`;
    };
    const known = (result.known || []).map(k =>
        `<li>${link(k.job_id)}#${esc(k.job_id)}</a>`
        + ` - already on the board (${esc(STATUS_NAMES[k.status] || k.status)}), not read again</li>`);
    const toDo = result.jobs.filter(j => j.status === 'to_apply').length;
    return `<strong style="color:#4ade80;">Done.</strong> ${result.queued} new link(s) read and scored; `
        + `${toDo} on To Do.<ul class="add-job-results">${result.jobs.map(line).join('')}${known.join('')}</ul>`;
}

async function pollAddJob() {
    const submit = document.getElementById('add-job-submit');
    try {
        const res = await fetch('/api/jobs/from-url/status');
        const data = await res.json();

        if (data.running) {
            if (data.stage) addJobStatus(data.stage);
            setTimeout(pollAddJob, 1500);
            return;
        }

        const result = data.result;
        submit.disabled = false;
        submit.innerText = 'Fetch & score';

        if (!result) {
            addJobStatus('Finished, but no result was reported.', '#fbbf24');
        } else if (!result.ok) {
            addJobStatus(result.error, '#f87171');
        } else if (result.bulk) {
            addJobStatus(bulkAddSummary(result), '#e2e8f0');
            updateAddJobCount();
            fetchJobs();
        } else {
            const where = result.company_identified ? '' :
                '<br><span style="color:#fbbf24;">The employer could not be identified. Add an ' +
                'instruction like "the company is X" and try again.</span>';
            const scored = result.score != null
                ? `Scored <strong>${fmtScore(result.score)}/10</strong> and put on the To Do board.`
                : 'It could not be scored, but it is on the To Do board.';
            addJobStatus(
                '<strong style="color:#4ade80;">Done.</strong> ' +
                `${result.title || 'Role'} at ${result.company || 'Unknown'}. ` +
                scored + ' Approve it to write the CV and cover letter.' + where +
                `<br><br><button class="btn btn-primary" onclick="closeAddJob(); openJobDetails('${result.job_id}')">` +
                'Open the job</button>', '#4ade80');
            fetchJobs();
        }
    } catch (e) {
        submit.disabled = false;
        submit.innerText = 'Fetch & score';
        addJobStatus('Lost track of the job: ' + e, '#f87171');
    }
}

// Ctrl/Cmd+Enter submits from the URL box (Enter starts a new line);
// Escape closes the dialog.
document.addEventListener('keydown', (e) => {
    const modal = document.getElementById('add-job-modal');
    if (!modal || !modal.classList.contains('active')) return;
    if (e.key === 'Escape') closeAddJob();
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && e.target.id === 'add-job-url') {
        e.preventDefault();
        submitAddJob();
    }
});

// --- Search settings --------------------------------------------------------

window.openSettings = function() {
    const modal = document.getElementById('settings-modal');
    const status = document.getElementById('settings-status');
    const btn = document.getElementById('settings-save');
    status.style.display = 'none';
    status.innerHTML = '';
    modal.classList.add('active');
    // Nothing is loaded yet; saving now would post two empty files.
    document.getElementById('settings-criteria').value = '';
    document.getElementById('settings-rules').value = '';
    document.getElementById('settings-listing').value = '';
    btn.disabled = true;
    btn.innerText = 'Loading...';

    fetch('/api/settings').then(r => r.json()).then(data => {
        btn.disabled = false;
        btn.innerText = 'Save';
        document.getElementById('settings-criteria').value = data.search_criteria.content;
        document.getElementById('settings-rules').value = data.rules.content;
        document.getElementById('settings-path-criteria').innerText = ' — ' + data.search_criteria.path;
        document.getElementById('settings-path-rules').innerText = ' — ' + data.rules.path;
        document.getElementById('settings-listing').value = (data.listing_pages && data.listing_pages.content) || '';
        document.getElementById('settings-path-listing').innerText = data.listing_pages ? ' — ' + data.listing_pages.path : '';
        document.getElementById('settings-pass').innerText =
            'Jobs scoring ' + data.min_pass_score + '+ go to To Do';
        window.settingsMode = data.mode;
        renderAlertSettings(data.alerts);
    }).catch(e => {
        status.style.display = 'block';
        status.style.color = '#f87171';
        status.innerText = 'Could not load the settings: ' + e;
    });
}

// Safe mode: LinkedIn is never searched, so the candidate's job alerts are the
// searches. Show what has been arriving, and what to create to match the file.
function renderAlertSettings(info) {
    const box = document.getElementById('settings-alerts');
    if (!info) { box.style.display = 'none'; box.innerHTML = ''; return; }
    const esc = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
    const recent = info.recent.length
        ? '<table style="width: 100%; font-size: 0.85rem; border-collapse: collapse;">' +
          '<tr style="text-align: left; opacity: 0.7;"><th>Alert</th><th>Emails</th><th>Jobs listed</th><th>New</th><th>At the cap</th></tr>' +
          info.recent.map(a => `<tr><td>${esc(a.alert)}</td><td>${a.emails}</td><td>${a.listed}</td><td>${a.added}</td>` +
              `<td style="color: ${a.capped ? '#fbbf24' : 'inherit'};">${a.capped}</td></tr>`).join('') + '</table>'
        : `<p style="opacity: 0.8;">${info.imap_configured
            ? 'No job-alert emails read in the last 14 days.'
            : 'IMAP is not configured, so no job-alert emails are read yet: set IMAP_HOST, IMAP_USER and IMAP_PASSWORD in .env.'}</p>`;
    const suggested = info.suggested.map(s =>
        `<li><code>${esc(s.keyword)}</code> in ${esc(s.location)}` +
        (s.wide ? ` <span style="color: #fbbf24;">- too broad for one alert; create one per country</span>` : '') +
        '</li>').join('');
    box.innerHTML = `
        <h4>Safe mode: your LinkedIn job alerts are the searches</h4>
        <p style="font-size: 0.9rem; line-height: 1.5;">LinkedIn is not searched in safe mode. New LinkedIn jobs come
            from the alerts you keep on LinkedIn (<em>Jobs &rarr; Job alerts</em>, daily, by email). Each email lists at most
            ${info.cap} jobs, so keep alerts narrow: an alert whose emails are often at the cap is missing jobs.</p>
        <h4 style="margin-top: 1rem;">Alerts seen in the last 14 days</h4>
        ${recent}
        <h4 style="margin-top: 1rem;">Alerts that match the searches below</h4>
        <ul style="font-size: 0.85rem; line-height: 1.6; padding-left: 20px;">${suggested}</ul>
        <p style="font-size: 0.85rem; opacity: 0.8;">The keywords below still drive the Adzuna search${info.adzuna_configured ? '' : ' (not configured)'}.</p>`;
    box.style.display = 'block';
}

window.closeSettings = function() {
    document.getElementById('settings-modal').classList.remove('active');
}

window.saveSettings = async function() {
    const btn = document.getElementById('settings-save');
    const status = document.getElementById('settings-status');
    btn.disabled = true;
    btn.innerText = 'Saving...';

    try {
        const res = await fetch('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                search_criteria: document.getElementById('settings-criteria').value,
                rules: document.getElementById('settings-rules').value,
                listing_pages: document.getElementById('settings-listing').value
            })
        });
        const data = await res.json();
        status.style.display = 'block';

        if (data.error) {
            status.style.color = '#f87171';
            status.innerText = data.error;
        } else {
            const p = data.parsed || {};
            let html = '<strong style="color:#4ade80;">Saved.</strong> ';
            if (p.error) {
                html += '<span style="color:#fbbf24;">But the file did not parse: ' + p.error + '</span>';
            } else {
                html += (window.settingsMode === 'safe'
                        ? `Adzuna will run ${p.searches} searches` : `The next run will make ${p.searches} searches (${p.pages} result pages)`) +
                    (p.job_types && p.job_types.length ? ` (${p.job_types.join(', ')})` : '') + ':<br>' +
                    p.keywords.map(k =>
                        `&nbsp;&nbsp;<code>${k.keyword}</code> in ${k.locations.join(', ')}`).join('<br>');
            }
            status.style.color = 'var(--text-secondary)';
            status.innerHTML = html;
        }
    } catch (e) {
        status.style.display = 'block';
        status.style.color = '#f87171';
        status.innerText = 'Could not save: ' + e;
    } finally {
        btn.disabled = false;
        btn.innerText = 'Save';
    }
}

document.addEventListener('keydown', (e) => {
    const modal = document.getElementById('settings-modal');
    if (modal && modal.classList.contains('active') && e.key === 'Escape') closeSettings();
});


// Scores are composites with decimals: always shown to two (7.25, 8.00).
function fmtScore(score) {
    const n = Number(score);
    return Number.isFinite(n) ? n.toFixed(2) : String(score);
}

// The factors the composite was built from (0-100 each), as small bars.
const FACTOR_NAMES = {
    role_fit: 'Role fit', seniority: 'Seniority', experience: 'Experience', skills: 'Skills',
    industry: 'Industry', location: 'Location', salary: 'Salary', language: 'Language',
    employer: 'Employer', growth: 'Growth',
};
function factorBreakdown(job) {
    const esc = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
    let factors = null;
    try { factors = job.factor_scores ? JSON.parse(job.factor_scores) : null; } catch (e) {}
    if (!factors) return '';
    const rows = Object.entries(factors).map(([key, value]) => `
        <div class="factor-row" title="${esc(FACTOR_NAMES[key] || key)}: ${value}/100">
            <span class="factor-name">${esc(FACTOR_NAMES[key] || key)}</span>
            <span class="factor-bar"><span style="width:${Math.max(0, Math.min(100, Number(value) || 0))}%"></span></span>
            <span class="factor-value">${Number(value) || 0}</span>
        </div>`).join('');
    const by = job.scored_by ? `<div class="factor-by">Scored by ${esc(job.scored_by)}</div>` : '';
    return `<div class="factor-breakdown">${rows}${by}</div>`;
}


// Column sorting: by last change (the default), date added, score or salary,
// highest / newest first unless the arrow is flipped. Remembered per column.
function annualSalary(job) {
    if (job.salary_annual != null && Number(job.salary_annual) > 0) return Number(job.salary_annual);
    // Jobs scored before the figure was stored: read the estimate's text.
    // It is free text ("140k-180k DKK monthly / 160k-210k CHF annual
    // equivalent", "£800-£1,200 per day"), so take the part in the comparison
    // currency, else an annual one, else the first; the middle of its range,
    // a day rate as 200 working days, a monthly figure times 12.
    const parts = String(job.estimated_salary || '').toLowerCase().split(/\s+\/\s+|;|\|/);
    const currency = String(window.SALARY_CURRENCY || '').toLowerCase();
    const part = parts.find(p => currency && p.includes(currency) && !/month|monat|mois/.test(p))
        || parts.find(p => /annual|year|p\.a\./.test(p)) || parts[0];
    const text = (part || '').replace(/(\d)[,'’](?=\d{3})/g, '$1');
    const numbers = [...text.matchAll(/(\d+(?:\.\d+)?)\s*(k|m)?/g)]
        .map(m => Number(m[1]) * (m[2] === 'k' ? 1e3 : m[2] === 'm' ? 1e6 : 1))
        .filter(n => n >= 100);
    if (!numbers.length) return null;
    const mid = numbers.length > 1 ? (numbers[0] + numbers[1]) / 2 : numbers[0];
    if (/day|daily|\/d\b|tjm|tagessatz|jour/.test(text)) return mid * 200;
    if (/month|monat|mois/.test(text)) return mid * 12;
    return mid;
}
const SORT_KEYS = {
    updated: job => job.updated_at || job.created_at || '',
    added: job => job.created_at || null,
    score: job => (job.score != null && job.score !== '' ? Number(job.score) : null),
    salary: annualSalary,
    deadline: job => job.deadline || null,
};
const SORT_LABELS = { updated: 'Changed', added: 'Added', score: 'Score', salary: 'Salary', deadline: 'Deadline' };
// Sorts only some columns offer: a closing date matters while the application is still to be sent.
const SORT_ONLY = { deadline: ['to_apply', 'approved'] };

function columnSort(column) {
    const select = column?.querySelector('.sort-select');
    return { key: select?.value || 'updated', ascending: select?.dataset.ascending === '1' };
}

function saveColumnSort(column) {
    const { key, ascending } = columnSort(column);
    try { localStorage.setItem('sort:' + column.id, JSON.stringify({ key, ascending })); } catch (e) {}
}

window.setColumnSort = function(control) {
    const column = control.closest('.kanban-column');
    if (control.value === 'deadline' && control.dataset.ascending !== '1') {
        // Soonest first is what a deadline sort is for.
        control.dataset.ascending = '1';
        const flip = column.querySelector('.sort-direction');
        if (flip) { flip.textContent = '↑'; flip.title = 'Lowest / oldest first'; }
    }
    saveColumnSort(column);
    renderBoard();
};

window.flipColumnSort = function(button) {
    const column = button.closest('.kanban-column');
    const select = column.querySelector('.sort-select');
    select.dataset.ascending = select.dataset.ascending === '1' ? '0' : '1';
    button.textContent = select.dataset.ascending === '1' ? '↑' : '↓';
    button.title = select.dataset.ascending === '1' ? 'Lowest / oldest first' : 'Highest / newest first';
    saveColumnSort(column);
    renderBoard();
};

// Every column gets the control next to its filters, its last choice restored.
function addSortControls() {
    document.querySelectorAll('.kanban-column').forEach(column => {
        if (column.querySelector('.sort-select')) return;
        let saved = {};
        try { saved = JSON.parse(localStorage.getItem('sort:' + column.id) || '{}') || {}; } catch (e) {}
        let row = column.querySelector('.column-filters');
        if (!row) {
            const input = column.querySelector('input.column-filter');
            if (!input) return;
            row = document.createElement('div');
            row.className = 'column-filters';
            input.replaceWith(row);
            row.appendChild(input);
        }
        const select = document.createElement('select');
        select.className = 'column-filter sort-select';
        select.title = 'Sort by';
        select.innerHTML = Object.entries(SORT_LABELS)
            .filter(([key]) => !SORT_ONLY[key] || SORT_ONLY[key].includes(column.dataset.status))
            .map(([key, label]) => `<option value="${key}">${label}</option>`).join('');
        select.value = SORT_KEYS[saved.key] && select.querySelector(`option[value="${saved.key}"]`) ? saved.key : 'updated';
        select.dataset.ascending = saved.ascending ? '1' : '0';
        select.onchange = () => window.setColumnSort(select);
        const flip = document.createElement('button');
        flip.type = 'button';
        flip.className = 'column-filter sort-direction';
        flip.textContent = saved.ascending ? '↑' : '↓';
        flip.title = saved.ascending ? 'Lowest / oldest first' : 'Highest / newest first';
        flip.onclick = () => window.flipColumnSort(flip);
        row.append(select, flip);
        // Every column gets Clear filters beside its title.
        if (!column.querySelector('.btn-clear-filters')) {
            let header = column.querySelector('.column-header');
            const title = column.querySelector('h2');
            if (!header && title) {
                header = document.createElement('div');
                header.className = 'column-header';
                title.replaceWith(header);
                header.appendChild(title);
            }
            if (header) {
                const clear = document.createElement('button');
                clear.type = 'button';
                clear.className = 'btn-clear-filters';
                clear.textContent = 'Clear filters';
                clear.title = "Clear this column's filters";
                clear.hidden = true;
                clear.onclick = () => window.clearColumnFilters(clear);
                header.appendChild(clear);
            }
        }
    });
}
addSortControls();
document.addEventListener('DOMContentLoaded', () => { addSortControls(); if (allJobs.length) renderBoard(); });


// A job paused at an employer's sign-in wall: once logged in in its open tab,
// hand it back to the running applier, which carries on from that page.
window.continueApply = async function(jobId) {
    try {
        const res = await fetch(`/api/jobs/${jobId}/continue`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) { alert(data.error || 'Could not continue.'); return; }
        const job = findJob(jobId);
        if (job) { job.waiting_login = false; job.apply_queued = true; }
        renderBoard();
        if (document.getElementById('job-modal').classList.contains('active')) openJobDetails(jobId);
        pollScraperStatus();
    } catch (e) {
        alert('Could not continue: ' + e);
    }
};


// Stop writing a job's documents: the server stops at the next step and puts
// the earlier documents back.
window.stopWriting = async function(jobId) {
    const button = document.getElementById(`stop-writing-${jobId}`);
    if (button) { button.disabled = true; button.textContent = 'Stopping...'; }
    try {
        await fetch(`/api/jobs/${jobId}/stop-writing`, { method: 'POST' });
    } catch (e) {
        console.log('Stop failed: ' + e);
        if (button) { button.disabled = false; button.textContent = '⏹ Stop'; }
    }
};

// The steps of a generation so far: done ones with a tick and how long they
// took, the current one with a spinner and how long it has been running.
function writingStepsHtml(job) {
    const steps = job.writing_steps || [];
    if (!steps.length) return '<li class="step-current">⏳ Starting...</li>';
    const esc = t => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
    const now = job.server_time || (Date.now() / 1000);
    const took = secs => secs < 60 ? `${Math.round(secs)} s` : `${Math.floor(secs / 60)} min ${Math.round(secs % 60)} s`;
    return steps.map(([at, message], i) => {
        const last = i === steps.length - 1;
        const until = last ? now : steps[i + 1][0];
        return `<li class="${last ? 'step-current' : 'step-done'}">${last ? '⏳' : '✓'} ${esc(message)}`
            + ` <span class="step-time">${took(Math.max(0, until - at))}</span></li>`;
    }).join('');
}


// Ask about this job: a small chat in the detail view. The server stores each
// job's conversation (job_chat_messages) and sends it to the model with every
// question; this tab keeps a copy per job, loaded when the job is opened.
const jobChats = {};

async function loadJobChat(jobId) {
    const chat = jobChats[jobId] = jobChats[jobId] || { turns: [] };
    if (chat.loaded || chat.loading) return;
    chat.loading = true;
    try {
        const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/chat`);
        if (res.ok) {
            const stored = await res.json();
            // Keep a question still waiting for its answer after the stored ones.
            chat.turns = stored.concat(chat.waiting ? chat.turns.slice(-1) : []);
            chat.loaded = true;
        }
    } catch (e) {}
    chat.loading = false;
    // Opening a job must not move the view down to the chat.
    redrawJobChat(jobId, false);
}

function chatTextHtml(text) {
    const esc = String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    return esc.replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/\n/g, '<br>');
}

function chatMessagesHtml(jobId) {
    const chat = jobChats[jobId] || { turns: [] };
    const when = t => t.created_at ? new Date(t.created_at.replace(' ', 'T')).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
    const turns = chat.turns.map(t => `<div class="chat-msg chat-${t.role}${t.error ? ' chat-error' : ''}">${chatTextHtml(t.content)}`
        + ((t.model || t.created_at) && t.role === 'assistant'
            ? `<div class="chat-model">${chatTextHtml([t.model, when(t)].filter(Boolean).join(' · '))}</div>` : '')
        + '</div>');
    if (chat.loading && !chat.turns.length) return '<div class="chat-empty">Loading the conversation…</div>';
    if (chat.waiting) turns.push('<div class="chat-msg chat-assistant chat-waiting">Thinking…</div>');
    return turns.join('') || '<div class="chat-empty">Ask anything about this job: the fit, the gaps the scorer saw, what to stress in an interview, how to answer a form question. The advert, the scoring, notes, history, the documents and your CV and dossier are sent with it.</div>';
}

function jobChatHtml(job) {
    const id = job.job_id.replace(/'/g, "\\'");
    const chat = jobChats[job.job_id];
    if (!chat || !chat.loaded) setTimeout(() => loadJobChat(job.job_id));
    return `<div class="detail-section job-chat">
        <h4>Ask about this job${chat && chat.turns.length ? ` <button class="btn btn-small chat-clear" onclick="clearJobChat('${id}')">Clear</button>` : ''}</h4>
        <div class="chat-messages" id="chat-messages">${chatMessagesHtml(job.job_id)}</div>
        <form class="chat-form" onsubmit="event.preventDefault(); askAboutJob('${id}')">
            <textarea id="chat-input" rows="2" placeholder="e.g. What would they ask me in the interview?"
                oninput="(jobChats['${id}'] = jobChats['${id}'] || { turns: [] }).draft = this.value"
                onkeydown="if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); askAboutJob('${id}'); }"
                ${chat && chat.waiting ? 'disabled' : ''}>${chat && chat.draft ? chat.draft.replace(/</g, '&lt;') : ''}</textarea>
            <button type="submit" class="btn btn-primary" ${chat && chat.waiting ? 'disabled' : ''}>Ask</button>
        </form>
    </div>`;
}

function redrawJobChat(jobId, focus = true) {
    const box = document.getElementById('chat-messages');
    const section = box && box.closest('.job-chat');
    if (!section || currentJobId() !== jobId) return;
    const job = findJob(jobId) || { job_id: jobId };
    section.outerHTML = jobChatHtml(job);
    const fresh = document.getElementById('chat-messages');
    if (fresh) fresh.scrollTop = fresh.scrollHeight;
    const input = document.getElementById('chat-input');
    if (focus && input && !input.disabled) input.focus();
}

function currentJobId() {
    return decodeURIComponent((location.hash.match(/job=([^&]+)/) || [])[1] || '');
}

window.clearJobChat = async function(jobId) {
    if (!confirm('Delete this conversation? It cannot be brought back.')) return;
    try {
        const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/chat`, { method: 'DELETE' });
        if (!res.ok) throw new Error(res.statusText);
        jobChats[jobId] = { turns: [], loaded: true };
    } catch (e) {
        alert('Could not delete the conversation: ' + e.message);
    }
    redrawJobChat(jobId);
};

window.askAboutJob = async function(jobId) {
    const input = document.getElementById('chat-input');
    const question = (input?.value || '').trim();
    const chat = jobChats[jobId] = jobChats[jobId] || { turns: [] };
    if (!question || chat.waiting) return;
    chat.turns.push({ role: 'user', content: question });
    chat.waiting = true;
    chat.draft = '';
    redrawJobChat(jobId);
    try {
        const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/ask`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ question })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.answer) throw new Error(data.error || res.statusText);
        chat.turns.push({ role: 'assistant', content: data.answer, model: data.model || '',
                          created_at: new Date().toISOString() });
    } catch (e) {
        chat.turns.push({ role: 'assistant', content: 'Could not get an answer: ' + e.message, error: true });
    }
    chat.waiting = false;
    redrawJobChat(jobId);
};


// The scorer's reasoning: "Pros:" and "Cons:" with "- " points under each,
// then any other remark as paragraphs. Reasonings written before that shape
// are one paragraph and show as one.
function reasoningHtml(text) {
    if (!text || !String(text).trim()) return '<p>No reasoning available.</p>';
    const esc = t => t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const out = [];
    let list = null;
    const flush = () => {
        if (list) out.push(`<ul class="reasoning-list">${list.join('')}</ul>`);
        list = null;
    };
    for (const raw of String(text).split('\n')) {
        const line = raw.trim().replace(/\*\*/g, '');
        if (!line) { flush(); continue; }
        const head = line.match(/^(Pros|Cons)\s*:?$/i);
        const item = line.match(/^[-•*]\s+(.*)$/);
        if (head) {
            flush();
            const name = head[1].toLowerCase();
            out.push(`<h5 class="reasoning-head reasoning-${name}">${name === 'pros' ? 'Pros' : 'Cons'}</h5>`);
        } else if (item) {
            (list = list || []).push(`<li>${esc(item[1])}</li>`);
        } else {
            flush();
            out.push(`<p>${esc(line)}</p>`);
        }
    }
    flush();
    return out.join('');
}
