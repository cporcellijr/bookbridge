/**
 * StoryGraph Edition Picker Modal
 * Mirrors the Hardcover flow to allow selecting specific editions.
 */

var storygraphModalState = {
    absId: null,
    bookData: null,
    selectedEditionId: null,
    linkedEditionId: null,
    selectionReady: false,
    explicitChoice: false,
    generation: 0,
    page: 1,
    hasMore: false,
    loadingPage: false,
    linking: false
};

function linkStorygraph(event) {
    event.stopPropagation();
    storygraphModalState.absId = event.currentTarget.dataset.absId;
    storygraphModalState.bookData = null;
    storygraphModalState.selectedEditionId = null;
    openStorygraphModal();
    autoResolveStorygraphBook();
}

function openStorygraphModal() {
    storygraphModalState.generation++;
    storygraphModalState.bookData = null;
    storygraphModalState.linking = false;
    document.getElementById('sg-link-btn').textContent = bbT('Link Book');
    document.getElementById('storygraph-modal').style.display = 'flex';
    showStorygraphState('loading');
}

function closeStorygraphModal() {
    storygraphModalState.generation++;
    storygraphModalState.bookData = null;
    document.getElementById('storygraph-modal').style.display = 'none';
}

function showStorygraphState(state) {
    ['loading', 'found', 'manual', 'error'].forEach(function(s) {
        const el = document.getElementById('sg-' + s);
        if (el) el.style.display = (s === state) ? 'block' : 'none';
    });
    const btn = document.getElementById('sg-link-btn');
    if (btn) btn.disabled = (state !== 'found' || !storygraphModalState.selectionReady);
}

async function autoResolveStorygraphBook() {
    const generation = ++storygraphModalState.generation;
    storygraphModalState.bookData = null;
    showStorygraphState('loading');
    try {
        const resp = await fetch('/api/storygraph/resolve?abs_id=' + encodeURIComponent(storygraphModalState.absId));
        const data = await resp.json();
        if (generation !== storygraphModalState.generation) return;
        if (resp.ok && data && data.found) {
            displayStorygraphBook(data);
            return;
        }
        if (!resp.ok) {
            document.getElementById('sg-error-msg').textContent = (data && data.message) ? bbT(data.message) : bbT('Search failed');
            showStorygraphState('error');
            return;
        }
        showStorygraphState('manual');
    } catch (err) {
        if (generation !== storygraphModalState.generation) return;
        showStorygraphState('manual');
    }
}

function showStorygraphManualInput() {
    storygraphModalState.generation++;
    storygraphModalState.bookData = null;
    showStorygraphState('manual');
    document.getElementById('sg-input').value = '';
    document.getElementById('sg-input').focus();
}

async function resolveStorygraphManualInput() {
    const input = document.getElementById('sg-input').value.trim();
    if (!input) return;
    const generation = ++storygraphModalState.generation;
    storygraphModalState.bookData = null;
    showStorygraphState('loading');
    try {
        const resp = await fetch('/api/storygraph/resolve?abs_id=' + encodeURIComponent(storygraphModalState.absId) + '&input=' + encodeURIComponent(input));
        const data = await resp.json();
        if (generation !== storygraphModalState.generation) return;
        if (resp.ok && data && data.found) {
            displayStorygraphBook(data);
            return;
        }
        document.getElementById('sg-error-msg').textContent = (data && data.message) ? bbT(data.message) : bbT('Book not found');
        showStorygraphState('error');
    } catch (err) {
        if (generation !== storygraphModalState.generation) return;
        document.getElementById('sg-error-msg').textContent = bbT('Search failed');
        showStorygraphState('error');
    }
}

function getSgFormatIcon(format, isAudio) {
    if (isAudio) return '🎧';
    var f = (format || '').toLowerCase();
    if (f.indexOf('audio') !== -1) return '🎧';
    if (f.indexOf('kindle') !== -1) return '📱';
    if (f.indexOf('ebook') !== -1 || f.indexOf('e-book') !== -1 || f.indexOf('digital') !== -1) return '📱';
    if (f.indexOf('hard') !== -1) return '📕';
    if (f.indexOf('mass market') !== -1) return '📖';
    if (f.indexOf('paper') !== -1 || f.indexOf('soft') !== -1) return '📖';
    return '📚';
}

function formatAudioDuration(seconds) {
    if (!seconds || seconds <= 0) return null;
    var hours = Math.floor(seconds / 3600);
    var mins = Math.floor((seconds % 3600) / 60);
    if (hours > 0 && mins > 0) return bbT('{hours}h {minutes}m', { hours: hours, minutes: mins });
    if (hours > 0) return bbT('{hours}h', { hours: hours });
    return bbT('{minutes}m', { minutes: mins });
}

