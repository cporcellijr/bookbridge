/**
 * Search results and edition filter shared by the Hardcover (hc) and StoryGraph (sg) link windows.
 */

/** Read a window's new state out to screen readers. */
function announceTrackerState(prefix, state) {
    const texts = {
        loading: bbT('Loading...'),
        results: bbT('Choose a book'),
        found: document.getElementById(prefix + '-title').textContent,
        error: document.getElementById(prefix + '-error-msg').textContent
    };
    document.getElementById(prefix + '-status').textContent = texts[state];
}

/** Why a link was refused; the one a reader can act on is shown in their language. */
function trackerLinkError(payload) {
    return payload.not_moved ? bbT('Your reading history could not be moved off the old book, so the link was not changed. Try again, or remove the old book there yourself and link again.') : payload.error;
}

function showTrackerResults(prefix, results, onPick) {
    const list = document.getElementById(prefix + '-results-list');
    list.replaceChildren();
    results.forEach(function(book) {
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'hc-edition-option hc-result';
        row.onclick = function() { onPick(book); };

        const main = document.createElement('span');
        main.className = 'hc-edition-main';
        const title = document.createElement('span');
        title.className = 'hc-edition-format';
        title.textContent = book.title || bbT('Unknown Title');
        const details = document.createElement('span');
        details.className = 'hc-edition-details';
        [book.author, book.year, book.series].filter(Boolean).forEach(function(value) {
            const detail = document.createElement('span');
            detail.className = 'hc-edition-detail';
            detail.textContent = value;
            details.appendChild(detail);
        });
        main.appendChild(title);
        main.appendChild(details);
        row.appendChild(main);
        list.appendChild(row);
    });
}

function resetTrackerFilter(prefix, editionCount) {
    const input = document.getElementById(prefix + '-filter');
    input.value = '';
    input.style.display = editionCount > 5 ? '' : 'none';
}

/** Hide editions that miss a typed word. The selected one stays, so Link Book never links a hidden edition. */
function filterTrackerEditions(prefix) {
    const words = document.getElementById(prefix + '-filter').value.toLowerCase().split(/\s+/).filter(Boolean);
    document.querySelectorAll('#' + prefix + '-editions .hc-edition-option').forEach(function(row) {
        const text = row.textContent.toLowerCase();
        const keep = row.matches('.selected, .hc-edition-none') || words.every(word => text.includes(word));
        row.style.display = keep ? '' : 'none';
    });
}
