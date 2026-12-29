/**
 * Hardcover Edition Picker Modal
 * Allows users to select which edition to use when linking a book to Hardcover.
 */

// Modal state
var hardcoverModalState = {
    absId: null,
    bookData: null,
    selectedEditionId: null,
    linkedEditionId: null,
    generation: 0
};

function linkHardcover(event) {
    event.stopPropagation();
    hardcoverModalState.absId = event.currentTarget.dataset.absId;
    hardcoverModalState.bookData = null;
    hardcoverModalState.selectedEditionId = null;
    document.getElementById('hc-input').value = '';
    openHardcoverModal();
    loadHardcoverBlocked(hardcoverModalState.absId);
    resolveHardcoverBook('');
}

async function loadHardcoverBlocked(absId) {
    const row = document.getElementById('hc-block');
    row.style.display = 'none';
    try {
        const resp = await fetch('/api/hardcover/block/' + encodeURIComponent(absId));
        if (!resp.ok || absId !== hardcoverModalState.absId) return;
        document.getElementById('hc-blocked').checked = (await resp.json()).blocked;
        row.style.display = 'flex';
    } catch (err) {
        // Without an answer the choice stays hidden instead of showing a wrong one.
    }
}

async function setHardcoverBlocked(box) {
    const blocked = box.checked;
    box.disabled = true;
    let saved = false;
    try {
        const resp = await fetch('/api/hardcover/block/' + encodeURIComponent(hardcoverModalState.absId), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ blocked: blocked })
        });
        saved = resp.ok;
    } catch (err) {
        // A lost connection leaves the choice as it was.
    }
    if (!saved) box.checked = !blocked;
    box.disabled = false;
}

function openHardcoverModal() {
    document.getElementById('hardcover-modal').style.display = 'flex';
    showHcState('loading');
}

function closeHardcoverModal() {
    hardcoverModalState.generation++;
    document.getElementById('hardcover-modal').style.display = 'none';
}

function showHcState(state) {
    ['loading', 'found', 'results', 'error'].forEach(function(s) {
        document.getElementById('hc-' + s).style.display = (s === state) ? 'block' : 'none';
    });
    document.getElementById('hc-link-btn').disabled = (state !== 'found');
    announceTrackerState('hc', state);
}

async function resolveHardcoverBook(params) {
    const generation = ++hardcoverModalState.generation;
    let message = bbT('Search failed');
    showHcState('loading');
    try {
        const resp = await fetch('/api/hardcover/resolve?abs_id=' + encodeURIComponent(hardcoverModalState.absId) + params);
        const data = await resp.json();
        if (generation !== hardcoverModalState.generation) return;
        if (data.found) {
            displayBookWithEditions(data);
            return;
        }
        if (data.results) {
            showTrackerResults('hc', data.results, function(book) {
                resolveHardcoverBook('&book_id=' + encodeURIComponent(book.book_id));
            });
            showHcState('results');
            return;
        }
        message = data.message || bbT('Book not found');
    } catch (err) {
        if (generation !== hardcoverModalState.generation) return;
    }
    document.getElementById('hc-error-msg').textContent = message;
    showHcState('error');
}

async function searchHardcoverBooks() {
    const text = document.getElementById('hc-input').value.trim();
    if (text) await resolveHardcoverBook('&input=' + encodeURIComponent(text));
}

function getFormatIcon(format) {
    var f = (format || '').toLowerCase();
    if (f.includes('audio') || f.includes('audible')) return '🎧';
    if (f.includes('hard')) return '📕';
    if (f.includes('paper') || f.includes('soft')) return '📖';
    if (f.includes('ebook') || f.includes('kindle') || f.includes('digital')) return '📱';
    return '📚';
}

function createSvgIcon(type) {
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');

    if (type === 'clock') {
        var circle = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
        circle.setAttribute('cx', '12');
        circle.setAttribute('cy', '12');
        circle.setAttribute('r', '10');
        var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path.setAttribute('d', 'M12 6v6l4 2');
        svg.appendChild(circle);
        svg.appendChild(path);
    } else if (type === 'book') {
        var path1 = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path1.setAttribute('d', 'M4 19.5A2.5 2.5 0 0 1 6.5 17H20');
        var path2 = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path2.setAttribute('d', 'M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z');
        svg.appendChild(path1);
        svg.appendChild(path2);
    }
    return svg;
}