function displayStorygraphBook(data) {
    const state = storygraphModalState;
    state.generation++;
    state.bookData = data;
    data.editions = uniqueSgEditions(data.editions || []);
    state.linkedEditionId = data.linked_edition_id ? String(data.linked_edition_id) : null;
    state.selectedEditionId = null;
    state.explicitChoice = false;
    state.selectionReady = !state.linkedEditionId;
    state.page = 1;
    state.hasMore = data.has_more === true;
    state.loadingPage = false;
    state.linking = false;
    document.getElementById('sg-link-btn').textContent = bbT('Link Book');
    document.getElementById('sg-page-error').textContent = '';
    if (state.linkedEditionId) {
        selectSavedSgEdition();
    } else if (data.editions.length) {
        state.selectedEditionId = String(data.editions[0].id);
    }
    
    document.getElementById('sg-title').textContent = data.title || bbT('Unknown Title');
    document.getElementById('sg-author').textContent = data.author || bbT('Unknown Author');

    var link = document.getElementById('sg-found-url');
    if (link) {
        link.href = data.url || '#';
        link.textContent = data.linked ? bbT('Open current StoryGraph link') : bbT('Open in StoryGraph');
    }

    renderStorygraphEditions();
    showStorygraphState('found');
}

function uniqueSgEditions(editions) {
    const seen = new Set();
    return editions.filter(function(ed) {
        if (!ed || !ed.id || seen.has(String(ed.id))) return false;
        seen.add(String(ed.id));
        return true;
    });
}

function selectSavedSgEdition() {
    const state = storygraphModalState;
    if (!state.explicitChoice && state.linkedEditionId &&
        state.bookData.editions.some(ed => String(ed.id) === state.linkedEditionId)) {
        state.selectedEditionId = state.linkedEditionId;
        state.selectionReady = true;
    }
}

function renderStorygraphEditions() {
    const state = storygraphModalState;
    const data = state.bookData;
    var container = document.getElementById('sg-editions');
    if (container) {
        container.replaceChildren();

        var hasEditions = data.editions && data.editions.length > 0;
        if (hasEditions) {
            var linkedId = state.linkedEditionId;

            data.editions.forEach(function(ed) {
                var edId = String(ed.id);
                var isSelected = state.selectionReady && edId === state.selectedEditionId;
                var isLinked = (edId === linkedId);

                var edIsAudio = (ed.is_audio === true) ||
                    (ed.is_audio === undefined && ed.format && ed.format.toLowerCase().indexOf('audio') !== -1);

                var div = document.createElement('div');
                div.className = 'hc-edition-option' + (isSelected ? ' selected' : '');
                div.dataset.editionId = edId;
                div.dataset.pages = ed.pages || '';
                div.dataset.audioSeconds = ed.audio_seconds || '';
                div.dataset.isAudio = edIsAudio ? '1' : '0';
                div.onclick = function() { selectSgEdition(div); };

                var iconDiv = document.createElement('div');
                iconDiv.className = 'hc-edition-icon';
                iconDiv.textContent = getSgFormatIcon(ed.format, edIsAudio);

                var mainDiv = document.createElement('div');
                mainDiv.className = 'hc-edition-main';

                var formatSpan = document.createElement('span');
                formatSpan.className = 'hc-edition-format';
                var format = ed.format && ed.format !== 'Unknown'
                    ? ed.format
                    : (edIsAudio ? bbT('Audiobook') : bbT('Unknown format'));
                formatSpan.textContent = ed.title || format;

                if (isLinked) {
                    var linkedBadge = document.createElement('span');
                    linkedBadge.className = 'hc-edition-linked';
                    linkedBadge.textContent = bbT('Linked');
                    formatSpan.appendChild(linkedBadge);
                }

                var detailsDiv = document.createElement('div');
                detailsDiv.className = 'hc-edition-details';

                var detailParts = [];
                if (ed.title) detailParts.push(format);
                if (ed.language) detailParts.push(ed.language);
                if (edIsAudio) {
                    var dur = formatAudioDuration(ed.audio_seconds);
                    if (dur) detailParts.push(dur);
                } else if (ed.pages && ed.pages > 0) {
                    detailParts.push(bbPlural(bbT('{count} pages'), ed.pages));
                }
                if (ed.publisher) detailParts.push(ed.publisher);
                if (ed.publication_date) detailParts.push(ed.publication_date);
                if (ed.isbn) detailParts.push(bbT('ISBN/UID: {isbn}', { isbn: ed.isbn }));
                (detailParts.length ? detailParts : [bbT('No details')]).forEach(function(value) {
                    var detail = document.createElement('span');
                    detail.className = 'hc-edition-detail';
                    detail.textContent = value;
                    detailsDiv.appendChild(detail);
                });

                mainDiv.appendChild(formatSpan);
                mainDiv.appendChild(detailsDiv);
                div.appendChild(iconDiv);
                div.appendChild(mainDiv);
                container.appendChild(div);
            });
        }

        // "No specific edition" option
        var noneDiv = document.createElement('div');
        noneDiv.className = 'hc-edition-option hc-edition-none' + (state.selectionReady && state.selectedEditionId === null ? ' selected' : '');
        noneDiv.dataset.editionId = '';
        noneDiv.onclick = function() { selectSgEdition(noneDiv); };

        var noneIcon = document.createElement('div');
        noneIcon.className = 'hc-edition-icon';
        noneIcon.textContent = '—';

        var noneMain = document.createElement('div');
        noneMain.className = 'hc-edition-main';

        var noneFormat = document.createElement('span');
        noneFormat.className = 'hc-edition-format';
        noneFormat.textContent = bbT('No specific edition');

        var noneDetails = document.createElement('div');
        noneDetails.className = 'hc-edition-details';
        noneDetails.textContent = bbT('Track on StoryGraph without progress sync');

        noneMain.appendChild(noneFormat);
        noneMain.appendChild(noneDetails);
        noneDiv.appendChild(noneIcon);
        noneDiv.appendChild(noneMain);
        container.appendChild(noneDiv);
    }

    updateSgPageControls();
    document.getElementById('sg-link-btn').disabled = !state.selectionReady || state.linking;
}

