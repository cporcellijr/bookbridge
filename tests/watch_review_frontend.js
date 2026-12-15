// Exercise the actual shared Discover functions rendered by each UI shell.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(0, 'utf8');
const part = (start, end) => {
    const a = source.indexOf(start);
    const b = source.indexOf(end, a + start.length);
    assert.ok(a >= 0 && b > a, start);
    return source.slice(a, b);
};
const rows = [5387, 5388, 5389, 5391, 6001, 6002].map((id, i) => ({
    source: 'BookOrbit', source_id: String(id), provider_book_id: String(id),
    provider_file_id: String(id * 10), title: i < 4 ? 'Esoterica' : ['Fertile Valley 1', 'Coven King 1'][i - 4],
    subtitle: i < 4 ? 'Part ' + (i + 1) : '', authors: 'Virgil Knightley', score: [89, 89, 89, 89, 61.1, 60.4][i], cover_url: ''
}));
const ebook = {source: 'BookOrbit', source_id: '2680', source_file_id: 26801,
    name: 'Esoterica 1.epub', display_name: 'Esoterica 1', series_name: 'Esoterica Chronicles', series_index: 1};
const review = {mode: 'review', review_source_id: 'watch:bookorbit:2680',
    query: 'esoterica 1', audiobooks: rows, ebooks: [ebook]};
const fields = new Map();
class Element {
    constructor() {
        this.value = ''; this.children = []; this.style = {}; this.disabled = false;
        this.classList = {add() {}, remove() {}, toggle() {}};
        this.label = {textContent: ''};
    }
    set innerHTML(value) { this.html = value; this.children = []; }
    get innerHTML() { return this.html; }
    appendChild(card) { this.children.push(card); }
    querySelector(selector) {
        if (selector === '.ebook-edition-label') return this.label;
        if (selector === '.ebook-card:not(.audio-only-card)') return this.children[0];
        return null;
    }
    click() { this.onclick(); }
    setAttribute() {}
}
function element(id) {
    if (!fields.has(id)) fields.set(id, new Element());
    return fields.get(id);
}
let body = review, status = 200, selected = [], requested = [], pinned = [], feedback = [];
const noop = () => {};
const ctx = {
    console: {error: noop}, URLSearchParams, AbortController, activeTab: 'search',
    watchReviewId: review.review_source_id, watchReviewSelection: null, searchHandoff: null, searchEpoch: 0,
    tabState: {search: {q: 'Esoterica'}}, views: {search: null, pairs: {}}, loadErrors: {},
    TABS: ['pairs', 'ebook_only', 'search'], selectedStorytellerUuid: '',
    selectedKeys: new Set(), renderQueueCount: noop, loadView: noop,
    inflight: {}, scrollPos: {}, selectedSearchIndex: null, editionSelectionPending: false,
    document: {getElementById: element, querySelectorAll: () => [], createElement: () => new Element()},
    $: element, T: {}, ITEM_COUNT: {}, bbPlural: (forms, n) => forms?.[n === 1 ? 'one' : 'other']?.replace('{count}', n) || String(n),
    bbFormat: (s, vals) => s.replace(/\{(\w+)\}/g, (_, key) => vals[key]),
    AUDIO_BADGES: {BookOrbit: ['BookOrbit', 'bookorbit']}, esc: v => String(v ?? ''),
    fetch: async url => {
        requested.push(url);
        return {ok: status === 200, status, json: async () => body};
    },
    clearSelection() { ctx.selectedSearchIndex = null; ctx.selectedStorytellerUuid = ''; ctx.selectedSuggestionId = null; fields.clear(); },
    setFeedback(message) { feedback.push(message); },
    renderList: noop, saveState: noop, syncControls: noop,
    acqActionsHtml: () => 'ACQUISITION_ACTIONS',
    selectSearchResult(index) { selected.push(index); },
    setSelectedEbook(...args) {
        pinned.push(args);
        element('selected_ebook_filename').value = args[0];
        element('selected_ebook_source_id').value = args[3];
        element('selected_ebook_source_file_id').value = args[5];
    },
    resetStorytellerGrid: () => ({grid: new Element(), emptyLabel: new Element()}),
    groupEbookMatches: rows => rows,
    buildEbookCard() {
        const card = new Element();
        card.onclick = () => { throw new Error('Pinned ebook opened edition picker'); };
        return card;
    },
    selectEbookCard(card, ...args) { ctx.setSelectedEbook(...args); },
};
vm.createContext(ctx);
vm.runInContext(part('    const REASON_LABELS = {', '    const MANUAL_LABELS = {'), ctx);
vm.runInContext(part('    const SEARCH_ERRORS = {', '    // Same msgids'), ctx);
vm.runInContext(part('    const P = {', '    function showSuggestionSubmitFeedback'), ctx);
vm.runInContext(part('    function searchErrorText(', '    // Live provider search'), ctx);
vm.runInContext(part('    async function runSearch() {', '    async function loadView(tab) {')
    .split('    window.clearSuggestionsSearch')[0], ctx);