function displayBookWithEditions(data) {
    hardcoverModalState.bookData = data;
    hardcoverModalState.linkedEditionId = data.linked_edition_id || null;
    hardcoverModalState.selectedEditionId = null;
    document.getElementById('hc-title').textContent = data.title || bbT('Unknown Title');
    document.getElementById('hc-author').textContent = data.author || bbT('Unknown Author');

    var container = document.getElementById('hc-editions');
    container.replaceChildren();

    var hasEditions = data.editions && data.editions.length > 0;
    var linkedId = data.linked_edition_id ? String(data.linked_edition_id) : null;

    if (hasEditions) {
        var preSelectId = linkedId || String(data.editions[0].id);

        data.editions.forEach(function(ed) {
            var edId = String(ed.id);
            var isSelected = (edId === preSelectId);
            var isLinked = (edId === linkedId);

            var div = document.createElement('button');
            div.type = 'button';
            div.className = 'hc-edition-option' + (isSelected ? ' selected' : '');
            div.ariaPressed = String(isSelected);
            div.dataset.editionId = ed.id;
            div.dataset.pages = ed.pages || '';
            div.dataset.audioSeconds = ed.audio_seconds || '';
            div.onclick = function() { selectEdition(div); };

            // Icon section
            var iconDiv = document.createElement('span');
            iconDiv.className = 'hc-edition-icon';
            iconDiv.textContent = getFormatIcon(ed.format);

            // Main content section
            var mainDiv = document.createElement('span');
            mainDiv.className = 'hc-edition-main';

            var formatSpan = document.createElement('span');
            formatSpan.className = 'hc-edition-format';
            formatSpan.textContent = ed.title || ed.format || bbT('Unknown');

            // Add "Currently linked" badge if this is the linked edition
            if (isLinked) {
                var linkedBadge = document.createElement('span');
                linkedBadge.className = 'hc-edition-linked';
                linkedBadge.textContent = bbT('Linked');
                formatSpan.appendChild(linkedBadge);
            }

            var detailsDiv = document.createElement('span');
            detailsDiv.className = 'hc-edition-details';

            [ed.title && ed.format, ed.language, ed.publisher].filter(Boolean).forEach(function(value) {
                var detail = document.createElement('span');
                detail.className = 'hc-edition-detail';
                detail.textContent = value;
                detailsDiv.appendChild(detail);
            });

            // Add duration or pages
            if (ed.audio_seconds && ed.audio_seconds > 0) {
                var hours = Math.floor(ed.audio_seconds / 3600);
                var mins = Math.floor((ed.audio_seconds % 3600) / 60);
                var durDetail = document.createElement('span');
                durDetail.className = 'hc-edition-detail';
                durDetail.appendChild(createSvgIcon('clock'));
                durDetail.appendChild(document.createTextNode(bbT('{hours}h {minutes}m', { hours: hours, minutes: mins })));
                detailsDiv.appendChild(durDetail);
            } else if (ed.pages && ed.pages > 0) {
                var pageDetail = document.createElement('span');
                pageDetail.className = 'hc-edition-detail';
                pageDetail.appendChild(createSvgIcon('book'));
                pageDetail.appendChild(document.createTextNode(bbT('{count} pp', { count: ed.pages })));
                detailsDiv.appendChild(pageDetail);
            }

            // Add year
            if (ed.year) {
                var yearDetail = document.createElement('span');
                yearDetail.className = 'hc-edition-detail';
                yearDetail.textContent = ed.year;
                detailsDiv.appendChild(yearDetail);
            }

            mainDiv.appendChild(formatSpan);
            mainDiv.appendChild(detailsDiv);

            div.appendChild(iconDiv);
            div.appendChild(mainDiv);
            container.appendChild(div);

            if (isSelected) {
                hardcoverModalState.selectedEditionId = ed.id;
            }
        });
    }

    // "No specific edition" option — always appended at the end
    var noneDiv = document.createElement('button');
    noneDiv.type = 'button';
    noneDiv.className = 'hc-edition-option hc-edition-none' + (!hasEditions && !linkedId ? ' selected' : '');
    noneDiv.ariaPressed = String(!hasEditions && !linkedId);
    noneDiv.dataset.editionId = '';
    noneDiv.dataset.pages = '';
    noneDiv.dataset.audioSeconds = '';
    noneDiv.onclick = function() { selectEdition(noneDiv); };

    var noneIcon = document.createElement('span');
    noneIcon.className = 'hc-edition-icon';
    noneIcon.textContent = '\u2014';

    var noneMain = document.createElement('span');
    noneMain.className = 'hc-edition-main';

    var noneFormat = document.createElement('span');
    noneFormat.className = 'hc-edition-format';
    noneFormat.textContent = bbT('No specific edition');

    var noneDetails = document.createElement('span');
    noneDetails.className = 'hc-edition-details';
    noneDetails.textContent = bbT('Track on Hardcover without progress sync');

    noneMain.appendChild(noneFormat);
    noneMain.appendChild(noneDetails);
    noneDiv.appendChild(noneIcon);
    noneDiv.appendChild(noneMain);
    container.appendChild(noneDiv);

    resetTrackerFilter('hc', hasEditions ? data.editions.length : 0);
    showHcState('found');
    document.getElementById('hc-link-btn').disabled =
        linkedId !== null && hardcoverModalState.selectedEditionId === null;
}

function selectEdition(div) {
    document.querySelectorAll('.hc-edition-option').forEach(function(el) {
        el.classList.remove('selected');
        el.ariaPressed = 'false';
    });
    div.classList.add('selected');
    div.ariaPressed = 'true';
    hardcoverModalState.selectedEditionId = div.dataset.editionId || null;
    document.getElementById('hc-link-btn').disabled = false;
}

async function linkSelectedEdition() {
    const data = hardcoverModalState.bookData;
    const editionId = hardcoverModalState.selectedEditionId;
    const edition = data.editions.find(function(e) { return e.id == editionId; });
    const button = document.getElementById('hc-link-btn');
    const generation = hardcoverModalState.generation;
    let message = bbT('Failed to link book');
    button.disabled = true;
    button.textContent = bbT('Linking...');

    try {
        const resp = await fetch('/link-hardcover/' + hardcoverModalState.absId, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                book_id: data.book_id,
                edition_id: editionId,
                pages: edition ? edition.pages : null,
                audio_seconds: edition ? edition.audio_seconds : null,
                title: data.title,
                slug: data.slug
            })
        });

        if (resp.ok) {
            closeHardcoverModal();
            location.reload();
            return;
        }
        message = trackerLinkError(await resp.json()) || message;
    } catch (err) {
        // The default message covers a lost connection.
    } finally {
        button.textContent = bbT('Link Book');
    }
    if (generation !== hardcoverModalState.generation) return;
    document.getElementById('hc-error-msg').textContent = message;
    showHcState('error');
}
