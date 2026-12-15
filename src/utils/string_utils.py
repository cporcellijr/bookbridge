
import os
import re
import difflib
import unicodedata

_CJK_CHARS = r"\u3005-\u3007\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CJK_RE = re.compile(rf"[{_CJK_CHARS}]")
_WORD_RE = re.compile(rf"(?:(?=\w)[{_CJK_CHARS}])+|(?:(?![{_CJK_CHARS}])[^\W_])+")


def author_match_floor() -> float:
    """Minimum author similarity (0-1) required to accept a fuzzy title match when an
    author was supplied. Below this, a same-title/different-author candidate is rejected
    rather than committed. Overridable via TRACKER_AUTHOR_MATCH_MIN."""
    try:
        return float(os.environ.get("TRACKER_AUTHOR_MATCH_MIN", 0.5))
    except (TypeError, ValueError):
        return 0.5


def clean_book_title(title: str) -> str:
    """
    Cleans a book title by removing common subtitles, series info, and extra whitespace.
    
    Examples:
    "Harry Potter and the Sorcerer's Stone (Harry Potter, #1)" -> "Harry Potter and the Sorcerer's Stone"
    "Dune: Deluxe Edition" -> "Dune"
    """
    if not title:
        return ""
    
    # Remove text in parentheses (often series info or edition info)
    title = re.sub(r'\s*\(.*?\)', '', title)
    
    # Remove text after a colon (often subtitles) - debatable, but trying for stickiness to main title
    # For matching purposes, sometimes the subtitle is noise. 
    # Let's be careful: "Dune: Messiah" -> "Dune" might be bad if we want Messiah.
    # But usually Hardcover search is better with fewer words.
    # Let's strip subtitles for now as a "clean" strategy, 
    # but the caller might want to try both raw and clean.
    if ':' in title:
        title = title.split(':')[0]
        
    return title.strip()

def same_volume(title: str, candidate: str) -> bool:
    """Whether two titles carry the same trailing volume number after cleaning.

    Fuzzy title scores rate "Book 2" close to "Book"; a series volume must not
    match its neighbour, so title-based matchers check this as well.
    """
    def volume(text: str) -> str | None:
        normalized = unicodedata.normalize("NFKC", text or "").strip()
        normalized = re.sub(
            r"(?:\s*[\(\[【](?!\s*(?:第\s*\d{1,4}(?:\.\d{1,2})?\s*巻|\d{1,4}(?:\.\d{1,2})?\s*巻|\d{1,3}(?:\.\d{1,2})?)\s*[\)\]】])[^\(\[【\)\]】]*[\)\]】]){1,2}\s*$",
            "",
            normalized,
        )
        paren_match = re.search(
            r"[\(\[【]\s*(?:第\s*(\d{1,4}(?:\.\d{1,2})?)\s*巻|(\d{1,4}(?:\.\d{1,2})?)\s*巻|(\d{1,3}(?:\.\d{1,2})?))\s*[\)\]】]\s*$",
            normalized,
        )
        if paren_match:
            return next(g for g in paren_match.groups() if g is not None)
        cleaned = clean_book_title(normalized)
        if re.search(r"全\s*\d+(?:\.\d+)?\s*巻\s*$", cleaned):
            return None
        match = re.search(
            r"(?:第\s*(\d+(?:\.\d+)?)\s*巻|(?<!\d)(\d+(?:\.\d+)?)\s*巻|(?<![\d.])(\d+(?:\.\d+)?))\s*$",
            cleaned,
        )
        if not match:
            return None
        return next(g for g in match.groups() if g is not None)
    return volume(title) == volume(candidate)


def calculate_similarity(a: str, b: str) -> float:
    """
    Calculates the similarity ratio between two strings using SequenceMatcher.
    Returns reduced score if strings are very different in length to punish partial matches on short strings.
    """
    if not a or not b:
        return 0.0
        
    a = a.lower().strip()
    b = b.lower().strip()
    
    return difflib.SequenceMatcher(None, a, b).ratio()


def _search_words(text: object) -> list:
    """Lower-case NFKC words of ``text``, split on CJK/non-CJK boundaries with apostrophes dropped."""
    normalized = unicodedata.normalize("NFKC", str(text or "")).lower().replace("'", "").replace("’", "")
    return _WORD_RE.findall(normalized)


def isbn13(value: object) -> str:
    """The ISBN-13 digits of an ISBN-10 or ISBN-13, or "" when ``value`` is neither."""
    digits = re.sub(r"[\s\-‐‑‒–—―]+", "", unicodedata.normalize("NFKC", str(value or ""))).upper()
    if not digits.isascii():
        return ""
    if len(digits) == 13 and digits.isdigit() and digits.startswith(("978", "979")):
        return digits
    if len(digits) == 10 and digits[:9].isdigit() and (digits[9].isdigit() or digits[9] == "X"):
        core = "978" + digits[:9]
        check = (10 - sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(core)) % 10) % 10
        return core + str(check)
    return ""


def catalog_search_score(query: str, *fields: object, isbn: object = "", typos: bool = True) -> float:
    """How well a typed search matches a book's fields, 0.0 when it does not match.

    Every query word must turn up among the words of ``fields`` (title, author,
    series, ...) in any order: exactly, as the start of a word (3+ letters), or,
    with ``typos``, within a typo (4+ letters). Numbers match only exactly, so
    "3" never finds "302". A query that is an ISBN matches only that ISBN.
    For searches a person types; never use it to pair books automatically.
    """
    query_isbn = isbn13(query)
    if query_isbn:
        return 1.0 if query_isbn == isbn13(isbn) else 0.0
    terms = _search_words(query)
    words = set(_search_words(" ".join(str(f or "") for f in fields)))
    if not terms or not words:
        return 0.0
    compact_fields = None
    total = 0.0
    for term in terms:
        if term in words:
            total += 1.0
        elif term.isdigit():
            return 0.0
        elif _CJK_RE.search(term):
            if compact_fields is None:
                compact_fields = ["".join(_search_words(f)) for f in fields if f]
            if any(term == compact for compact in compact_fields):
                total += 0.9
            elif any(term in word for word in words):
                total += 0.8
            elif any(term in compact for compact in compact_fields):
                total += 0.75
            else:
                return 0.0
        elif len(term) >= 3 and any(word.startswith(term) for word in words):
            total += 0.75
        elif typos and len(term) >= 4 and any(
            abs(len(word) - len(term)) <= 2 and calculate_similarity(term, word) >= 0.8 for word in words
        ):
            total += 0.5
        else:
            return 0.0
    return total / len(terms)