vm.runInContext(part('    function searchRowHtml(', '    function renderList('), ctx);
vm.runInContext(part('    function updateAddButton()', '    function clearSelectedStorytellerCards()'), ctx);

(async () => {
    await ctx.runSearch();
    assert.deepEqual(selected, [], 'multiple saved candidates must not auto-select');
    assert.equal(pinned.at(-1)[3], '2680');
    assert.equal(pinned.at(-1)[5], 26801);
    ctx.renderSearchList();
    const html = element('resultsList').innerHTML;
    for (const row of rows) {
        assert.ok(html.includes(row.provider_book_id + ' / ' + row.provider_file_id));
        if (row.subtitle) assert.ok(html.includes(row.subtitle));
    }
    assert.ok(html.includes('Similarity 89%'));
    assert.ok(html.includes('not a confirmed match'));
    assert.ok(!html.includes('source-badge reason'), 'legacy rows have no empty or invented chips');
    assert.ok(html.includes('Several close matches: pick one'));
    assert.ok(!html.includes('other volumes ruled out'));
    const reasons = {
        same_folder: 'Same folder', same_folder_ambiguous: 'Same folder?',
        same_series: 'Same series', same_volume: 'Same volume number',
        title_author: 'Title and author similarity', edition: 'Different edition',
        subtitle_only: 'Title only partly matches', author_missing: 'Author missing, title only',
        author_conflict: 'Different credited author', authoritative: 'BookOrbit edition',
    };
    for (const [reason, label] of Object.entries(reasons)) {
        const candidate = ctx.searchRowHtml({...rows[0], match_reason: reason}, 0);
        assert.ok(candidate.includes('class="source-badge reason">' + label + '</span>'), reason);
    }
    for (const reason of [null, 'unknown', 'constructor', '__proto__']) {
        assert.ok(!ctx.searchRowHtml({...rows[0], match_reason: reason}, 0).includes('source-badge reason'));
    }
    ctx.views.search = {...review, volume_conflicts_excluded: 3,
        audiobooks: [{...rows[0], match_reason: 'same_volume'}, rows[4]]};
    ctx.renderSearchList();
    assert.ok(element('resultsList').innerHTML.includes('3 other volumes ruled out'));
    assert.ok(!element('resultsList').innerHTML.includes('Several close matches'));
    // Acquisition candidates append after the saved snapshot; display order stays saved order.
    ctx.views.search = {...review, audiobooks: [rows[4], rows[0]]};
    ctx.renderSearchList();
    assert.ok(!element('resultsList').innerHTML.includes('Several close matches'),
        'a higher-scoring arrival is not a tie');
    ctx.views.search = {...review, audiobooks: [rows[0], rows[4], rows[1]]};
    ctx.renderSearchList();
    const appended = element('resultsList').innerHTML;
    assert.ok(appended.includes('Several close matches: pick one'), 'nonadjacent top tie');
    assert.ok(appended.indexOf('5387 / 53870') < appended.indexOf('6001 / 60010'));
    assert.ok(appended.indexOf('6001 / 60010') < appended.indexOf('5388 / 53880'));
    ctx.views.search.volume_conflicts_excluded = 1;
    ctx.renderSearchList();
    assert.ok(element('resultsList').innerHTML.includes('1 other volume ruled out'));
    ctx.views.search = {...review, mode: 'search', volume_conflicts_excluded: 3,
        audiobooks: [{...rows[0], match_reason: 'same_volume'}, rows[1]]};
    ctx.renderSearchList();
    assert.ok(!element('resultsList').innerHTML.includes('Similarity'));
    assert.ok(!element('resultsList').innerHTML.includes('source-badge reason'));
    assert.ok(!element('resultsList').innerHTML.includes('Several close matches'));
    assert.ok(!element('resultsList').innerHTML.includes('other volumes ruled out'));
    ctx.views.search = review;
    assert.ok(html.includes('61.1%'));
    assert.ok(html.includes('Watched ebook'));
    assert.ok(!html.includes('ghost-row'));
    assert.ok(!html.includes('link-existing'));
    assert.ok(!html.includes('ACQUISITION_ACTIONS'));
    status = 410;
    body = {error: 'watch_ebook_unavailable'};
    await ctx.runSearch();
    assert.equal(ctx.loadErrors.search, 'watch_ebook_unavailable');
    ctx.renderSearchList();
    assert.ok(element('resultsList').innerHTML.includes('The watched ebook could not be read.'));
    status = 404;
    body = {error: 'watch_review_unavailable'};
    await ctx.runSearch();
    ctx.renderSearchList();
    assert.ok(element('resultsList').innerHTML.includes('This watch suggestion is no longer available.'));
    await ctx.runSearch();
    assert.ok(requested.every(url => new URL(url, 'http://localhost').searchParams.get('review') === 'watch:bookorbit:2680'));
    status = 200;
    body = {...review, audiobooks: rows.slice(0, 1)};
    await ctx.runSearch();
    assert.deepEqual(selected, [0], 'single candidate keeps the established review behavior');

    ctx.views.search = review;
    vm.runInContext(part('    function selectSearchResult(index) {', '    function handleScanSubmit()'), ctx);
    ctx.selectSearchResult(1);
    assert.equal(element('selected_ebook_source_id').value, '2680');
    assert.equal(element('selected_ebook_source_file_id').value, 26801);
    assert.equal(element('selected_watch_review_source_id').value, review.review_source_id);
    assert.equal(element('addToQueueBtn').disabled, false);
    assert.equal(element('selected_audio_source_id').value, '5388');
    assert.equal(element('selected_audio_provider_file_id').value, '53880');
    assert.equal(element('ebookCardGrid').children[0].children[0].textContent, 'Esoterica Chronicles #1');
    ctx.selectSearchResult(0);
    assert.equal(element('selected_ebook_source_id').value, '2680');
    assert.equal(element('addToQueueBtn').disabled, false);
    assert.equal(element('ebookCardGrid').children.length, 1);

    // Use the actual tab transition: the shared form is cleared on departure,
    // and restored only for the original cached watch result on return.
    vm.runInContext(part('    function setTab(tab, focus)', '    function renderTabCounts()'), ctx);
    ctx.setTab('pairs', false);
    assert.equal(element('selected_watch_review_source_id').value, '');
    ctx.setTab('search', false);
    assert.equal(ctx.selectedSearchIndex, 0);
    assert.equal(element('selected_ebook_source_file_id').value, 26801);
    assert.equal(element('addToQueueBtn').disabled, false);

    // Exercise the real POST conflict handler, not just the GET error path.
    vm.runInContext(part('    async function submitQueueMutation(', '    const queuePanel ='), ctx);
    ctx.FormData = class {};
    ctx.selectedSuggestionId = null;
    ctx.window = {location: {reload() { throw new Error('unexpected page reload'); }}};
    const form = {querySelector: () => ({value: review.review_source_id}), getAttribute: () => '/suggestions'};
    const calls = [];
    ctx.fetch = async (url, opts) => {
        calls.push(url);
        if (opts.method === 'POST') return {ok: false, status: 409, json: async () => ({error: 'watch_review_queue_unavailable'})};
        assert.equal(ctx.views.search, null, 'old candidates must be invalidated before refresh');
        return {ok: false, status: 410, json: async () => ({error: 'watch_ebook_unavailable'})};
    };
    await ctx.submitQueueMutation(form, 'add_to_queue', element('addToQueueBtn'));
    assert.equal(ctx.views.search, null);
    assert.equal(ctx.loadErrors.search, 'watch_ebook_unavailable');
    assert.equal(element('addToQueueBtn').disabled, true);
    ctx.selectSearchResult(0);
    assert.equal(element('addToQueueBtn').disabled, true, 'stale candidate cannot be selected');
    assert.equal(calls.length, 2);
    assert.equal(new URL(calls[1], 'http://localhost').searchParams.get('review'), review.review_source_id);

    ctx.views.search = review;
    ctx.selectSearchResult(0);
    ctx.fetch = async (_url, opts) => opts.method === 'POST'
        ? {ok: false, status: 409, json: async () => ({error: 'watch_review_queue_conflict'})}
        : {ok: true, status: 200, json: async () => review};
    await ctx.submitQueueMutation(form, 'add_to_queue', element('addToQueueBtn'));
    assert.equal(ctx.views.search, review);
    assert.equal(element('addToQueueBtn').disabled, true);
    assert.ok(feedback.at(-1).includes('already queued with a different pairing'));
    // A late conflict from Search must not clear a new Pair Suggestions selection.
    ctx.selectSearchResult(0);
    let finishPost;
    ctx.fetch = (_url, opts) => {
        assert.equal(opts.method, 'POST', 'refresh must wait until Search is active');
        return new Promise(resolve => { finishPost = resolve; });
    };
    const pendingPost = ctx.submitQueueMutation(form, 'add_to_queue', element('addToQueueBtn'));
    ctx.activeTab = 'pairs';
    ctx.selectedSuggestionId = 'new-pair';
    element('selected_ebook_filename').value = 'pair-ebook.epub';
    finishPost({ok: false, status: 409, json: async () => ({error: 'watch_review_queue_conflict'})});
    await pendingPost;
    assert.equal(ctx.views.search, null);
    assert.equal(ctx.selectedSuggestionId, 'new-pair');
    assert.equal(element('selected_ebook_filename').value, 'pair-ebook.epub');
    // Returning to Search must fetch its original review again.
    ctx.activeTab = 'search';
    ctx.fetch = async url => {
        assert.equal(new URL(url, 'http://localhost').searchParams.get('review'), review.review_source_id);
        return {ok: true, status: 200, json: async () => review};
    };
    await ctx.runSearch();
    assert.equal(ctx.views.search, review);

    ctx.selectSearchResult(0);
    ctx.fetch = async () => ({ok: false, status: 500, json: async () => ({error: 'watch_review_queue_write_failed'})});
    await ctx.submitQueueMutation(form, 'add_to_queue', element('addToQueueBtn'));
    assert.ok(feedback.at(-1).includes('Could not save the match queue'));
    assert.equal(element('addToQueueBtn').disabled, false);
    // Success arriving after the user has started another pair must not
    // clear that pair either.
    ctx.selectSearchResult(0);
    ctx.fetch = () => new Promise(resolve => { finishPost = resolve; });
    const successfulPost = ctx.submitQueueMutation(form, 'add_to_queue', element('addToQueueBtn'));
    ctx.setTab('pairs', false);
    ctx.selectedSuggestionId = 'another-pair';
    element('selected_ebook_filename').value = 'another.epub';
    finishPost({ok: true, status: 200, text: async () => '<div>queued</div>'});
    await successfulPost;
    assert.equal(ctx.selectedSuggestionId, 'another-pair');
    assert.equal(element('selected_ebook_filename').value, 'another.epub');
    console.log('Watch review UI passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