function updateSgPageControls() {
    const state = storygraphModalState;
    const button = document.getElementById('sg-load-more');
    button.style.display = state.hasMore ? '' : 'none';
    button.disabled = state.loadingPage || state.linking;
    button.textContent = state.loadingPage ? bbT('Loading...') : bbT('Load more');
    document.getElementById('sg-selection-hint').textContent = state.selectionReady
        ? '' : bbT('Choose an edition before linking.');
}

async function loadMoreStorygraphEditions() {
    const state = storygraphModalState;
    if (!state.bookData || !state.hasMore || state.loadingPage || state.linking) return;
    const generation = state.generation;
    const page = state.page + 1;
    state.loadingPage = true;
    document.getElementById('sg-page-error').textContent = '';
    updateSgPageControls();
    try {
        const resp = await fetch('/api/storygraph/editions?abs_id=' + encodeURIComponent(state.absId)
            + '&book_id=' + encodeURIComponent(state.bookData.book_id) + '&page=' + page);
        const result = await resp.json();
        if (generation !== state.generation) return;
        if (!resp.ok || !result || !Array.isArray(result.editions)) {
            throw new Error('edition page request failed');
        }
        const previousCount = state.bookData.editions.length;
        state.bookData.editions = uniqueSgEditions(state.bookData.editions.concat(result.editions));
        state.page = page;
        state.hasMore = result.has_more === true && state.bookData.editions.length > previousCount;
        selectSavedSgEdition();
        renderStorygraphEditions();
    } catch (err) {
        if (generation !== state.generation) return;
        document.getElementById('sg-page-error').textContent = bbT('Failed to load StoryGraph editions');
    } finally {
        if (generation === state.generation) {
            state.loadingPage = false;
            updateSgPageControls();
        }
    }
}

function selectSgEdition(div) {
    if (storygraphModalState.linking) return;
    document.querySelectorAll('#sg-editions .hc-edition-option').forEach(function(el) {
        el.classList.remove('selected');
    });
    div.classList.add('selected');
    storygraphModalState.selectedEditionId = div.dataset.editionId || null;
    storygraphModalState.explicitChoice = true;
    storygraphModalState.selectionReady = true;
    document.getElementById('sg-link-btn').disabled = false;
    updateSgPageControls();
}

async function linkSelectedStorygraphBook() {
    const state = storygraphModalState;
    const data = state.bookData;
    const editionId = state.selectedEditionId;
    if (!data || !data.book_id || !state.selectionReady || state.linking) return;
    const generation = ++state.generation;
    state.linking = true;
    state.loadingPage = false;
    updateSgPageControls();
    
    var pages = null;
    var audioSeconds = null;
    if (data.editions) {
        const ed = data.editions.find(function(e) { return e.id == editionId; });
        if (ed) {
            pages = ed.pages;
            audioSeconds = ed.audio_seconds;
        }
    }

    const button = document.getElementById('sg-link-btn');
    button.disabled = true;
    button.textContent = bbT('Linking...');

    try {
        const resp = await fetch('/link-storygraph/' + storygraphModalState.absId, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                book_id: data.book_id,
                edition_id: editionId,
                pages: pages,
                audio_seconds: audioSeconds,
                title: data.title || '',
                url: data.url || ''
            })
        });

        if (!resp.ok) {
            const payload = await resp.json().catch(function() { return {}; });
            throw new Error(payload.error || bbT('Link failed'));
        }

        if (generation !== state.generation) return;
        closeStorygraphModal();
        window.location.reload();
    } catch (err) {
        if (generation !== state.generation) return;
        const errEl = document.getElementById('sg-error-msg');
        if (errEl) errEl.textContent = err.message || bbT('Link failed');
        showStorygraphState('error');
    } finally {
        if (generation === state.generation) {
            state.linking = false;
            button.textContent = bbT('Link Book');
            updateSgPageControls();
        }
    }
}
