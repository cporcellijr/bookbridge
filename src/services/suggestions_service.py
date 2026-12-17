import os
import re
import unicodedata
from typing import Callable, Iterable, List, Set, Any, Dict, Optional

from src.services.ebook_discovery import AudioCandidateIndex, PairedEbooks, ebook_key
from src.utils.language_key import language_key
from src.services.llm_matching import craft_search_terms
from src.utils.ebook_sources import normalize_ebook_source
from src.utils.config_loader import env_truthy
from src.utils.local_file_scope import suggestions_exclude_local_files
from src.utils.local_ebook_metadata import read_local_ebook_metadata, read_local_ebook_series
from src.utils.series_metadata import (
    _coerce_sequence,
    extract_series_from_abs_metadata,
    extract_series_from_library_detail,
    normalize_series_key,
)

# Provider preference for collapsing the same physical audiobook when more than one
# provider indexes the same shared library tree (#383): lower index wins ties. A
# source absent from this tuple (unknown/future provider) sorts after every named one.
AUDIO_SOURCE_PROVIDER_PREFERENCE: tuple[str, ...] = ("ABS", "BookOrbit", "BookLore")


class SuggestionsService:
    """Service for scanning unmatched audiobooks and producing ebook suggestions."""

    def __init__(
        self,
        database_service,
        container,
        manager,
        get_audiobooks_conditionally: Callable[[], List[dict]],
        get_searchable_ebooks: Callable[[str], List[Any]],
        audiobook_matches_search: Callable[[dict, str], bool],
        get_abs_author: Callable[[dict], str],
        logger,
        calibre_identifier_resolver: Optional[Any] = None,
        ollama_client: Optional[Any] = None,
    ):
        self.database_service = database_service
        self.container = container
        self.manager = manager
        self.get_audiobooks_conditionally = get_audiobooks_conditionally
        self.get_searchable_ebooks = get_searchable_ebooks
        self.audiobook_matches_search = audiobook_matches_search
        self.get_abs_author = get_abs_author
        self.logger = logger
        self.calibre_identifier_resolver = calibre_identifier_resolver
        self.ollama_client = ollama_client
        self._paired_ebooks = PairedEbooks()
        # Per-scan embedding cache (text -> vector); a fresh service is built per scan.
        # Backed by the persistent embedding_cache table across scans.
        self._ollama_embed_cache: Dict[str, Any] = {}
        self._embed_cache_pruned = False

    @staticmethod
    def _candidate_title(candidate: Any) -> str:
        return (
            getattr(candidate, 'title', None)
            or getattr(candidate, 'stem', None)
            or getattr(candidate, 'name', '')
            or ''
        ).strip()

    @staticmethod
    def _candidate_author(candidate: Any) -> str:
        return (getattr(candidate, 'authors', None) or '').strip()

    @staticmethod
    def _split_title_author_stem(stem: str) -> tuple:
        """Split a Calibre "Title - Author" filename stem at its last separator.

        The author is the final part because titles can contain " - " themselves
        ("Asian Saga 1 - Shogun - James Clavell"). A stem without one is all title.
        """
        title, sep, author = stem.rpartition(" - ")
        if sep and title.strip() and author.strip():
            return title.strip(), author.strip()
        return stem, ""

    _PLACEHOLDER_TITLE_RE = re.compile(
        r"^(untitled|unknown|unnamed|no title|title|book|document|new document|microsoft word\b.*|.*\.(docx?|pdf|txt|html?))$",
        re.IGNORECASE,
    )

    @classmethod
    def _title_author_hypotheses(cls, stem: str, meta_title: str, meta_authors: str) -> List[tuple]:
        """Every plausible ``(title, authors)`` reading of a Local File candidate.

        Embedded metadata (unless a placeholder), "Title - Author", "Author - Title" and
        the whole stem as a bare title; scoring takes the best, so a wrong guess about the
        filename convention can never score below the old whole-stem comparison.
        """
        hypotheses = []
        if meta_title and not cls._PLACEHOLDER_TITLE_RE.match(meta_title.strip()):
            hypotheses.append((meta_title, meta_authors))
        title, author = cls._split_title_author_stem(stem)
        if author:
            hypotheses.append((title, author))
            first, _, rest = stem.partition(" - ")
            hypotheses.append((rest.strip(), first.strip()))
        hypotheses.append((stem, ""))
        return hypotheses

    # Role credits and list separators in author strings such as
    # "Roberto Bolaño, Natasha Wimmer - translator" or "Terry Pratchett & Neil Gaiman".
    _AUTHOR_ROLE_RE = re.compile(
        r"\s*(?:-\s*|\()\s*(translator|narrator|editor|illustrator|contributor|foreword|introduction)s?\)?\s*$",
        re.IGNORECASE,
    )
    _AUTHOR_LIST_SPLIT_RE = re.compile(r"\s*(?:&|;|\band\b)\s*", re.IGNORECASE)

    @classmethod
    def _author_names(cls, text: str) -> List[str]:
        """Parse an author credit string into individual names.

        Splits on ``&``, ``;`` and "and"; commas separate full names ("Terry Pratchett,
        Neil Gaiman") while single-word pairs are sort form ("King, Stephen" ->
        "Stephen King"). Names carrying a role credit are dropped, except that an
        editor stands in when no author is credited ("Gardner Dozois (Editor)" on an
        anthology); a narrator, translator or illustrator never does.
        """
        text = unicodedata.normalize("NFC", text or "")
        authors, editors = [], []
        for credit in cls._AUTHOR_LIST_SPLIT_RE.split(text):
            segments = []
            for segment in credit.split(","):
                match = cls._AUTHOR_ROLE_RE.search(segment)
                clean = segment[:match.start()].strip() if match else segment.strip()
                if clean:
                    segments.append((clean, match.group(1).lower() if match else None))
            i = 0
            while i < len(segments):
                name, role = segments[i]
                if (len(name.split()) == 1 and i + 1 < len(segments)
                        and len(segments[i + 1][0].split()) == 1):
                    given, given_role = segments[i + 1]
                    name, role, i = f"{given} {name}", role or given_role, i + 1
                if role is None:
                    authors.append(name)
                elif role == "editor":
                    editors.append(name)
                i += 1
        return authors or editors

    # Different people still share letters ("William Golding" and "William Gaddis"
    # score 76), while spellings of one name ("Roberto Bolaño", "Roberto Bolano")
    # stay above 90. Below this, the author counts as no match at all.
    _AUTHOR_SAME_PERSON_SCORE = 80.0
    _NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "phd"})

    @classmethod
    def _surname_and_initial(cls, name: str) -> Optional[tuple]:
        """("tolstoy", "l") for "Lev Nikolayevich Tolstoy"; None for a one-word name."""
        folded = "".join(c for c in unicodedata.normalize("NFKD", name.lower()) if not unicodedata.combining(c))
        words = [w for w in re.findall(r"[a-z]+", folded) if w not in cls._NAME_SUFFIXES]
        return (words[-1], words[0][0]) if len(words) >= 2 else None

    @classmethod
    def _score_author_names(cls, names: List[str], candidate_names: List[str]) -> float:
        """Best fuzzy score between two pre-parsed author name lists."""
        from rapidfuzz import fuzz, utils

        if not names or not candidate_names:
            return 0.0

        def _strip_latin_accents(s: str) -> str:
            # Preserve Japanese dakuten (U+3099) and handakuten (U+309A) so が/ば/ぱ stay distinct from か/は
            decomposed = unicodedata.normalize("NFKD", s or "")
            kept = "".join(
                c for c in decomposed
                if not unicodedata.combining(c) or c in ("\u3099", "\u309a")
            )
            return unicodedata.normalize("NFC", kept)

        def ratio(a, b):
            na, nb = _strip_latin_accents(a), _strip_latin_accents(b)
            score = fuzz.token_sort_ratio(na, nb, processor=utils.default_process)
            # For CJK author names (e.g. '村上春樹' vs '村上 春樹'), compare whitespace-collapsed forms too
            if any("\u3040" <= ch <= "\u9fff" for ch in na + nb):
                ca = re.sub(r"[\s\u3000・·]+", "", na)
                cb = re.sub(r"[\s\u3000・·]+", "", nb)
                if ca and cb:
                    score = max(score, fuzz.ratio(ca, cb))
            return score

        best = ratio(" & ".join(names), " & ".join(candidate_names))
        for name in names:
            for candidate_name in candidate_names:
                best = max(best, ratio(name, candidate_name))
        if best >= cls._AUTHOR_SAME_PERSON_SCORE:
            return float(best)
        # A patronymic or initials ("Lev Nikolayevich Tolstoy", "M. A. Bulgakov")
        # lower the ratio, but the surname and first initial still agree.
        keys = {cls._surname_and_initial(name) for name in names} - {None}
        if any(cls._surname_and_initial(name) in keys for name in candidate_names):
            return cls._AUTHOR_SAME_PERSON_SCORE
        return 0.0

    @classmethod
    def _author_score(cls, author: str, candidate_author: str) -> float:
        """Best fuzzy score between complete authors, excluding non-author credits."""
        return cls._score_author_names(cls._author_names(author), cls._author_names(candidate_author))

    def _build_ebook_candidate_pool(self, *, bookorbit_bulk_enrich: bool = True) -> List[dict]:
        """
        Build searchable ebook candidates once per scan to avoid per-book provider calls.
        """
        try:
            candidates = (self.get_searchable_ebooks('') if bookorbit_bulk_enrich
                          else self.get_searchable_ebooks('', bookorbit_bulk_enrich=False))
        except Exception as e:
            self.logger.warning(f"Suggestion scan failed to load candidate ebook pool: {e}")
            return []

        return self._prepare_candidate_pool(candidates)

    def _prepare_candidate_pool(self, candidates: List[Any]) -> List[dict]:
        prepared = []
        resolver = self.calibre_identifier_resolver
        resolver_enabled = bool(resolver and resolver.is_enabled())
        exclude_local_files = suggestions_exclude_local_files(self.database_service)

        for candidate in candidates or []:
            if self._paired_ebooks.contains(candidate):
                continue
            candidate_source = (getattr(candidate, 'source', None) or '').strip()
            if exclude_local_files and candidate_source == "Local File":
                continue
            candidate_title = self._candidate_title(candidate)
            if not candidate_title:
                continue

            candidate_author = self._candidate_author(candidate)
            candidate_language = str(getattr(candidate, 'language', None) or '').strip()
            hypotheses = [(candidate_title, candidate_author)]
            # Author credits from metadata, not guessed from a filename.
            trusted_author = candidate_author
            series = None
            # The library scan builds Local File candidates from the filename alone.
            if candidate_source == "Local File" and not candidate_author:
                local_path = getattr(candidate, 'path', None)
                local_metadata = getattr(candidate, "_local_metadata", None)
                meta_title, meta_authors = (
                    local_metadata if local_metadata is not None
                    else read_local_ebook_metadata(local_path) if local_path else ("", "")
                )
                trusted_author = meta_authors
                hypotheses = self._title_author_hypotheses(candidate_title, meta_title, meta_authors)
                candidate_title, candidate_author = hypotheses[0]
                if local_path:
                    local_series = getattr(candidate, "_local_series", None)
                    series = self._series_key(*(
                        local_series if local_series is not None
                        else read_local_ebook_series(local_path)
                    ))
            source_id = getattr(candidate, 'source_id', None) or getattr(candidate, 'booklore_id', None)
            raw_path = getattr(candidate, 'path', None)
            path = str(raw_path) if raw_path else None

            abs_identifier = getattr(candidate, 'abs_identifier', None)
            if not abs_identifier and resolver_enabled and candidate_source.upper() == 'CWA' and source_id:
                try:
                    abs_identifier = resolver.get_abs_id(source_id)
                except Exception as e:
                    self.logger.debug(f"Calibre identifier lookup failed for {source_id}: {e}")

            folded_titles = [self._normalize_title_for_match(title).casefold() for title, _ in hypotheses]
            volumes = [self._title_number(title, folded) for (title, _), folded in zip(hypotheses, folded_titles)]
            edition_titles = {}
            for title, _ in hypotheses:
                stripped = self._normalize_title_for_match(title)
                unstripped = self._normalize_title_for_match(title, strip_editions=False)
                if unstripped != stripped:
                    edition_titles[stripped] = unstripped

            prepared.append({
                "title": candidate_title,
                "author": candidate_author,
                "hypotheses": [
                    (self._normalize_title_for_match(title), self._author_names(author))
                    for title, author in hypotheses
                ],
                "trusted_names": self._author_names(trusted_author),
                "volume": next((volume for volume in volumes if volume is not None), None),
                # A "Book N" credit dropped by normalizing, or a bare trailing number ("Rescue 3").
                "titled_volume": any(
                    self._normalize_title_for_match(title)
                    != self._normalize_title_for_match(title, strip_volume=False)
                    for title, _ in hypotheses
                ) or any(self._TRAILING_NUMBER_RE.search(folded) for folded in folded_titles),
                "edition_credit": self._has_edition_credit(candidate_title),
                "series": series,
                "edition_titles": edition_titles,
                "language": candidate_language,
                "source": candidate_source,
                "source_id": source_id,
                "source_file_id": getattr(candidate, "source_file_id", None),
                "primary_ebook": getattr(candidate, "primary_ebook", None),
                "search_text": f"{candidate_title} {candidate_author}".strip(),
                "name": getattr(candidate, 'name', ''),
                "display_name": getattr(candidate, 'display_name', None) or getattr(candidate, 'name', ''),
                "abs_identifier": abs_identifier,
                "edition_audio_ids": list(getattr(candidate, 'edition_audio_ids', None) or []),
                "path": path,
            })

        return prepared

    @staticmethod
    def _build_bridge_key(audio_source: str, audio_source_id: str) -> str:
        if not audio_source_id:
            return ""
        source_id = str(audio_source_id).strip()
        if not source_id:
            return ""
        if source_id.lower().startswith("booklore:"):
            return f"booklore:{source_id.split(':', 1)[1].strip()}"

        source_name = str(audio_source or "").strip().lower()
        if source_name == "booklore":
            return f"booklore:{source_id}"
        return source_id

    def _audio_source(self, ab: dict) -> str:
        source = (ab.get("audio_source") or ab.get("source") or "ABS")
        source_text = str(source).strip()
        return source_text or "ABS"

    def _audio_source_id(self, ab: dict) -> str:
        raw_id = ab.get("audio_source_id") or ab.get("source_id") or ab.get("id")
        if raw_id is None:
            return ""
        value = str(raw_id).strip()
        if not value:
            return ""
        if value.lower().startswith("booklore:"):
            return value.split(":", 1)[1].strip()
        return value

    def _audio_bridge_key(self, ab: dict) -> str:
        explicit = (ab.get("bridge_key") or "").strip()
        if explicit:
            return explicit

        source = self._audio_source(ab)
        source_id = self._audio_source_id(ab)
        return self._build_bridge_key(source, source_id)

    def _audio_title(self, ab: dict) -> str:
        title = (ab.get("audio_title") or ab.get("title") or "").strip()
        if title:
            return title
        try:
            return (self.manager.get_abs_title(ab) or "").strip()
        except Exception:
            return ""

    def _audio_author(self, ab: dict) -> str:
        author = (
            ab.get("audio_author")
            or ab.get("authors")
            or ab.get("author")
            or ""
        )
        author_text = str(author).strip()
        if author_text:
            return author_text
        try:
            return (self.get_abs_author(ab) or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _audio_language(ab: dict) -> str:
        value = ab.get("audio_language") or ab.get("language")
        if not value:
            media = ab.get("media") or {}
            metadata = media.get("metadata") or {} if isinstance(media, dict) else {}
            if isinstance(metadata, dict):
                value = metadata.get("language")
        return str(value or "").strip()

    def _audio_duration(self, ab: dict):
        raw_duration = ab.get("audio_duration")
        if raw_duration is None:
            raw_duration = ab.get("duration")
        if raw_duration is None:
            try:
                raw_duration = self.manager.get_duration(ab)
            except Exception:
                raw_duration = None
        try:
            return float(raw_duration) if raw_duration is not None else None
        except (TypeError, ValueError):
            return None

    def _audio_path(self, ab: dict) -> str:
        raw_path = ab.get("audio_path") or ab.get("path") or ""
        return str(raw_path).strip()

    def _audio_cover_url(self, ab: dict, audio_source: str, audio_source_id: str) -> str:
        """Cover URL for a suggestion, always same-origin.

        A source hostname or API token must never reach the browser (issue
        #353), so a saved absolute URL is discarded in favour of the bridge's
        own proxy route.
        """
        cover_url = (ab.get("audio_cover_url") or ab.get("cover_url") or "").strip()
        if cover_url.startswith("/") and not cover_url.startswith(("//", "/\\")):
            return cover_url
        if audio_source == "ABS" and audio_source_id:
            return f"/api/cover-proxy/{audio_source_id}"
        return ""

    def _audiobook_matches_candidate(
        self,
        ab: dict,
        candidate_search_text: str,
        audio_title: str,
        audio_author: str,
    ) -> bool:
        if not candidate_search_text:
            return False

        if ab.get("media") is not None:
            try:
                return bool(self.audiobook_matches_search(ab, candidate_search_text))
            except Exception:
                return False

        audio_text = f"{audio_title} {audio_author}".strip().lower()
        candidate_text = candidate_search_text.lower()
        if not audio_text:
            return False
        return candidate_text in audio_text or audio_text in candidate_text

    def get_ignored_suggestion_source_ids(self, user_id: Optional[int] = None) -> Set[str]:
        """Return source IDs (bridge keys) the user marked as ignored (ambient user when omitted)."""
        if hasattr(self.database_service, 'get_ignored_suggestion_source_ids'):
            try:
                return set(self.database_service.get_ignored_suggestion_source_ids(user_id=user_id) or [])
            except Exception as e:
                self.logger.warning(f"Could not load ignored suggestions via service method: {e}")

        if not hasattr(self.database_service, 'get_session'):
            return set()

        from src.db.models import PendingSuggestion

        ignored_source_ids = set()
        try:
            with self.database_service.get_session() as db_session:
                rows = db_session.query(PendingSuggestion.source_id).filter(
                    PendingSuggestion.status == 'ignored'
                ).all()
                ignored_source_ids = {row[0] for row in rows if row and row[0]}
        except Exception as e:
            self.logger.warning(f"Could not load ignored suggestions: {e}")

        return ignored_source_ids

    def _find_authoritative_match(
        self,
        candidate_pool: List[dict],
        audio_source_id: str,
    ) -> Optional[dict]:
        """If any candidate's audiobookshelf_id identifier matches the audio source,
        return a 100-score match dict. Else None."""
        if not audio_source_id:
            return None
        target = str(audio_source_id).strip()
        if not target:
            return None

        for candidate_info in candidate_pool:
            ident = candidate_info.get("abs_identifier")
            if ident and str(ident).strip() == target:
                return dict(self._match_from_pool(candidate_info, 100.0), match_reason="authoritative")
        return None

    def _find_bookorbit_edition_match(self, candidate_pool: List[dict], ab: dict) -> Optional[dict]:
        """A 100-score match when BookOrbit groups this audiobook with exactly one ebook as editions.

        Two ebook editions (e.g. a translation) or a known language mismatch fall back to scoring.
        """
        if self._audio_source(ab).casefold() != "bookorbit":
            return None
        target = self._audio_source_id(ab)
        if not target:
            return None
        partners = [
            candidate_info for candidate_info in candidate_pool
            if candidate_info.get("source") == "BookOrbit"
            and target in (candidate_info.get("edition_audio_ids") or ())
        ]
        if len({str(candidate_info.get("source_id")) for candidate_info in partners}) != 1:
            return None
        partner = partners[0]
        audio_language = language_key(self._audio_language(ab))
        ebook_language = language_key(partner.get("language"))
        if audio_language and ebook_language and audio_language != ebook_language:
            return None
        match = self._match_from_pool(partner, 100.0)
        match["match_reason"] = "authoritative"
        match["authority"] = "bookorbit_edition"
        return match

    # Candidates with a combined fuzzy score below this floor OR a title score below
    # _SUGGEST_TITLE_STRONG are dropped from the fuzzy pass. The floor is intentionally
    # low (the embedding retrieval + judge gate downstream handle precision); a strong
    # title alone survives even when the author string differs in format.
    _SUGGEST_FUZZY_FLOOR = 45.0
    _SUGGEST_TITLE_STRONG = 85.0
    # A full author match adds 30 points, enough to lift another book by the same
    # author ("Time Regained" and "The Guermantes Way" share a title score of 45)
    # over the combined floor. Below this title score, a candidate is dropped.
    _SUGGEST_TITLE_FLOOR = 50.0
    _SUBTITLE_STRIPPED_SCORE_CAP = 89.0
    # Another edition can carry an introduction, notes, or essays the audiobook
    # lacks, so a match that needed its edition credit dropped waits for a person.
    _EDITION_STRIPPED_SCORE_CAP = 89.0
    # The same series, volume, and author identify a book whose title shares nothing
    # with the audiobook's ("My Struggle, Book 3" and "Boyhood Island"). It stays below
    # the auto-match threshold so a person still confirms it.
    _SERIES_MATCH_SCORE = 90.0
    # Shelf-watch: an identical title under different credited authors (often a
    # narrator credit) is shown for review, never auto-matched.
    _AUTHOR_CONFLICT_SCORE = 70.0
    # Shelf-watch: without an author to compare, only an exact title is auto-trusted.
    _NO_AUTHOR_INEXACT_SCORE_CAP = 94.0
    _TRAILING_NUMBER_RE = re.compile(r"\s(\d{1,3})$")

    # A same-folder pair is auto-trusted (exact 100, pinned ahead of and skipping the
    # Ollama judge) only when the titles ALSO loosely agree. Without this, a lone
    # audiobook + ebook that merely share a *grouping* folder — e.g. a flat author
    # folder holding two different books — would surface as a confident 100% match and
    # bypass all fuzzy/Ollama verification. Below the floor the pair stays reviewable.
    _SAME_FOLDER_TITLE_FLOOR = 45.0

    _EDITION_QUALIFIERS = frozenset((
        "first second third fourth fifth sixth seventh eighth ninth tenth anniversary "
        "centenary centennial bicentennial deluxe new enhanced illustrated annotated special "
        "collector's collectors definitive critical norton revised updated expanded "
        "unabridged abridged"
    ).split())
    # Qualifiers that name an edition without the word "edition" ("Marathon, Revised
    # and Updated"). They count only after punctuation, so "Universe Expanded" stays.
    _EDITION_STANDALONE = frozenset({"revised", "updated", "expanded", "unabridged", "abridged"})
    _EDITION_FILLER = frozenset({"edition", "editions", "the", "a", "and"})

    @classmethod
    def _strip_edition_credit(cls, s: str) -> str:
        """Drop a trailing edition credit ("Centenary Edition", ", 3rd Edition - 2021")."""
        words = list(re.finditer(r"[\w']+", s))
        start = len(words)
        while start > 0:
            word = words[start - 1].group().lower()
            if not (word in cls._EDITION_QUALIFIERS or word in cls._EDITION_FILLER
                    or re.fullmatch(r"\d+(?:st|nd|rd|th)|\d{4}", word)):
                break
            start -= 1
        # A title made only of these words ("Special Edition") is the title itself.
        if start in (0, len(words)):
            return s
        tail = [w.group().lower() for w in words[start:]]
        qualifiers = {w for w in tail if w not in cls._EDITION_FILLER and not w.isdigit()}
        if not qualifiers:
            return s
        if not {"edition", "editions"} & set(tail):
            separator = s[words[start - 1].end():words[start].start()]
            if not qualifiers <= cls._EDITION_STANDALONE or not re.search(r"[,:;\-]", separator):
                return s
        return s[:words[start].start()].rstrip(" ,:;-([")

    @classmethod
    def _normalize_title_for_match(cls, text: str, strip_editions: bool = True,
                                   strip_volume: bool = True) -> str:
        """Strip surface noise that wrecks fuzzy/embedding scoring: leading numbering
        ('01. ', '02 '), trailing parentheticals ('(2024)', '(Unabridged)', '(readaloud)'),
        trailing edition credits ('Centenary Edition', ', 3rd Edition'), ', Book N' tails,
        and a reordered trailing article ('Title, The' -> 'The Title').
        Smart quotes/dashes are normalized to ASCII."""
        s = unicodedata.normalize("NFC", (text or "").strip()[:512])
        if not s:
            return ""
        for a, b in (("’", "'"), ("‘", "'"), ("“", '"'),
                     ("”", '"'), ("–", "-"), ("—", "-")):
            s = s.replace(a, b)
        s = re.sub(r"^\s*\d{1,3}\s*[\.\)\-:]?\s+", "", s)  # leading "01. " / "02 " / "1) "
        stripped_volume_paren = False
        for _ in range(3):  # trailing "(...)" / "[...]" and edition credits
            if strip_volume:
                if cls._JA_VOL_OR_SPLIT_PAREN_RE.search(s):
                    stripped_volume_paren = True
                candidate = re.sub(r"[\(\[（【][^\(\[（【\)\]）】]*[\)\]）】]\s*$", "", s).strip()
            else:
                # Preserve trailing volume parens like "(2)" / "（２）" / "(2.5)" / "(第2巻)" / "（上）" / "(前編)" when strip_volume=False
                candidate = re.sub(
                    r"[\(\[（【](?!\s*(?:(?:第\s{0,4})?[0-9０-９]{1,3}(?:[\.．][0-9０-９]{1,2})?(?:\s{0,4}巻)?|(?:上|中|下)巻?|(?:前|中|後)編)\s*[\)\]）】])[^\(\[（【\)\]）】]*[\)\]）】]\s*$",
                    "",
                    s,
                ).strip()
            new = candidate or s
            if strip_editions:
                new = cls._strip_edition_credit(new) or new
            if new == s:
                break
            s = new
        if strip_volume and not stripped_volume_paren:
            s = cls._strip_volume_credit(s)
        m = re.match(r"^(.*?),\s*(the|a|an)$", s, flags=re.I)
        if m:
            s = f"{m.group(2)} {m.group(1)}".strip()
        return s

    @classmethod
    def _strip_volume_credit(cls, s: str) -> str:
        """Drop a trailing "Book 2", "Volume II", "Vol.3", or Japanese volume credit, unless it is the whole title."""
        words = "|".join([*cls._VOLUME_WORDS, *cls._VOLUME_ROMAN])
        # Some editions are titled "Series: Book N", and Calibre writes the colon as "_" in file names.
        # A number word or numeral after "Book" needs the separator, since "The Jungle
        # Book II" is a title.
        for pattern, flags in (
            (r"\s*[,.:;_-]?\s*(?<![^\W\d_])(?:book\s+|volume\s+|vol\.?\s*)\d+(?:\.\d+)?\s*$", re.I),
            (rf"\s*[,.:;_-]\s*book\s+(?:{words})\s*$", re.I),
            (rf"\s*[,.:;_-]?\s*(?<![^\W\d_])(?:volume\s+|vol\.\s*|vol\s+)(?:{words})\s*$", re.I),
        ):
            stripped = re.sub(pattern, "", s, flags=flags).strip()
            if stripped != s:
                return stripped or s

        # Japanese explicit volume suffix ("第3巻", "12巻"), excluding omnibus "全3巻" / "全 3巻".
        if not re.search(r"全\s{0,4}[0-9０-９]{1,4}(?:[\.．][0-9０-９]{1,2})?\s{0,4}巻\s*$", s):
            stripped = re.sub(
                r"(?:\s{0,4}第\s{0,4}[0-9０-９]{1,4}(?:[\.．][0-9０-９]{1,2})?\s{0,4}巻|\s{0,4}(?<![0-9０-９])[0-9０-９]{1,4}(?:[\.．][0-9０-９]{1,2})?\s{0,4}巻)\s*$",
                "", s,
            ).strip()
            if stripped != s:
                return stripped or s

        # Japanese split-volume suffix ("上", "下巻", "前編"), excluding omnibus ("上下巻", "前後編").
        stripped = re.sub(
            r"(?:(?<![上中前全])\s{1,4}(?:(?:上|中|下)巻?|(?:前|中|後)編)|(?<=[\u3001-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f])(?<![上中前全])(?:(?:上|中|下)巻|(?:前|中|後)編))\s*$",
            "", s,
        ).strip()
        if stripped != s:
            return stripped or s

        # Unicode Roman numerals (Ⅰ-Ⅻ) or spaced multi-char uppercase Roman numerals after CJK.
        stripped = re.sub(
            r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f])(?:\s{0,2}[Ⅰ-Ⅻ]|\s{1,2}(?:XII|XI|IX|VIII|VII|VI|IV|III|II|ＸＩＩ|ＸＩ|ＩＸ|ＶＩＩＩ|ＶＩＩ|ＶＩ|ＩＶ|ＩＩＩ|ＩＩ))\s*$",
            "", s,
        ).strip()
        if stripped != s:
            return stripped or s

        # Bare CJK-adjacent trailing digits (lowest priority, e.g. "無職転生12", "リゼロ２．５", "ﾘｾﾞﾛ12").
        stripped = re.sub(
            r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f])[0-9０-９]{1,3}(?:[\.．][0-9０-９]{1,2})?\s*$",
            "", s,
        ).strip()
        return stripped or s

    _VOLUME_RE = re.compile(r"(?<![^\W\d_])(?:book\s+|volume\s+|vol\.?\s*)(\d+\.\d+|\w+)\b", re.IGNORECASE)
    _VOLUME_WORDS = {
        word: n for n, word in enumerate(
            "one two three four five six seven eight nine ten eleven twelve".split(), start=1)
    }
    _VOLUME_ROMAN = {
        numeral: n for n, numeral in enumerate(
            "i ii iii iv v vi vii viii ix x xi xii".split(), start=1)
    }

    _CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
    _JA_VOL_OR_SPLIT_INNER = r"(?:(?:第\s{0,4})?[0-9０-９]{1,3}(?:[\.．][0-9０-９]{1,2})?(?:\s{0,4}巻)?|(?:上|中|下)巻?|(?:前|中|後)編)"
    _JA_VOL_OR_SPLIT_PAREN_RE = re.compile(
        rf"[\(\[（【]\s*{_JA_VOL_OR_SPLIT_INNER}\s*[\)\]）】]\s*$"
    )
    _JA_TRAILING_TAGS = (
        rf"(?:\s{{0,4}}[\(\[（【](?!\s*{_JA_VOL_OR_SPLIT_INNER}\s*[\)\]）】])[^\(\[（【\)\]）】]{{1,40}}[\)\]）】]){{0,2}}\s*$"
    )
    _JA_SPLIT_MAP = {
        "上": -1, "上巻": -1, "前編": -1,
        "中": -2, "中巻": -2, "中編": -2,
        "下": -3, "下巻": -3, "後編": -3,
    }
    _JA_EXPLICIT_VOLUME_RE = re.compile(
        r"(?:第\s{0,4}([0-9]{1,4}(?:\.[0-9]{1,2})?)\s{0,4}巻"
        r"|(?<![0-9])([0-9]{1,4}(?:\.[0-9]{1,2})?)\s{0,4}巻"
        r"|[\(\[（【]\s{0,2}([0-9]{1,3}(?:\.[0-9]{1,2})?)\s{0,2}[\)\]）】]" + _JA_TRAILING_TAGS
        + r")"
    )
    _JA_SPLIT_RE = re.compile(
        r"(?:[\(\[（【]\s{0,2}(上巻?|中巻?|下巻?|前編|中編|後編)\s{0,2}[\)\]）】]"
        r"|(?<![上中前全])\s{1,4}(上巻?|中巻?|下巻?|前編|中編|後編)"
        r"|(?<=[\u3001-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])(?<![上中前全])(上巻|中巻|下巻|前編|中編|後編))"
        + _JA_TRAILING_TAGS
    )
    _JA_UNICODE_ROMAN_RE = re.compile(
        r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f])\s{0,2}([Ⅰ-Ⅻ])"
        + _JA_TRAILING_TAGS
    )
    _JA_ASCII_ROMAN_RE = re.compile(
        r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])\s{1,2}(XII|XI|IX|VIII|VII|VI|IV|III|II)"
        + _JA_TRAILING_TAGS
    )
    _JA_BARE_DIGIT_RE = re.compile(
        r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])([0-9]{1,3}(?:\.[0-9]{1,2})?)"
        + _JA_TRAILING_TAGS
    )

    @staticmethod
    def _volumes_conflict(a: Optional[float], b: Optional[float]) -> bool:
        """Whether two extracted volume numbers represent different volumes.

        Negative values encode Japanese split-volume markers (-1=上/前編, -2=中/中編,
        -3=下/後編). Against numeric volumes, -3 is compatible with both 2 (2-part
        上/下 works) and 3 (3-part 上/中/下 works).
        """
        if a is None or b is None or a == b:
            return False
        if (a < 0) == (b < 0):
            return True
        split, num = (a, b) if a < 0 else (b, a)
        if split == -1:
            return num != 1
        if split == -2:
            return num != 2
        if split == -3:
            return num not in (2, 3)
        return True

    @classmethod
    def _volume_number(cls, text: str) -> Optional[float]:
        """The number in a "Book 3", "Book 2.5", "Book One", "Volume II", "Vol. 2", or Japanese volume credit, if any."""
        raw_text = (text or "")[:512]
        text = unicodedata.normalize("NFKC", raw_text)
        for match in cls._VOLUME_RE.finditer(text):
            token = match.group(1).lower()
            if token.isdigit():
                return int(token)
            if "." in token:
                # A novella between volumes ("Book 2.5") is a volume of its own.
                return float(token)
            # A word or numeral counts only when it ends the credit, since "I" and
            # "Two" are also ordinary words ("The Book I Never Wrote").
            rest = text[match.end():].lstrip()
            if rest and rest[0] not in ",:;)]-":
                continue
            number = cls._VOLUME_WORDS.get(token) or cls._VOLUME_ROMAN.get(token)
            if number:
                return number
        for ja_match in cls._JA_EXPLICIT_VOLUME_RE.finditer(text):
            if ja_match.group(2) is not None and re.search(r"全\s{0,4}$", text[:ja_match.start()]):
                continue
            val = next((g for g in ja_match.groups() if g is not None), None)
            if val is not None:
                try:
                    return float(val) if "." in val else int(val)
                except ValueError:
                    pass
        split_match = cls._JA_SPLIT_RE.search(text)
        if split_match:
            token = next((g for g in split_match.groups() if g is not None), None)
            if token in cls._JA_SPLIT_MAP:
                return cls._JA_SPLIT_MAP[token]
        unicode_roman = cls._JA_UNICODE_ROMAN_RE.search(raw_text)
        if unicode_roman:
            return ord(unicode_roman.group(1)) - ord("Ⅰ") + 1
        ascii_roman = cls._JA_ASCII_ROMAN_RE.search(text)
        if ascii_roman:
            number = cls._VOLUME_ROMAN.get(ascii_roman.group(1).lower())
            if number:
                return number
        bare_match = cls._JA_BARE_DIGIT_RE.search(text)
        if bare_match:
            val = bare_match.group(1)
            try:
                return float(val) if "." in val else int(val)
            except ValueError:
                pass
        return None

    @classmethod
    def _audio_volume(cls, title: str, subtitle: str) -> Optional[int]:
        """The volume an audiobook's title names, or else its subtitle."""
        volume = cls._volume_number(title)
        return volume if volume is not None else cls._volume_number(subtitle)

    @staticmethod
    def _audio_subtitle(ab: dict) -> str:
        return str(
            ab.get("audio_subtitle")
            or ((ab.get("media") or {}).get("metadata") or {}).get("subtitle")
            or ""
        ).strip()

    @classmethod
    def _series_key(cls, name: Optional[str], sequence: Optional[float]) -> Optional[tuple]:
        """Series name folded for comparison, with its volume; None without a name."""
        folded = cls._normalize_title_for_match(name or "").casefold()
        return (folded, sequence) if folded else None

    def _audio_series(self, ab: dict) -> Optional[tuple]:
        # Scan records carry the ABS "seriesName" label, which ends in "#N".
        label = str(ab.get("audio_series") or "").strip()
        metadata = {"seriesName": label} if label else ((ab.get("media") or {}).get("metadata") or {})
        return self._series_key(*extract_series_from_abs_metadata(metadata))

    # A subtitle that only names the form ("Stories", "A Novel", "A Fantasy Adventure")
    # doesn't say which book it is.
    _GENERIC_SUBTITLE_RE = re.compile(
        r"(?:(?:a|an|the)\s+)?(?:[\w'-]+\s+){0,2}(?:novel|novella|novelette|story|stories|tales|"
        r"memoir|thriller|mystery|romance|adventure|collection|anthology|poems|essays)",
        re.IGNORECASE,
    )

    @classmethod
    def _comparable_title(cls, title: str) -> str:
        """The form two titles compare in: accents, "&" vs "and", a leading article, a
        form-only subtitle, and a subtitle repeating a numbered title ("Hearthomancy
        Vol. 2: Hearthomancy") don't tell books apart."""
        s = unicodedata.normalize("NFC", "".join(c for c in unicodedata.normalize("NFKD", title or "") if not unicodedata.combining(c) or c in ("\u3099", "\u309a")))
        s = re.sub(r"\s+&\s+", " and ", s)
        head, sep, sub = (part.strip() for part in s.partition(":"))
        if sep and head:
            sub_cf = sub.casefold()
            head_stripped_cf = cls._strip_volume_credit(head).casefold()
            is_repeated_sub = cls._volume_number(head) is not None and (
                set(sub_cf.split()) <= set(head.casefold().split())
                or re.sub(r"\s+", "", sub_cf) == re.sub(r"\s+", "", head_stripped_cf)
            )
            if cls._GENERIC_SUBTITLE_RE.fullmatch(sub) or is_repeated_sub:
                s = cls._strip_volume_credit(head)
        return re.sub(r"^(?:the|a|an)\s+", "", s.strip(), flags=re.IGNORECASE)

    @classmethod
    def _title_score(cls, audio_title: str, audio_full_title: str, candidate_title: str) -> tuple[float, bool]:
        from rapidfuzz import fuzz

        def _pair_score(a: str, b: str) -> float:
            s = float(fuzz.token_sort_ratio(a, b))
            if cls._CJK_RE.search(a) or cls._CJK_RE.search(b):
                a_compact = re.sub(r"\s+", "", a)
                b_compact = re.sub(r"\s+", "", b)
                if a_compact and b_compact:
                    s = max(s, float(fuzz.ratio(a_compact, b_compact)))
            return s

        audio_title, audio_full_title, candidate_title = (
            cls._comparable_title(t) for t in (audio_title, audio_full_title, candidate_title))
        score = _pair_score(audio_title, candidate_title)
        if audio_full_title:
            score = max(score, _pair_score(audio_full_title, candidate_title))
        if (":" in audio_title) != (":" in candidate_title) and not (":" in audio_full_title and ":" in candidate_title):
            stripped = _pair_score(
                audio_title.split(":", 1)[0].strip(), candidate_title.split(":", 1)[0].strip()
            )
            if stripped > score:
                return stripped, True
        return score, False

    @staticmethod
    def _match_from_pool(candidate_info: dict, score: float) -> dict:
        """Build a suggestion 'match' dict from a candidate-pool entry."""
        return {
            "ebook_filename": candidate_info.get("name", ""),
            "display_name": candidate_info.get("display_name") or candidate_info.get("name", ""),
            "author": candidate_info.get("author", ""),
            "language": candidate_info.get("language", ""),
            "source": candidate_info.get("source", ""),
            "source_id": candidate_info.get("source_id"),
            "source_file_id": candidate_info.get("source_file_id"),
            "primary_ebook": candidate_info.get("primary_ebook"),
            "source_path": candidate_info.get("path") or "",
            "score": round(score, 1),
        }

    _SAME_FOLDER_MEDIA_EXTENSIONS = frozenset({
        ".epub", ".pdf", ".mobi", ".azw", ".azw3", ".cbz", ".cbr",
        ".m4b", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wav",
    })
    _EQUIVALENT_LIBRARY_ROOTS = frozenset({
        "books",
        "ebooks",
        "audiobooks",
        "linker_books",
        "storyteller_library",
    })

    # Wider root set for physical-audio-FILE identity ONLY (#383) — do not fold
    # this into _EQUIVALENT_LIBRARY_ROOTS above, which backs the same-folder
    # EBOOK matching path (_parent_dir_key / _same_directory_key /
    # _paths_share_parent, tests/test_suggestions_same_folder.py) and must keep
    # its current behavior. Roots observed live on real installs: Grimmory
    # (BookLore) serves its libraries at `/Library/...` (ebooks) and
    # `/Audiobook/...` (audio, singular); Audiobookshelf on the same host
    # serves `/audiobooks/...`. Without "library"/"audiobook" here, a flat
    # single-file audiobook path is never deep enough for the >=2-segment
    # suffix rule in `_same_physical_audio` to bridge the two roots, so
    # cross-provider dedupe silently fails for exactly the shallow paths ABS
    # uses most. Paths are casefolded before this set is consulted.
    _PHYSICAL_KEY_LIBRARY_ROOTS = _EQUIVALENT_LIBRARY_ROOTS | {"library", "audiobook"}

    @classmethod
    def _parent_dir_key(cls, raw_path: Any) -> str:
        """Return a normalized parent-directory key for local media paths."""
        text = str(raw_path or "").strip()
        if not text or "://" in text:
            return ""

        normalized = text.replace("\\", "/").strip().rstrip("/")
        if not normalized:
            return ""

        parts = [part for part in normalized.split("/") if part and part != "."]
        if not parts:
            return ""

        last = parts[-1]
        suffix = ""
        if "." in last:
            suffix = f".{last.rsplit('.', 1)[-1].lower()}"
        if suffix in cls._SAME_FOLDER_MEDIA_EXTENSIONS:
            parts = parts[:-1]

        if not parts:
            return ""
        return "/".join(part.lower() for part in parts)

    @classmethod
    def _drop_equivalent_library_root(cls, parts: List[str]) -> List[str]:
        if parts and parts[0] in cls._EQUIVALENT_LIBRARY_ROOTS:
            return parts[1:]
        return parts

    @classmethod
    def _drop_physical_key_library_root(cls, parts: List[str]) -> List[str]:
        """Like `_drop_equivalent_library_root`, but against the wider root set
        used only for physical-audio-file identity (#383) — see
        `_PHYSICAL_KEY_LIBRARY_ROOTS`. Must not be used by the same-folder
        ebook-matching path."""
        if parts and parts[0] in cls._PHYSICAL_KEY_LIBRARY_ROOTS:
            return parts[1:]
        return parts

    @classmethod
    def _same_directory_key(cls, left_key: str, right_key: str) -> bool:
        if not left_key or not right_key:
            return False
        left_parts = left_key.split("/")
        right_parts = right_key.split("/")
        if left_key == right_key:
            return min(len(left_parts), len(right_parts)) >= 2

        left_parts = cls._drop_equivalent_library_root(left_parts)
        right_parts = cls._drop_equivalent_library_root(right_parts)
        if left_parts == right_parts:
            return min(len(left_parts), len(right_parts)) >= 2

        shorter_len = min(len(left_parts), len(right_parts))
        if shorter_len < 2:
            return False
        return left_parts[-shorter_len:] == right_parts[-shorter_len:]

    @classmethod
    def _paths_share_parent(cls, left_path: Any, right_path: Any) -> bool:
        return cls._same_directory_key(
            cls._parent_dir_key(left_path),
            cls._parent_dir_key(right_path),
        )

    @classmethod
    def _physical_audio_key(cls, path: Any) -> str:
        """Normalized full-path identity key for the same physical audio file (#383).

        Unlike `_parent_dir_key` (deliberately parent-directory-only, built for
        same-folder ebook matching), this keeps the FINAL path segment. Real
        audiobook paths are a mix of file paths (".../Title.m4b") and folder paths
        (".../Title"); a parent-only key collapses every single-file audiobook onto
        its shared library root and would dedupe unrelated books that merely live
        under the same root.
        """
        if not path:
            return ""

        normalized = str(path).replace("\\", "/").strip().casefold()
        parts = [part for part in normalized.split("/") if part]
        if not parts:
            return ""

        parts = cls._drop_physical_key_library_root(parts)
        if not parts:
            return ""

        return "/".join(parts)

    @classmethod
    def _same_physical_audio(cls, left: Any, right: Any) -> bool:
        """True when `left` and `right` identify the same physical audiobook file
        (#383) — e.g. Audiobookshelf and Grimmory both pointed at one shared
        `/books` tree. Accepts raw audio paths or already-normalized physical keys
        (`_physical_audio_key` is idempotent).

        Exact key equality covers a bare filename compared against another bare
        filename — specific enough on its own to trust. A suffix match additionally
        covers the same file exposed under a different library root/mount, but only
        once BOTH sides carry 2 or more path segments; a bare filename suffix-matching
        a deep path is too weak a signal to trust.
        """
        left_key = cls._physical_audio_key(left)
        right_key = cls._physical_audio_key(right)
        if not left_key or not right_key:
            return False
        if left_key == right_key:
            return True

        left_parts = left_key.split("/")
        right_parts = right_key.split("/")
        shorter_len = min(len(left_parts), len(right_parts))
        if shorter_len < 2:
            return False
        return left_parts[-shorter_len:] == right_parts[-shorter_len:]

    @classmethod
    def _same_folder_tier(cls, same_folder_count: int, title_score: float) -> tuple[float, str]:
        """Score/reason for a same-folder candidate.

        Exact ('same_folder', 100) requires the folder to hold a single candidate AND the
        titles to loosely agree, so a wrong pairing sharing a grouping folder can't be
        auto-trusted past the judge. Everything else stays reviewable
        ('same_folder_ambiguous', 94, surfaced with a 'Same folder?' badge).
        """
        if same_folder_count == 1 and title_score >= cls._SAME_FOLDER_TITLE_FLOOR:
            return 100.0, "same_folder"
        return 94.0, "same_folder_ambiguous"

    @classmethod
    def _bulk_evidence(cls, candidate_info: dict, audio_names: List[str], names: List[str],
                       author_note: Optional[str], title_key: str, edition_credit: bool) -> dict:
        """Facts `bulk_ineligibility` needs, kept on the match so a cached scan can be rechecked."""
        return {
            "author_agrees": bool(cls._score_author_names(audio_names, names)),
            "author_note": author_note,
            "title_key": title_key,
            "edition_credit": bool(edition_credit or candidate_info.get("edition_credit")),
        }

    @staticmethod
    def _match_identity(match: dict) -> tuple:
        source = normalize_ebook_source(match.get("source"))
        edition = None
        if source in {"BookOrbit", "Booklore"}:
            edition = match.get("source_file_id") or match.get("ebook_filename")
        return (source, str(match.get("source_id") or match.get("ebook_filename") or ""), str(edition or ""))

    @classmethod
    def bulk_ineligibility(cls, suggestion: dict, min_score: float = 100.0,
                           allow_local_file: bool = False) -> Optional[str]:
        """Why a suggestion's top match needs a person to pick it; None when it can be added unattended.

        "Add all exact" (checked again on the server) and auto-match share this; only
        auto-match, which hashes the file and guards its owner, accepts a Local File. A
        match cached before its evidence was recorded fails closed until the next full scan.
        """
        matches = (suggestion or {}).get("matches") or []
        if not matches:
            return "no_match"
        top = matches[0]
        score = float(top.get("score") or 0.0)
        if score < min_score:
            return "below_threshold"
        others = [m for m in matches[1:] if cls._match_identity(m) != cls._match_identity(top)]
        if any(float(m.get("score") or 0.0) >= score for m in others):
            return "tie"
        if top.get("match_reason") == "authoritative":
            return None
        if "author_agrees" not in top:
            return "needs_rescan"
        if (top.get("source") or "") == "Local File" and not allow_local_file:
            return "local_file"
        if top.get("edition_credit") or top.get("match_reason") in ("same_folder_ambiguous", "subtitle_only", "edition"):
            return "edition"
        if not top.get("author_agrees"):
            return "author_unconfirmed"
        title_key = top.get("title_key")
        # Volumes of one series can share a title ("Warlock" #1-#3) even when only one scores 100.
        if not title_key or any(m.get("title_key") == title_key and m.get("author_agrees") for m in others):
            return "same_title"
        return None

    def _audio_series_projection(self, ab: dict) -> dict:
        """Project canonical series fields from the audio anchor only."""
        name = ab.get("audio_series_name")
        sequence = ab.get("audio_series_sequence")
        source = ab.get("audio_series_source")
        if name is None:
            name = ab.get("series_name")
            sequence = ab.get("series_sequence")
            source = source or ab.get("series_source")
        if name is None:
            media = ab.get("media") or {}
            metadata = media.get("metadata") if isinstance(media, dict) else None
            audio_source = self._audio_source(ab).casefold()
            if isinstance(metadata, dict):
                if audio_source == "abs":
                    name, sequence = extract_series_from_abs_metadata(metadata)
                elif audio_source in {"booklore", "bookorbit"}:
                    name, sequence = extract_series_from_library_detail(metadata)
            if not name and audio_source == "abs" and ab.get("audio_series"):
                name, sequence = extract_series_from_abs_metadata(
                    {"seriesName": ab["audio_series"]}
                )
            if name:
                source = source or audio_source.casefold()
        key = normalize_series_key(name) if name else None
        return {
            "series_name": name,
            "series_sequence": sequence,
            "series_source": source,
            "series_key": key,
            "audio_series_name": name,
            "audio_series_sequence": sequence,
            "audio_series_source": source,
            "audio_series_key": key,
        }

    def _suggestion_shell(self, ab: dict, matches: List[dict]) -> dict:
        """Build the suggestion dict skeleton (audio metadata + matches)."""
        audio_source = self._audio_source(ab)
        audio_source_id = self._audio_source_id(ab)
        bridge_key = self._audio_bridge_key(ab)
        audio_title = self._audio_title(ab)
        audio_author = self._audio_author(ab)
        audio_language = self._audio_language(ab)
        audio_cover_url = self._audio_cover_url(ab, audio_source, audio_source_id)
        audio_duration = self._audio_duration(ab)
        return {
            "bridge_key": bridge_key,
            "audio_source": audio_source,
            "audio_source_id": audio_source_id,
            "audio_title": audio_title,
            "audio_author": audio_author,
            "audio_language": audio_language,
            "audio_duration": audio_duration,
            "audio_cover_url": audio_cover_url,
            "audio_path": self._audio_path(ab),
            "audio_provider_book_id": str(ab.get("audio_provider_book_id") or audio_source_id or ""),
            "audio_provider_file_id": str(ab.get("audio_provider_file_id") or ""),
            **self._audio_series_projection(ab),
            # Legacy aliases kept for template/session compatibility.
            "abs_id": bridge_key,
            "abs_title": audio_title,
            "abs_author": audio_author,
            "duration": audio_duration,
            "cover_url": audio_cover_url,
            "matches": matches,
        }

    def _scan_single_audiobook(self, ab: dict, candidate_pool: List[dict]) -> Optional[dict]:
        """Scan one unmatched audiobook and return a suggestion dict or None."""
        audio_source_id = self._audio_source_id(ab)
        bridge_key = self._audio_bridge_key(ab)
        audio_title = self._audio_title(ab)
        audio_author = self._audio_author(ab)

        if not bridge_key or not audio_title:
            return None

        per_book_pool = candidate_pool
        if not per_book_pool:
            # Fallback keeps prior behavior in source setups where no shared pool is available.
            try:
                per_book_pool = self._prepare_candidate_pool(self.get_searchable_ebooks(audio_title))
            except Exception as e:
                self.logger.warning(f"Suggestion scan failed to search ebooks for '{audio_title}': {e}")
                return None

        authoritative = self._find_authoritative_match(per_book_pool, audio_source_id)
        if authoritative is not None:
            self.logger.info(
                f"📌 Authoritative match via audiobookshelf_id for '{audio_title}' "
                f"-> {authoritative.get('display_name') or authoritative.get('name')}"
            )
            return self._suggestion_shell(ab, [authoritative])

        edition = self._find_bookorbit_edition_match(per_book_pool, ab)
        if edition is not None:
            self.logger.info(
                f"📌 Authoritative match via BookOrbit edition for '{audio_title}' "
                f"-> {edition.get('display_name')}"
            )
            return self._suggestion_shell(ab, [edition])

        norm_audio_title = self._normalize_title_for_match(audio_title)
        subtitle = self._audio_subtitle(ab)
        norm_audio_full_title = self._normalize_title_for_match(f"{audio_title}: {subtitle}") if subtitle else ""
        unstripped_audio_title = self._normalize_title_for_match(audio_title, strip_editions=False)
        unstripped_audio_full_title = self._normalize_title_for_match(
            f"{audio_title}: {subtitle}", strip_editions=False) if subtitle else ""
        matches = []
        audio_path = self._audio_path(ab)
        audio_names = self._author_names(audio_author)
        audio_volume = self._audio_volume(audio_title, subtitle)
        # A subtitle that is only a credit ("Book 5") numbers the title, unlike one that
        # names a series ("The Stormlight Archive, Book 1").
        audio_titled_volume = (
            norm_audio_title != self._normalize_title_for_match(audio_title, strip_volume=False)
            or (self._volume_number(subtitle) is not None and norm_audio_full_title == norm_audio_title)
        )
        audio_series = self._audio_series(ab)
        same_folder_count = sum(
            1 for candidate_info in per_book_pool
            if self._paths_share_parent(audio_path, candidate_info.get("path"))
        )
        # Titles compare casefolded; the normalized forms above keep their case for the volume checks.
        cf_audio_title = norm_audio_title.casefold()
        cf_audio_full_title = norm_audio_full_title.casefold()
        cf_unstripped_title = unstripped_audio_title.casefold()
        cf_unstripped_full_title = unstripped_audio_full_title.casefold()
        trailing_number = self._TRAILING_NUMBER_RE.search(cf_audio_title)
        if trailing_number:
            audio_titled_volume = True
            if audio_volume is None:
                audio_volume = int(trailing_number.group(1))
        audio_edition_credit = self._has_edition_credit(audio_title)
        for candidate_info in per_book_pool:
            trusted_names = candidate_info.get("trusted_names") or []
            scored = []
            for norm_title, names in candidate_info["hypotheses"]:
                folded = norm_title.casefold()
                title_score, subtitle_stripped = self._title_score(cf_audio_title, cf_audio_full_title, folded)
                # Whether only dropping the candidate's edition credit made the titles agree.
                unstripped = candidate_info.get("edition_titles", {}).get(norm_title)
                edition_stripped = bool(unstripped) and self._title_score(
                    cf_unstripped_title, cf_unstripped_full_title, unstripped.casefold())[0] < title_score
                exact_title = any(self._same_words_in_order(folded, audio_form)
                                  for audio_form in (cf_audio_title, cf_audio_full_title))
                subtitle_stripped = subtitle_stripped or self._reordered_title(title_score, exact_title)
                # A filename reading with no author can't hide the metadata's credit.
                scored.append((title_score, subtitle_stripped, names or trusted_names,
                               edition_stripped, exact_title, folded))
            # Titles that differ only by noise ("(Unabridged)", a restated series) are the same book.
            if any(self.same_book_title(form, candidate_info.get("title") or "",
                                        series=(audio_series, candidate_info.get("series")))
                   for form in (audio_title, f"{audio_title}: {subtitle}" if subtitle else "")):
                scored.append((100.0, False, scored[0][2], False, True, scored[0][5]))

            if self._paths_share_parent(audio_path, candidate_info.get("path")):
                title_score, _, names, _, _, folded = max(scored, key=lambda s: s[0])
                score, match_reason = self._same_folder_tier(same_folder_count, title_score)
                match = self._match_from_pool(candidate_info, score)
                match["match_reason"] = match_reason
                match.update(self._bulk_evidence(
                    candidate_info, audio_names, names, None, folded, audio_edition_credit))
                matches.append(match)
                continue

            # Volumes of one series can share a bare title ("My Struggle"), so a
            # different series number rules out a candidate titled with the series
            # name. A distinctive title wins over the number, which sources assign
            # differently (Calibre numbers a prequel 0, ABS by publication order).
            candidate_series = candidate_info.get("series")
            same_volume = False
            series_number_compared = False
            if audio_series and candidate_series and audio_series[0] == candidate_series[0]:
                if None not in (audio_series[1], candidate_series[1]):
                    series_number_compared = True
                    if audio_series[1] == candidate_series[1]:
                        same_volume = True
                    elif any(title.casefold() == candidate_series[0]
                             for title, _ in candidate_info["hypotheses"]):
                        continue

            # Normalizing drops a ", Book N" tail, so two volumes of one series would
            # otherwise score as the same title.
            candidate_volume = candidate_info.get("volume")
            if not series_number_compared and self._volumes_conflict(audio_volume, candidate_volume):
                continue
            # Titles that agree only once one side's "Book N" tail is dropped could name any
            # volume. The other side's series number, whatever the series is called, says
            # which one it is.
            volume_only_in_candidate = bool(candidate_info.get("titled_volume")) and audio_volume is None
            volume_only_in_audio = audio_titled_volume and candidate_volume is None
            volume_unconfirmed = False
            if (volume_only_in_candidate or volume_only_in_audio) and not same_volume:
                unnumbered = audio_series if volume_only_in_candidate else candidate_series
                numbered = candidate_volume if volume_only_in_candidate else audio_volume
                if not unnumbered or unnumbered[1] is None:
                    volume_unconfirmed = True
                elif self._volumes_conflict(unnumbered[1], numbered):
                    if unnumbered[0] == norm_audio_title.casefold():
                        continue
                    # Sources number some series differently, so leave it for review.
                    volume_unconfirmed = True

            best = None
            for title_score, subtitle_stripped, names, edition_stripped, exact_title, folded in scored:
                subtitle_stripped = subtitle_stripped or volume_unconfirmed
                score, author_note = self._author_weighted_score(title_score, exact_title, audio_names, names)
                if score is None:
                    continue
                if subtitle_stripped:
                    score = min(score, self._SUBTITLE_STRIPPED_SCORE_CAP)
                if edition_stripped:
                    score = min(score, self._EDITION_STRIPPED_SCORE_CAP)
                if best is None or score > best[0]:
                    best = (score, title_score, subtitle_stripped, edition_stripped, names, author_note, folded)
            if best is None:
                # Every reading of this ebook credits a different author under a different title.
                continue
            score, title_score, subtitle_stripped, edition_stripped, names, author_note, folded = best
            series_match = same_volume and any(
                self._score_author_names(audio_names, names) for _, _, names, _, _, _ in scored
            )

            if series_match:
                score = max(score, self._SERIES_MATCH_SCORE)
            # Low floor on purpose; a strong title also survives a weak/format-mismatched
            # author. Embedding retrieval + the judge gate enforce precision downstream.
            elif score < self._SUGGEST_FUZZY_FLOOR and title_score < self._SUGGEST_TITLE_STRONG:
                continue
            elif title_score < self._SUGGEST_TITLE_FLOOR:
                continue

            direct_match = self._audiobook_matches_candidate(
                ab,
                candidate_info["search_text"],
                audio_title,
                audio_author,
            )

            match = self._match_from_pool(candidate_info, max(score, 0.0))
            match["_direct_match"] = direct_match
            match.update(self._bulk_evidence(
                candidate_info, audio_names, names, author_note, folded,
                audio_edition_credit or edition_stripped))
            if series_match:
                match["match_reason"] = "same_series"
            elif subtitle_stripped:
                match["match_reason"] = "subtitle_only"
            elif edition_stripped:
                match["match_reason"] = "edition"
            matches.append(match)

        if not matches:
            return None

        matches.sort(key=lambda m: (m.get('score', 0), 1 if m.get('_direct_match') else 0), reverse=True)
        for m in matches:
            m.pop('_direct_match', None)

        # Embedding retrieval + Ollama re-rank/judge run in a batched second pass so the
        # embed and chat models each load once for the whole scan (MAX_LOADED_MODELS=1).
        return self._suggestion_shell(ab, matches)

    # --- Ollama-assisted re-ranking (optional, gated) -------------------------

    @staticmethod
    def _env_true(key: str) -> bool:
        from src.api.llm_settings import llm_setting_truthy
        return llm_setting_truthy(key, "false") if key.startswith("OLLAMA_") else env_truthy(key, "false")

    @staticmethod
    def _env_float(key: str, default: float) -> float:
        if key.startswith("OLLAMA_"):
            from src.api.llm_settings import llm_setting_value
            raw = llm_setting_value(key, str(default))
        else:
            raw = os.environ.get(key, default)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default

    def _ollama_ready(self) -> bool:
        client = self.ollama_client
        return bool(client and client.is_configured())

    _EMBED_BATCH = 200

    def _embed_texts(self, texts: List[str]) -> Optional[Dict[str, Any]]:
        """Embed texts (using the per-scan cache). Returns {text: vector} or None on failure.

        Misses are served from the persistent embedding_cache table first, then Ollama.
        Large requests are chunked so a whole-library embed doesn't blow the HTTP timeout.
        """
        cache = self._ollama_embed_cache
        unique = [t for t in dict.fromkeys(texts) if t]
        missing = [t for t in unique if t not in cache]
        missing = self._load_embeddings_from_db(missing)
        new_vectors: Dict[str, Any] = {}
        for start in range(0, len(missing), self._EMBED_BATCH):
            chunk = missing[start:start + self._EMBED_BATCH]
            vectors = self.ollama_client.embed(chunk)
            if vectors is None:
                return None
            for text, vec in zip(chunk, vectors):
                cache[text] = vec
                new_vectors[text] = vec
        self._store_embeddings_in_db(new_vectors)
        return {t: cache.get(t) for t in texts}

    @staticmethod
    def _text_hash(text: str) -> str:
        import hashlib

        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _embed_model_name(self) -> str:
        return str(
            getattr(self.ollama_client, "cache_key", None)
            or getattr(self.ollama_client, "embed_model", "")
            or ""
        )

    def _load_embeddings_from_db(self, missing: List[str]) -> List[str]:
        """Fill the per-scan cache from the persistent table; returns texts still missing.

        Best-effort: any DB problem (including mocked services in tests) leaves
        `missing` unchanged so the scan proceeds against Ollama directly.
        """
        model = self._embed_model_name()
        if not missing or not model:
            return missing
        try:
            if not self._embed_cache_pruned:
                self._embed_cache_pruned = True
                self.database_service.prune_embedding_cache(model)
            hashes = {self._text_hash(t): t for t in missing}
            db_hits = self.database_service.get_cached_embeddings(model, list(hashes.keys()))
            if not isinstance(db_hits, dict):
                return missing
            for text_hash, vector in db_hits.items():
                text = hashes.get(text_hash)
                if text and isinstance(vector, list):
                    self._ollama_embed_cache[text] = vector
            return [t for t in missing if t not in self._ollama_embed_cache]
        except Exception as e:
            self.logger.debug(f"Embedding cache read skipped: {e}")
            return missing

    def _store_embeddings_in_db(self, new_vectors: Dict[str, Any]) -> None:
        model = self._embed_model_name()
        if not new_vectors or not model:
            return
        try:
            self.database_service.save_cached_embeddings(
                model, {self._text_hash(t): v for t, v in new_vectors.items()}
            )
        except Exception as e:
            self.logger.debug(f"Embedding cache write skipped: {e}")

    # Embeddings re-rank the top survivors, not just a mid-score band: band_min is a
    # floor (weaker candidates aren't worth embedding) and the strongest few above it
    # are re-scored so semantic similarity is a primary signal on the head of the list.
    _RERANK_TOP_N = 5

    def _apply_ollama_reranking(
        self, audio_title: str, audio_author: str, matches: List[dict]
    ) -> List[dict]:
        """Single-suggestion embedding re-rank → judge → file-resolution pipeline.

        Retained for callers that score one suggestion at a time; the library scan uses
        `_apply_ollama_reranking_batch` instead to avoid per-book model swaps.
        """
        if not matches or not self._ollama_ready():
            return matches
        matches = self._pin_exact_same_folder_match(matches)
        if self._has_exact_same_folder_match(matches):
            return matches

        matches = self._ollama_rerank_band(audio_title, audio_author, matches)
        matches = self._ollama_judge_and_resolve(audio_title, audio_author, matches)
        return matches

    @staticmethod
    def _has_exact_same_folder_match(matches: List[dict]) -> bool:
        return bool(matches and matches[0].get("match_reason") == "same_folder")

    @staticmethod
    def _pin_exact_same_folder_match(matches: List[dict]) -> List[dict]:
        """Keep the unique same-folder match ahead of optional LLM reranking."""
        if not matches:
            return matches
        exact = next((m for m in matches if m.get("match_reason") == "same_folder"), None)
        if exact is None:
            return matches
        return [exact] + [m for m in matches if m is not exact]

    def _apply_ollama_reranking_batch(self, suggestions: List[dict], progress: Optional[Callable[[int, int], None]] = None) -> Set[str]:
        """Re-rank (embeddings) then judge-gate (chat) all fresh suggestions, batched by
        model so each Ollama model loads once.

        With MAX_LOADED_MODELS=1 on the host, interleaving embed (nomic) and judge (qwen)
        per book swaps models on every call; doing all embeds first, then all judges,
        collapses N swaps to two model loads for the whole scan. Mutates each suggestion's
        'matches' in place and returns the set of bridge_keys that should be SUPPRESSED —
        audiobooks the LLM won't confirm have any real ebook match (so junk / "not even
        close" suggestions don't surface).
        """
        suppressed: Set[str] = set()
        if not suggestions or not self._ollama_ready():
            return suppressed

        rerank_on = self._env_true("OLLAMA_RERANK_SUGGESTIONS")
        judge_on = self._env_true("OLLAMA_JUDGE_SUGGESTIONS")
        if not rerank_on and not judge_on:
            return suppressed

        for s in suggestions:
            s["matches"] = self._pin_exact_same_folder_match(s.get("matches") or [])

        # Phase A — embedding re-rank (nomic loads once). Exact same-folder matches
        # are deterministic and must not be demoted by semantic title/author scoring.
        rerankable = [
            s for s in suggestions
            if len(s.get("matches") or []) >= 2
            and not self._has_exact_same_folder_match(s.get("matches") or [])
        ]
        if rerank_on and rerankable:
            self._prewarm_rerank_embeddings(rerankable)
            for s in rerankable:
                s["matches"] = self._ollama_rerank_band(
                    s.get("audio_title", ""), s.get("audio_author", ""), s["matches"]
                )

        # Phase B — judge gate (qwen loads once). Confirm/pin the top match for the
        # uncertain suggestions; suppress the ones the LLM won't vouch for.
        if not judge_on:
            return suppressed

        gate_on = self._env_true("OLLAMA_SUGGEST_JUDGE_GATE")
        autokeep = self._env_float("OLLAMA_SUGGEST_AUTOKEEP_SCORE", 90.0)
        conf_min = self._env_float("OLLAMA_JUDGE_CONFIDENCE_MIN", 85.0)

        # Build list of suggestions that will actually be judged (same skip rules)
        to_judge = []
        for s in suggestions:
            matches = s.get("matches") or []
            if not matches:
                continue
            if self._has_exact_same_folder_match(matches):
                continue
            if matches[0].get("score", 0) >= autokeep:
                continue
            to_judge.append(s)

        total_to_judge = len(to_judge)
        if progress:
            try:
                progress(0, total_to_judge)
            except Exception:
                pass

        gated = 0
        for idx, s in enumerate(to_judge):
            matches = s.get("matches") or []
            gated += 1
            choice, confidence = self._run_judge(
                s.get("audio_title", ""), s.get("audio_author", ""), matches[:3]
            )
            if progress:
                try:
                    progress(gated, total_to_judge)
                except Exception:
                    pass
            if choice is not None and confidence >= conf_min:
                chosen = matches[:3][choice]
                self.logger.info(
                    f"🧠 Ollama judge confirmed '{chosen.get('display_name')}' for "
                    f"'{s.get('audio_title')}' (confidence {confidence:.0f})"
                )
                s["matches"] = [chosen] + [m for m in matches if m is not chosen]
                self._resolve_real_file(s.get("audio_title", ""), s["matches"][0])
            elif gate_on:
                # LLM won't confirm any candidate as the same work → drop the suggestion.
                self.logger.info(
                    f"🚫 Suppressed suggestion '{s.get('audio_title')}' — LLM found no real "
                    f"ebook match among the top candidates"
                )
                suppressed.add(s.get("bridge_key"))

        if gated:
            self.logger.info(
                f"🧠 Judge gate: reviewed {gated} uncertain suggestion(s), suppressed {len(suppressed)}"
            )
        return suppressed

    # Embedding nearest-neighbour retrieval: how many ebooks to pull per audiobook and
    # the minimum cosine to consider. Permissive on purpose — the judge gate filters.
    _RETRIEVE_TOP_K = 10
    _RETRIEVE_MIN_SIM = 0.5

    def _embedding_retrieval(self, new_candidates, candidate_pool, cache_by_abs) -> None:
        """Pull the semantically-nearest ebooks as candidates so real matches that fuzzy
        scoring missed (number prefixes, '(year)'/'(Unabridged)', author-in-title,
        reordered or differently-worded titles) still reach the judge gate.

        Augments existing suggestions and rescues audiobooks that produced no fuzzy match.
        Retrieval scores are capped below the auto-keep threshold so every embedding-only
        candidate is still confirmed by the judge before it surfaces. Mutates cache_by_abs.
        """
        if not self._env_true("OLLAMA_RERANK_SUGGESTIONS") or not self._ollama_ready():
            return
        if not candidate_pool or not new_candidates:
            return
        try:
            import numpy as np
        except Exception:
            self.logger.info("Embedding retrieval skipped (numpy unavailable)")
            return

        pool_texts = [
            f"{self._normalize_title_for_match(p.get('title', ''))} {p.get('author', '')}".strip()
            for p in candidate_pool
        ]
        audio_texts = [
            f"{self._normalize_title_for_match(self._audio_title(ab))} {self._audio_author(ab)}".strip()
            for _bk, ab in new_candidates
        ]

        embedded = self._embed_texts(pool_texts + audio_texts)
        if embedded is None:
            self.logger.info("Embedding retrieval skipped (embedding unavailable)")
            return

        pool_idx, pool_vecs = [], []
        for i, txt in enumerate(pool_texts):
            vec = embedded.get(txt)
            if vec:
                pool_idx.append(i)
                pool_vecs.append(vec)
        if not pool_vecs:
            return
        pool_matrix = np.asarray(pool_vecs, dtype=np.float32)
        pool_matrix /= (np.linalg.norm(pool_matrix, axis=1, keepdims=True) + 1e-8)

        k = min(self._RETRIEVE_TOP_K, len(pool_idx))
        autokeep = self._env_float("OLLAMA_SUGGEST_AUTOKEEP_SCORE", 90.0)
        score_cap = max(0.0, autokeep - 1.0)  # never auto-keep a pure-embedding candidate
        rescued = augmented = 0

        for (bridge_key, ab), atext in zip(new_candidates, audio_texts):
            avec = embedded.get(atext)
            if not avec:
                continue
            audio_volume = self._audio_volume(self._audio_title(ab), self._audio_subtitle(ab))
            a = np.asarray(avec, dtype=np.float32)
            a /= (np.linalg.norm(a) + 1e-8)
            sims = pool_matrix @ a
            top = np.argpartition(sims, -k)[-k:] if k < len(sims) else np.arange(len(sims))
            hits = sorted(
                ((candidate_pool[pool_idx[j]], float(sims[j])) for j in top if sims[j] >= self._RETRIEVE_MIN_SIM),
                key=lambda x: x[1], reverse=True,
            )
            if not hits:
                continue

            suggestion = cache_by_abs.get(bridge_key)
            seen = set()
            if suggestion:
                for m in suggestion.get("matches", []):
                    seen.add((m.get("source"), str(m.get("source_id"))))
                    seen.add(m.get("ebook_filename"))

            new_matches = []
            for entry, cos in hits:
                if (entry.get("source"), str(entry.get("source_id"))) in seen or entry.get("name") in seen:
                    continue
                # Normalized titles drop the volume, so every volume of a series embeds alike.
                if self._volumes_conflict(audio_volume, entry.get("volume")):
                    continue
                new_matches.append(self._match_from_pool(entry, min(100.0 * cos, score_cap)))
            if not new_matches:
                continue

            if suggestion:
                suggestion["matches"].extend(new_matches)
                suggestion["matches"].sort(key=lambda m: m.get("score", 0), reverse=True)
                augmented += 1
            else:
                shell = self._suggestion_shell(ab, new_matches)
                if shell.get("bridge_key"):
                    cache_by_abs[shell["bridge_key"]] = shell
                    rescued += 1

        if rescued or augmented:
            self.logger.info(
                f"🧠 Embedding retrieval: rescued {rescued} no-fuzzy book(s), "
                f"augmented {augmented} suggestion(s)"
            )

    def _rerank_count(self, matches: List[dict], band_min: float) -> int:
        """How many of the (score-sorted) matches the re-rank pass will re-score."""
        eligible = sum(1 for m in matches if m.get("score", 0) >= band_min)
        return min(self._RERANK_TOP_N, eligible)

    def _prewarm_rerank_embeddings(self, suggestions: List[dict]) -> None:
        """Embed every text the re-rank pass needs in one batched call, so the embed model
        loads once and per-book re-ranking reads from `_ollama_embed_cache`."""
        band_min = self._env_float("OLLAMA_RERANK_BAND_MIN", 60.0)
        texts: List[str] = []
        for s in suggestions:
            matches = s.get("matches") or []
            n = self._rerank_count(matches, band_min)
            if n < 2:
                continue
            texts.append(f"{s.get('audio_title', '')} {s.get('audio_author', '')}".strip())
            for m in matches[:n]:
                texts.append(f"{m.get('display_name') or ''} {m.get('author') or ''}".strip())
        if texts:
            self._embed_texts(texts)

    def _ollama_rerank_band(
        self, audio_title: str, audio_author: str, matches: List[dict]
    ) -> List[dict]:
        """Stage 1: re-score the top candidates above the floor by semantic similarity."""
        if not self._env_true("OLLAMA_RERANK_SUGGESTIONS"):
            return matches

        band_min = self._env_float("OLLAMA_RERANK_BAND_MIN", 60.0)
        n = self._rerank_count(matches, band_min)
        if n < 2:
            return matches

        rerank = matches[:n]
        rest = matches[n:]

        audio_text = f"{audio_title} {audio_author}".strip()
        cand_texts = [
            f"{m.get('display_name') or ''} {m.get('author') or ''}".strip() for m in rerank
        ]
        embedded = self._embed_texts([audio_text] + cand_texts)
        if embedded is None:
            self.logger.info("Ollama re-rank skipped (embedding unavailable)")
            return matches
        audio_vec = embedded.get(audio_text)
        if not audio_vec:
            return matches

        from src.api.ollama_client import cosine_similarity

        for m, ct in zip(rerank, cand_texts):
            if m.get("match_reason") == "same_series":
                # Series metadata identifies these; their titles are unrelated text by design.
                continue
            if m.get("score", 0) >= 100:
                # Exact title and agreeing author: blending would only knock it off 100,
                # out of "Add all exact".
                continue
            cand_vec = embedded.get(ct)
            cos = cosine_similarity(audio_vec, cand_vec) if cand_vec else 0.0
            m["score"] = round(0.6 * m.get("score", 0) + 40.0 * cos, 1)
            if m.get("match_reason") == "subtitle_only":
                # Semantic similarity must not lift a subtitle-only match past the judge.
                m["score"] = min(m["score"], self._SUBTITLE_STRIPPED_SCORE_CAP)
            elif m.get("match_reason") == "edition":
                m["score"] = min(m["score"], self._EDITION_STRIPPED_SCORE_CAP)

        reordered = rerank + rest
        reordered.sort(key=lambda m: m.get("score", 0), reverse=True)
        return reordered

    def _ollama_judge_and_resolve(
        self, audio_title: str, audio_author: str, matches: List[dict], force: bool = False
    ) -> List[dict]:
        """Stage 2: judge ambiguous top-2; Stage 3: resolve the real file on a confident verdict.

        Runs when the top two are within `OLLAMA_JUDGE_MARGIN` OR `force` is set (the
        re-rank pass overturned the fuzzy winner — the case heuristics get wrong most often).
        """
        if not self._env_true("OLLAMA_JUDGE_SUGGESTIONS") or len(matches) < 2:
            return matches

        margin = self._env_float("OLLAMA_JUDGE_MARGIN", 5.0)
        close = (matches[0].get("score", 0) - matches[1].get("score", 0)) <= margin
        if not close and not force:
            return matches  # top match is already clear; don't spend a chat call

        # Normalize the audiobook title once (shares the already-warm chat model) so
        # subtitle/edition/narrator cruft doesn't confuse the judge.
        judge_title, judge_author = craft_search_terms(self.ollama_client, audio_title, audio_author)

        candidates = matches[:3]
        choice, confidence = self._run_judge(judge_title, judge_author, candidates)
        if choice is None:
            return matches

        chosen = candidates[choice]
        self.logger.info(
            f"🧠 Ollama judge picked '{chosen.get('display_name')}' for '{audio_title}' "
            f"(confidence {confidence:.0f})"
        )
        # Pin the chosen match to the top.
        matches = [chosen] + [m for m in matches if m is not chosen]

        if confidence >= self._env_float("OLLAMA_JUDGE_CONFIDENCE_MIN", 85.0):
            self._resolve_real_file(audio_title, chosen)
        return matches

    def _run_judge(self, title: str, author: str, candidates: List[dict]):
        """Ask the chat model which candidate is the SAME WORK as the audiobook.

        Returns (choice_index | None, confidence). choice is None when the model picks
        none / returns nothing usable.
        """
        if not candidates:
            return None, 0.0
        lines = [
            f"{i}. title: {m.get('display_name') or ''} | author: {m.get('author') or ''}"
            for i, m in enumerate(candidates)
        ]
        prompt = (
            "You are matching an audiobook to its ebook edition. Decide which candidate "
            "ebook is the SAME WORK as the audiobook (same book, any edition or translation), "
            "or none of them.\n"
            f"Audiobook: title: {title} | author: {author}\n"
            "Candidate ebooks:\n" + "\n".join(lines) + "\n"
            'Respond ONLY with JSON: {"choice": <candidate number or null>, '
            '"confidence": <integer 0-100>, "reason": "<short>"}'
        )
        from src.services.llm_matching import JUDGE_SCHEMA

        result = self.ollama_client.judge(prompt, schema=JUDGE_SCHEMA)
        return self._parse_judge_result(result, len(candidates))

    @staticmethod
    def _parse_judge_result(result: Any, candidate_count: int) -> tuple[Optional[int], float]:
        if not isinstance(result, dict):
            return None, 0.0
        choice = result.get("choice")
        try:
            confidence = float(result.get("confidence", 0))
        except (TypeError, ValueError):
            confidence = 0.0
        if isinstance(choice, int) and 0 <= choice < candidate_count:
            return choice, confidence
        return None, confidence

    def _run_watch_judge(self, ebook: dict, candidates: List[dict]) -> tuple[Optional[int], float, str]:
        """Ask the shared judge for advice only, without normalizing away volume credits."""
        from src.services.llm_matching import JUDGE_SCHEMA

        def metadata(title: str, subtitle: str, author: str, series: Optional[str],
                     sequence: Any) -> str:
            index = "" if sequence is None else str(sequence)
            return (f"title: {title} | subtitle: {subtitle} | author: {author}"
                    f" | series: {series or ''} | series index: {index}")

        anchor = self._ebook_anchor_fields(ebook)
        target = metadata(anchor["title"], ebook.get("subtitle") or "", anchor["author"],
                          anchor["series_name"], anchor["series_sequence"])
        lines = []
        for i, match in enumerate(candidates):
            extra = match.get("_watch_judge_metadata", match)
            lines.append(f"{i}. " + metadata(
                match.get("audio_title") or "", extra.get("audio_subtitle") or "",
                match.get("audio_author") or "", extra.get("audio_series_name"),
                extra.get("audio_series_sequence")))
        prompt = (
            "You are matching an ebook to its audiobook edition. Decide which candidate "
            "audiobook is the SAME WORK as the ebook (same book, any edition or translation), "
            "or none of them. Different volumes in a series are different works.\n"
            f"Ebook: {target}\n"
            "Candidate audiobooks:\n" + "\n".join(lines) + "\n"
            'Respond ONLY with JSON: {"choice": <candidate number or null>, '
            '"confidence": <integer 0-100>, "reason": "<short>"}'
        )
        result = self.ollama_client.judge(prompt, schema=JUDGE_SCHEMA)
        choice, confidence = self._parse_judge_result(result, len(candidates))
        if (not isinstance(result, dict) or type(result.get("choice")) is not int
                or type(result.get("confidence")) is not int or not 0 <= confidence <= 100):
            choice = None
        reason = result.get("reason") if isinstance(result, dict) else None
        return choice, confidence, reason.strip()[:120] if isinstance(reason, str) else ""

    def _resolve_real_file(self, audio_title: str, chosen: dict) -> None:
        """Stage 3: targeted search to fill in the authoritative file the light pool omitted."""
        from rapidfuzz import fuzz

        try:
            candidates = self.get_searchable_ebooks(audio_title)
        except Exception as e:
            self.logger.warning(f"Ollama file-resolution search failed for '{audio_title}': {e}")
            return

        pool = self._prepare_candidate_pool(candidates)
        if not pool:
            return

        target = f"{chosen.get('display_name') or ''} {chosen.get('author') or ''}".strip()
        best = None
        best_score = 0.0
        for cand in pool:
            score = float(fuzz.token_sort_ratio(target, cand.get("search_text", "")))
            if score > best_score:
                best_score = score
                best = cand

        if best and best_score >= 80 and best.get("name"):
            # Volume guard: a base title ("Apostate Runeblade") fuzzy-matches its sequel
            # ("Apostate Runeblade 2") well above threshold. Refuse to attach the wrong
            # volume's file — the audiobook title carries the authoritative volume number.
            audio_vol = self._trailing_volume(audio_title)
            cand_vol = self._trailing_volume(best.get("title"))
            if audio_vol != cand_vol:
                self.logger.info(
                    f"🔎 Skipped file resolution for '{audio_title}': volume mismatch "
                    f"(audio vol={audio_vol}, candidate '{best.get('title')}' vol={cand_vol})"
                )
                return
            chosen["ebook_filename"] = best["name"]
            chosen["source_file_id"] = best.get("source_file_id")
            chosen["primary_ebook"] = best.get("primary_ebook")
            chosen["source_path"] = best.get("path") or ""
            chosen["source_id"] = best.get("source_id")
            chosen["source"] = best.get("source")
            chosen["language"] = best.get("language", "")
            self.logger.info(
                f"🔎 Resolved real file for '{audio_title}' -> {best['name']} (match {best_score:.0f})"
            )

    @staticmethod
    def _trailing_volume(title: Optional[str]) -> Optional[str]:
        """Extract a trailing volume number, ignoring trailing parentheticals like '(Unabridged)'."""
        text = (title or "").strip()
        text = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()
        match = re.search(r"(\d+)\s*$", text)
        return match.group(1) if match else None

    def _build_audiobook_candidate_pool(self, audiobooks=None) -> List[dict]:
        """Build searchable audiobook candidates once per shelf-watch scan."""
        if audiobooks is None:
            try:
                audiobooks = self.get_audiobooks_conditionally()
            except Exception as e:
                self.logger.warning(f"Shelf-watch scan failed to load audiobook candidate pool: {e}", exc_info=True)
                return []

        raw_count = len(audiobooks) if audiobooks else 0
        prepared = []
        skipped_no_bridge = 0
        skipped_no_title = 0
        for ab in audiobooks or []:
            audio_source = self._audio_source(ab)
            audio_source_id = self._audio_source_id(ab)
            bridge_key = self._audio_bridge_key(ab)
            audio_title = self._audio_title(ab)
            if not bridge_key:
                skipped_no_bridge += 1
                continue
            if not audio_title:
                skipped_no_title += 1
                continue
            audio_author = self._audio_author(ab)
            audio_duration = self._audio_duration(ab)
            audio_cover_url = self._audio_cover_url(ab, audio_source, audio_source_id)
            prepared.append({
                "audio_source": audio_source,
                "audio_source_id": audio_source_id,
                "bridge_key": bridge_key,
                "audio_title": audio_title,
                "audio_author": audio_author,
                "audio_language": self._audio_language(ab),
                "audio_duration": audio_duration,
                "audio_cover_url": audio_cover_url,
                "audio_path": self._audio_path(ab),
                "audio_provider_book_id": str(ab.get("audio_provider_book_id") or audio_source_id or ""),
                "audio_provider_file_id": str(ab.get("audio_provider_file_id") or ""),
                **self._audio_series_projection(ab),
                "audio_subtitle": self._audio_subtitle(ab),
                "audio_series": ab.get("audio_series") or "",
                "search_text": f"{audio_title} {audio_author}".strip(),
            })
        self.logger.info(
            "Shelf-watch candidate pool: raw=%d kept=%d skipped_no_bridge=%d skipped_no_title=%d",
            raw_count, len(prepared), skipped_no_bridge, skipped_no_title,
        )
        return prepared

    @staticmethod
    def _ebook_anchor_fields(ebook: dict) -> dict:
        """Extract provider-neutral identity and display fields from an ebook record."""
        title = (ebook.get("title") or ebook.get("name") or "").strip()
        author = ebook.get("author") or ebook.get("authors") or ""
        if isinstance(author, (list, tuple)):
            author = ", ".join(str(a) for a in author if a)
        author = str(author or "").strip()
        filename = (ebook.get("filename") or ebook.get("fileName") or ebook.get("name") or "").strip()
        path = str(ebook.get("path") or ebook.get("filePath") or ebook.get("filepath") or "").strip()
        source = normalize_ebook_source(ebook.get("source") or ebook.get("ebook_source"))
        if not source and (ebook.get("booklore_id") is not None or ebook.get("grimmory_id") is not None):
            source = "Booklore"
        source_id = next((ebook.get(key) for key in (
            "source_id", "ebook_source_id", "booklore_id", "grimmory_id", "id", "book_id"
        ) if ebook.get(key) is not None), None)
        source_id = str(source_id).strip() if source_id is not None else None
        legacy_id = ebook.get("grimmory_id")
        if legacy_id is None and source.casefold() == "booklore":
            legacy_id = source_id
        if legacy_id is None:
            legacy_id = ebook.get("id") if ebook.get("id") is not None else ebook.get("book_id")
        document_id = ebook.get("document_id") or ebook.get("documentId")
        if document_id is None:
            document_id = next((
                prefix + str(ebook[field]).strip()
                for field, prefix in (("isbn", "isbn:"), ("doi", "doi:"))
                if ebook.get(field) is not None
            ), ebook.get("urn"))
        series_name, series_sequence = ebook.get("series_name"), ebook.get("series_sequence")
        if series_name is None:
            series_name, series_sequence = extract_series_from_library_detail(ebook)
        return {
            "title": title,
            "author": author,
            "filename": filename,
            "source": source,
            "source_id": source_id,
            "ebook_key": ebook_key(
                source, source_id, path, document_id,
            ),
            "grimmory_id": str(legacy_id).strip() if legacy_id is not None else "",
            "path": path,
            "series_name": series_name,
            "series_sequence": series_sequence,
            "series_source": ebook.get("series_source"),
            "series_key": normalize_series_key(series_name) if series_name else None,
        }

    @classmethod
    def _title_number(cls, title: str, normalized: str) -> Optional[float]:
        """The volume a title names: a "Book 3" credit, else a bare trailing number ("Rescue 3")."""
        volume = cls._volume_number(title)
        if volume is not None:
            return volume
        match = cls._TRAILING_NUMBER_RE.search(normalized)
        return int(match.group(1)) if match else None

    @staticmethod
    def _bare_surname_overlap(names: List[str], other_names: List[str]) -> bool:
        """A surname-only credit ("Tolkien") may be the same person as a full name ending in it."""
        def bare(ns): return {n.casefold() for n in ns if len(n.split()) == 1}
        def last(ns): return {n.split()[-1].casefold() for n in ns if n.split()}
        return bool(bare(names) & last(other_names) or bare(other_names) & last(names))

    @classmethod
    def _same_words_in_order(cls, title: str, other: str) -> bool:
        if not title:
            return False
        a = cls._comparable_title(title)
        b = cls._comparable_title(other)
        if a.split() == b.split():
            return True
        if cls._CJK_RE.search(a) or cls._CJK_RE.search(b):
            return re.sub(r"\s+", "", a) == re.sub(r"\s+", "", b)
        return False

    @staticmethod
    def _reordered_title(title_score: float, exact_title: bool) -> bool:
        """Token-sort scoring ignores word order, so "Immortal Mana" scores 100 against
        "Mana Immortal"; that stays reviewable, like a dropped subtitle."""
        return title_score >= 100 and not exact_title

    @classmethod
    def _author_weighted_score(cls, title_score: float, exact_title: bool, names: List[str],
                               other_names: List[str]) -> tuple[Optional[float], Optional[str]]:
        """Combine a title score with author evidence: ``(score, note)``; a None score rules the pair out.

        Agreeing authors weigh 30%. Missing evidence on either side (or a bare surname
        credit) scores the title alone, and only an exact title reaches auto-match
        confidence. Credited authors who are different people rule out a different
        title; an identical title stays reviewable. The note is "author_missing" or
        "author_conflict" when that evidence decided the score.
        """
        author_score = cls._score_author_names(names, other_names)
        if author_score:
            return (title_score * 0.7) + (author_score * 0.3), None
        if names and other_names and not cls._bare_surname_overlap(names, other_names):
            return (cls._AUTHOR_CONFLICT_SCORE if exact_title else None), "author_conflict"
        score = title_score if exact_title else min(title_score, cls._NO_AUTHOR_INEXACT_SCORE_CAP)
        return score, "author_missing"

    _EDITION_CREDIT_WORDS = (_EDITION_QUALIFIERS - {"unabridged"}) | frozenset((
        "edition adaptation dramatized dramatised dramatization dramatisation").split())

    @classmethod
    def _has_edition_credit(cls, title: str) -> bool:
        """Whether matching ignores an edition or adaptation credit in the title
        ("Expanded Edition", "(20th Anniversary Edition)", "[Dramatized Adaptation]").
        "(Unabridged)" is not one."""
        if cls._normalize_title_for_match(title, strip_editions=False) != cls._normalize_title_for_match(title):
            return True
        return any(
            {word.lower() for word in re.findall(r"[^\W\d_]+", group)} & cls._EDITION_CREDIT_WORDS
            for group in re.findall(r"[\(\[]([^\)\]]*)[\)\]]", title or "")
        )

    _LISTENING_CREDIT_RE = re.compile(
        r"\s*[\(\[]\s*(?:unabridged|audiobook)(?:\s*,\s*(?:unabridged|audiobook))*\s*[\)\]]", re.IGNORECASE)

    @classmethod
    def _book_title_key(cls, title: str) -> tuple[str, Optional[float]]:
        """(letters and digits of the title, the volume it names) for ``same_book_title``."""
        plain = cls._LISTENING_CREDIT_RE.sub("", title)
        # Any other parenthetical ("(Part 2)", "(Movie Tie-In)") stays part of the title.
        plain = re.sub(r"[\(\[]([^\)\]]*)[\)\]]", r" \1", plain)
        plain = cls._comparable_title(cls._normalize_title_for_match(plain, strip_volume=False))
        return re.sub(r"[\W_]+", "", plain.casefold()), cls._title_number(title, plain.casefold())

    @classmethod
    def same_book_title(cls, title: str, other: str, series: Iterable[Optional[tuple]] = ()) -> bool:
        """Whether two titles name the same book. Case, punctuation, "(Unabridged)", a
        form-only subtitle (": A Novel") and a subtitle restating a known series and part
        ("Title: Series, Book 2") don't count; an edition credit, any other parenthetical
        or a different volume number does. ``series`` holds (name, index) pairs known
        for either book."""
        if not title or not other:
            return False
        if re.sub(r"[\W_]+", "", title.casefold()) == re.sub(r"[\W_]+", "", other.casefold()):
            return True
        if cls._has_edition_credit(title) or cls._has_edition_credit(other):
            return False
        keys = cls._book_title_key(title), cls._book_title_key(other)
        if keys[0] == keys[1]:
            return bool(keys[0][0])
        for name, index in (pair for pair in series if pair):
            name_key = re.sub(r"[\W_]+", "", str(name or "").casefold())
            try:
                number = float(index) if index not in (None, "") and not isinstance(index, bool) else None
            except (TypeError, ValueError):
                number = None
            digits = re.sub(r"\W+", "", f"{number:g}") if number is not None else ""
            parts = {"", *((digits, f"book{digits}", f"volume{digits}", f"vol{digits}") if digits else ())}
            for (short, short_number), (long, long_number) in (keys, keys[::-1]):
                if (name_key and short and long.startswith(short + name_key)
                        and long[len(short + name_key):] in parts
                        and {short_number, long_number} <= {None, number}):
                    return True
        return False

    @classmethod
    def _ebook_audio_pair_score(cls, ebook_title: str, ebook_names: List[str],
                                audio_title: str, audio_author: str,
                                *, evidence: Optional[dict] = None) -> Optional[float]:
        """Score a shelf-watch ebook against one audiobook; None rules the pair out.

        Titles compare normalized, so "(Unabridged)" and letter case don't count. A
        missing author on either side scores the title alone, and only an exact title
        reaches auto-match confidence. Credited authors who are different people rule
        out a different title ("Little Eyes" vs "Little Eve"); an identical title stays
        reviewable. Different volume numbers rule the pair out, and a number on one
        side only stays reviewable.
        """
        norm_ebook = cls._normalize_title_for_match(ebook_title).casefold() or ebook_title.casefold()
        norm_audio = cls._normalize_title_for_match(audio_title).casefold() or audio_title.casefold()
        ebook_number = cls._title_number(ebook_title, norm_ebook)
        audio_number = cls._title_number(audio_title, norm_audio)
        if cls._volumes_conflict(ebook_number, audio_number):
            return None
        title_score, subtitle_stripped = cls._title_score(norm_ebook, "", norm_audio)
        exact_title = cls._same_words_in_order(norm_ebook, norm_audio)
        score, note = cls._author_weighted_score(
            title_score, exact_title, ebook_names, cls._author_names(audio_author))
        if score is None:
            return None
        reordered_title = cls._reordered_title(title_score, exact_title)
        if (subtitle_stripped or reordered_title
                or (ebook_number is None) != (audio_number is None)):
            score = min(score, cls._SUBTITLE_STRIPPED_SCORE_CAP)
        if evidence is not None and score >= 60:
            evidence["match_reason"] = (note or
                ("edition" if cls._has_edition_credit(ebook_title) or cls._has_edition_credit(audio_title)
                 else "subtitle_only" if subtitle_stripped or reordered_title
                 else "title_author"))
        return score

    def _watch_volume_conflict(self, anchor: dict, audio: dict,
                               *, evidence: Optional[dict] = None) -> bool:
        """Reject conflicting known volumes using the Discover title and series parsers."""
        ebook_title = anchor["title"]
        audio_title = audio.get("audio_title") or ""
        ebook_normalized = self._normalize_title_for_match(ebook_title).casefold()
        audio_normalized = self._normalize_title_for_match(audio_title).casefold()
        ebook_number = self._title_number(ebook_title, ebook_normalized)
        audio_title_number = self._title_number(audio_title, audio_normalized)
        audio_number = audio_title_number
        if audio_number is None:
            audio_number = self._audio_volume(audio_title, self._audio_subtitle(audio))

        ebook_series = self._series_key(
            anchor.get("series_name"), _coerce_sequence(anchor.get("series_sequence")))
        audio_sequence = audio.get("audio_series_sequence")
        if audio_sequence is None:
            audio_sequence = audio.get("series_sequence")
        audio_series = self._series_key(
            audio.get("audio_series_name") or audio.get("series_name"),
            _coerce_sequence(audio_sequence),
        ) or self._audio_series(audio)
        # BookOrbit subtitles can number a subseries rather than the catalog series.
        # Prefer explicit same-series indices to a subtitle, not to a numbered title.
        if (audio.get("audio_source") == "BookOrbit" and audio_title_number is None
                and audio_number is not None and ebook_series and audio_series
                and ebook_series[0] == audio_series[0]
                and None not in (ebook_series[1], audio_series[1])):
            audio_number = audio_series[1]

        def record_agreement() -> None:
            if (evidence is None or ebook_number is None or audio_number is None
                    or self._volumes_conflict(ebook_number, audio_number)):
                return
            if (ebook_series and ebook_series == audio_series
                    and ebook_series[1] is not None
                    and not self._volumes_conflict(ebook_series[1], ebook_number)):
                evidence["volume_reason"] = "same_series"
            elif self._same_words_in_order(
                self._TRAILING_NUMBER_RE.sub("", ebook_normalized).strip(),
                self._TRAILING_NUMBER_RE.sub("", audio_normalized).strip(),
            ):
                evidence["volume_reason"] = "same_volume"

        if ebook_number is not None and audio_number is not None:
            record_agreement()
            return self._volumes_conflict(ebook_number, audio_number)
        if ebook_series and audio_series and ebook_series[0] != audio_series[0]:
            return False
        # An index from a different series is not a volume credit for this title.
        # With only one series name, require the other title's stem to name it.
        if ebook_number is None and ebook_series:
            audio_stem = self._TRAILING_NUMBER_RE.sub("", audio_normalized).strip()
            if audio_series or (audio_stem and f" {audio_stem} " in f" {ebook_series[0]} "):
                ebook_number = ebook_series[1]
        if audio_number is None and audio_series:
            ebook_stem = self._TRAILING_NUMBER_RE.sub("", ebook_normalized).strip()
            if ebook_series or (ebook_stem and f" {ebook_stem} " in f" {audio_series[0]} "):
                audio_number = audio_series[1]
        record_agreement()
        return self._volumes_conflict(ebook_number, audio_number)

    def scan_ebook_candidates(
        self, ebook: dict, pool: AudioCandidateIndex | dict | List[dict] | None,
        *, structured_volume: bool = True,
    ) -> Optional[dict]:
        """Score an ebook against audio; acquisition may also check the legacy ranking."""
        discovery = None
        if isinstance(pool, AudioCandidateIndex):
            discovery = pool.shortlist(ebook)
            candidate_pool = discovery["candidates"]
        elif isinstance(pool, dict) and "candidates" in pool:
            discovery = pool
            candidate_pool = pool["candidates"]
        else:
            candidate_pool = list(pool or [])
            discovery = {
                "complete": True, "unknown": False,
                "candidate_count": len(candidate_pool), "visited_count": 0,
            }
        from rapidfuzz import fuzz

        anchor = self._ebook_anchor_fields(ebook)
        if not anchor["title"]:
            self.logger.debug(
                f"Shelf-watch scan: skipping '{anchor.get('filename')}' — no anchor title"
            )
            return self._ebook_scan_status(anchor, [], discovery) if discovery["unknown"] else None

        if not candidate_pool:
            self.logger.debug(
                f"Shelf-watch scan: '{anchor['title']}' — candidate pool empty"
            )
            return self._ebook_scan_status(anchor, [], discovery) if discovery["unknown"] else None

        edition = self._bookorbit_edition_audio_match(ebook, candidate_pool)
        if edition is not None:
            self.logger.info(
                f"📌 Authoritative match via BookOrbit edition for '{anchor['title']}' "
                f"-> {edition['audio_title']}"
            )
            return self._ebook_scan_status(anchor, [edition], discovery)

        ebook_title = anchor["title"]
        ebook_author = anchor["author"]
        ebook_names = self._author_names(ebook_author)

        matches = []
        conflicting_scores: list[float] = []
        best_overall = None  # Track the highest-scoring candidate even if below the floor.
        same_folder_count = sum(
            1 for cand in candidate_pool
            if self._paths_share_parent(
                anchor.get("path"),
                cand.get("audio_path") or cand.get("path"),
            )
        )
        for cand in candidate_pool:
            cand_title = cand.get("audio_title") or ""
            cand_author = cand.get("audio_author") or ""

            same_folder = self._paths_share_parent(
                anchor.get("path"),
                cand.get("audio_path") or cand.get("path"),
            )
            if same_folder:
                title_score = float(fuzz.token_sort_ratio(ebook_title, cand_title))
                score, match_reason = self._same_folder_tier(same_folder_count, title_score)
                if structured_volume and self._watch_volume_conflict(anchor, cand):
                    conflicting_scores.append(score)
                    self.logger.info("Shelf-watch scan: '%s' — conflicting volume for %s", ebook_title, cand.get("bridge_key"))
                    continue
                matches.append({
                    "audio_source": cand.get("audio_source", ""),
                    "audio_source_id": cand.get("audio_source_id", ""),
                    "bridge_key": cand.get("bridge_key", ""),
                    "audio_title": cand_title,
                    "audio_author": cand_author,
                    "audio_language": cand.get("audio_language", ""),
                    "audio_duration": cand.get("audio_duration"),
                    "audio_cover_url": cand.get("audio_cover_url", ""),
                    "audio_provider_book_id": cand.get("audio_provider_book_id", ""),
                    "audio_provider_file_id": cand.get("audio_provider_file_id", ""),
                    "score": score,
                    "match_reason": match_reason,
                })
                if best_overall is None or score > best_overall[0]:
                    best_overall = (score, cand_title, cand_author)
                continue

            evidence: dict = {}
            score = self._ebook_audio_pair_score(
                ebook_title, ebook_names, cand_title, cand_author,
                evidence=evidence if structured_volume else None)
            if score is None:
                continue
            if score >= 60 and structured_volume and self._watch_volume_conflict(anchor, cand, evidence=evidence):
                conflicting_scores.append(round(score, 1))
                self.logger.info("Shelf-watch scan: '%s' — conflicting volume for %s", ebook_title, cand.get("bridge_key"))
                continue

            if best_overall is None or score > best_overall[0]:
                best_overall = (score, cand_title, cand_author)

            if score < 60:
                continue

            reason = evidence.get("match_reason")
            if reason == "title_author":
                reason = evidence.get("volume_reason") or reason
            matches.append({
                "audio_source": cand.get("audio_source", ""),
                "audio_source_id": cand.get("audio_source_id", ""),
                "bridge_key": cand.get("bridge_key", ""),
                "audio_title": cand_title,
                "audio_author": cand_author,
                "audio_language": cand.get("audio_language", ""),
                "audio_duration": cand.get("audio_duration"),
                "audio_cover_url": cand.get("audio_cover_url", ""),
                "audio_provider_book_id": cand.get("audio_provider_book_id", ""),
                "audio_provider_file_id": cand.get("audio_provider_file_id", ""),
                "score": round(score, 1),
                **({"match_reason": reason} if structured_volume else {}),
            })

        if not matches:
            if best_overall is not None:
                self.logger.info(
                    f"Shelf-watch scan: '{ebook_title}' / '{ebook_author}' — "
                    f"no audio above 60-point floor. Closest: '{best_overall[1]}' / "
                    f"'{best_overall[2]}' score={round(best_overall[0], 1)}"
                )
            else:
                self.logger.info(
                    f"Shelf-watch scan: '{ebook_title}' — pool empty after candidate filtering"
                )
            return self._ebook_scan_status(anchor, [], discovery) if discovery["unknown"] else None

        matches.sort(key=lambda m: m.get("score", 0), reverse=True)
        result = self._ebook_scan_status(anchor, matches, discovery)
        if conflicting_scores:
            # Scores are unchanged: a removed candidate at or above the surviving
            # winner's score means the old ranking would not auto-pair that winner.
            result["volume_conflict_top_score"] = max(conflicting_scores)
            result["volume_conflicts_excluded"] = len(conflicting_scores)
        return result

    @staticmethod
    def _ebook_scan_status(anchor: dict, matches: list[dict], discovery: dict) -> dict:
        return {
            "ebook_anchor": anchor,
            "matches": matches,
            "complete": discovery["complete"],
            "unknown": discovery["unknown"],
            "candidate_count": discovery["candidate_count"],
            "visited_count": discovery["visited_count"],
        }

    def _bookorbit_edition_audio_match(self, ebook: dict, candidate_pool: List[dict]) -> Optional[dict]:
        """A 100 match for the one unmapped BookOrbit audiobook BookOrbit groups with this ebook.

        Two audiobook editions, a known language mismatch or an audiobook already mapped
        fall back to scoring.
        """
        audio_ids = {str(i) for i in ebook.get("edition_audio_ids") or ebook.get("editionAudioIds") or []}
        if not audio_ids:
            return None
        partners = {
            str(cand.get("audio_source_id")): cand for cand in candidate_pool
            if str(cand.get("audio_source") or "").casefold() == "bookorbit"
            and str(cand.get("audio_source_id")) in audio_ids
        }
        if len(partners) != 1:
            return None
        cand = next(iter(partners.values()))
        ebook_language = language_key(ebook.get("language"))
        audio_language = language_key(cand.get("audio_language"))
        if ebook_language and audio_language and ebook_language != audio_language:
            return None
        if (cand.get("bridge_key") and self.database_service.get_book(cand["bridge_key"])
                or self.database_service.get_book_by_audio_source("BookOrbit", str(cand.get("audio_source_id")))):
            return None
        match = {field: cand.get(field, "") for field in (
            "audio_source", "audio_source_id", "bridge_key", "audio_title", "audio_author",
            "audio_language", "audio_cover_url", "audio_provider_book_id", "audio_provider_file_id",
        )}
        match.update(audio_duration=cand.get("audio_duration"), score=100.0,
                     match_reason="authoritative", authority="bookorbit_edition")
        return match

    def _scan_single_ebook(self, ebook: dict, candidate_pool: List[dict],
                           *, structured_volume: bool = True) -> Optional[dict]:
        """Score Watch candidates, carrying transient metadata for advisory review."""
        result = self.scan_ebook_candidates(ebook, candidate_pool, structured_volume=structured_volume)
        # The scorer's saved match shape omits volume credits. Retain these only
        # for the judge; Discover and the persisted Watch snapshot stay unchanged.
        if structured_volume and result and len(result["matches"]) > 1:
            by_key = {c["bridge_key"]: c for c in candidate_pool if c.get("bridge_key")}
            for match in result["matches"]:
                candidate = by_key.get(match.get("bridge_key"))
                if candidate is not None:
                    match["_watch_judge_metadata"] = {
                        key: candidate.get(key) for key in
                        ("audio_subtitle", "audio_series_name", "audio_series_sequence")
                    }
        return result

    def _collapse_duplicate_physical_audio(
        self, unmatched_audiobooks: List[tuple[str, dict]],
    ) -> List[tuple[str, dict]]:
        """Collapse unmatched `(bridge_key, ab)` records that are the same physical
        audiobook (#383) down to one per physical file, keeping the entry from the
        most-preferred provider (`AUDIO_SOURCE_PROVIDER_PREFERENCE`, ties broken by
        bridge key ascending). Records with no path (`_physical_audio_key` == "",
        e.g. BookOrbit) pass through untouched and are never grouped with each other.
        """
        keyed: List[tuple[int, str]] = []
        for idx, (_bridge_key, ab) in enumerate(unmatched_audiobooks):
            physical_key = self._physical_audio_key(self._audio_path(ab))
            if physical_key:
                keyed.append((idx, physical_key))

        if len(keyed) < 2:
            return unmatched_audiobooks

        parent = {idx: idx for idx, _key in keyed}

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        # Bucket by final path segment before the pairwise scan (#383 perf).
        # `_same_physical_audio` can only ever return True when both keys share
        # the same final segment: exact key equality trivially shares it, and a
        # suffix match requires >=2 segments which always includes the last one.
        # So two records whose final segment differs can never be duplicates,
        # and grouping by it first turns the exhaustive O(n^2) comparison into
        # per-bucket comparisons only (a unique final segment needs none at
        # all). This narrows which pairs get compared only — the resulting
        # groups (and therefore the collapse result) are identical to the
        # exhaustive pairwise scan for every input.
        buckets: Dict[str, List[tuple[int, str]]] = {}
        for idx, key in keyed:
            final_segment = key.rsplit("/", 1)[-1]
            buckets.setdefault(final_segment, []).append((idx, key))

        for bucket in buckets.values():
            for i, (idx_a, key_a) in enumerate(bucket):
                for idx_b, key_b in bucket[i + 1:]:
                    if self._same_physical_audio(key_a, key_b):
                        root_a, root_b = find(idx_a), find(idx_b)
                        if root_a != root_b:
                            parent[root_b] = root_a

        groups: Dict[int, List[int]] = {}
        for idx, _key in keyed:
            groups.setdefault(find(idx), []).append(idx)

        def _preference_rank(idx: int) -> tuple[int, str]:
            bridge_key, ab = unmatched_audiobooks[idx]
            source = self._audio_source(ab)
            try:
                source_rank = AUDIO_SOURCE_PROVIDER_PREFERENCE.index(source)
            except ValueError:
                source_rank = len(AUDIO_SOURCE_PROVIDER_PREFERENCE)
            return (source_rank, bridge_key)

        drop_indices: Set[int] = set()
        for group_indices in groups.values():
            if len(group_indices) < 2:
                continue

            ordered = sorted(group_indices, key=_preference_rank)
            keep_bridge_key, keep_ab = unmatched_audiobooks[ordered[0]]
            keep_physical_key = self._physical_audio_key(self._audio_path(keep_ab))
            for dup_idx in ordered[1:]:
                drop_indices.add(dup_idx)
                dup_bridge_key, _dup_ab = unmatched_audiobooks[dup_idx]
                self.logger.info(
                    f"🧹 Suggestions: collapsed duplicate audiobook '{dup_bridge_key}' "
                    f"into '{keep_bridge_key}' (same physical file: {keep_physical_key})"
                )

        if not drop_indices:
            return unmatched_audiobooks
        return [
            item for idx, item in enumerate(unmatched_audiobooks) if idx not in drop_indices
        ]

    def scan_library_suggestions(
        self,
        cached_suggestions_by_abs: Optional[Dict[str, dict]] = None,
        cached_no_match_abs_ids: Optional[List[str]] = None,
        progress_callback: Optional[Callable[[dict], None]] = None,
        mapped_books=None,
        paired_ebooks=None,
    ) -> dict:
        """Scan unmatched audiobooks, reusing cache and only scanning newly unmatched IDs."""
        cached_suggestions_by_abs = dict(cached_suggestions_by_abs or {})
        cached_no_match_abs_ids_set = set(cached_no_match_abs_ids or [])

        def emit_progress(
            phase: str,
            percent: float,
            message: str,
            scanned_new_done: int,
            scanned_new_total: int,
            reused_cached: int,
            total_unmatched: int,
        ):
            if not progress_callback:
                return
            try:
                progress_callback({
                    "phase": phase,
                    "percent": int(max(0, min(100, round(percent)))),
                    "message": message,
                    "scanned_new_done": scanned_new_done,
                    "scanned_new_total": scanned_new_total,
                    "reused_cached": reused_cached,
                    "total_unmatched": total_unmatched,
                })
            except Exception:
                pass

        try:
            all_audiobooks = self.get_audiobooks_conditionally()
        except Exception as e:
            self.logger.error(f"Failed to load audiobooks for suggestions scan: {e}")
            return {
                "suggestions": [],
                "cache_by_abs": {},
                "no_match_abs_ids": [],
                "stats": {"scanned_new": 0, "reused_cached": 0, "total_unmatched": 0}
            }

        from src.utils.user_context import get_current_user_id
        scan_user_id = get_current_user_id()
        matched_bridge_keys = set()
        companion_keys = self.database_service.get_companion_suggestion_keys(scan_user_id)
        if isinstance(companion_keys, set):
            matched_bridge_keys.update(companion_keys)
        if mapped_books is None:
            mapped_books = self.database_service.get_all_books(user_id=scan_user_id)
        self._paired_ebooks = paired_ebooks or PairedEbooks(mapped_books, self.database_service, scan_user_id)
        for book in mapped_books:
            abs_id = getattr(book, "abs_id", None)
            if abs_id:
                matched_bridge_keys.add(str(abs_id))
            mapped_audio_source = getattr(book, "audio_source", None) or "ABS"
            mapped_audio_source_id = getattr(book, "audio_source_id", None)
            if mapped_audio_source_id:
                mapped_key = self._build_bridge_key(str(mapped_audio_source), str(mapped_audio_source_id))
                if mapped_key:
                    matched_bridge_keys.add(mapped_key)

        ignored_source_ids = self.get_ignored_suggestion_source_ids(user_id=scan_user_id)

        # Physical-file identity of already-matched books (#383): when the same physical
        # audiobook is indexed by more than one provider (e.g. ABS + Grimmory pointed at
        # the same shared /books tree), matching the ABS copy must not leave the
        # Grimmory copy re-surfacing as "unmatched" on the very next scan.
        matched_physical_keys: Set[str] = set()
        unmatched_audiobooks = []
        for ab in all_audiobooks:
            bridge_key = self._audio_bridge_key(ab)
            if not bridge_key:
                continue
            if bridge_key in matched_bridge_keys:
                physical_key = self._physical_audio_key(self._audio_path(ab))
                if physical_key:
                    matched_physical_keys.add(physical_key)
                continue
            if bridge_key in ignored_source_ids:
                continue
            unmatched_audiobooks.append((bridge_key, ab))

        if matched_physical_keys:
            unmatched_audiobooks = [
                (bridge_key, ab) for bridge_key, ab in unmatched_audiobooks
                if not any(
                    self._same_physical_audio(self._audio_path(ab), matched_key)
                    for matched_key in matched_physical_keys
                )
            ]

        # Collapse duplicate unmatched records for the same physical audiobook seen
        # through more than one provider (#383) down to one, so the Suggestions page
        # doesn't offer the same audiobook twice.
        unmatched_audiobooks = self._collapse_duplicate_physical_audio(unmatched_audiobooks)

        unmatched_abs_ids = {bridge_key for bridge_key, _ab in unmatched_audiobooks}

        # Keep only cache entries still relevant to current unmatched universe.
        cache_by_abs = {
            abs_id: suggestion
            for abs_id, suggestion in cached_suggestions_by_abs.items()
            if abs_id in unmatched_abs_ids and abs_id not in ignored_source_ids
            and not any(self._paired_ebooks.contains(m) for m in suggestion.get("matches") or [])
        }
        no_match_abs_ids_set = {
            abs_id for abs_id in cached_no_match_abs_ids_set
            if abs_id in unmatched_abs_ids and abs_id not in ignored_source_ids
        }
        reused_cached_count = len(cache_by_abs) + len(no_match_abs_ids_set)

        # Cached pairs retain their matches but follow the current audio anchor.
        ab_by_bridge = {bk: ab for bk, ab in unmatched_audiobooks}
        for bridge_key, suggestion in cache_by_abs.items():
            ab = ab_by_bridge.get(bridge_key)
            if ab:
                suggestion.update(self._audio_series_projection(ab))

        new_scan_candidates = [
            (bridge_key, ab) for bridge_key, ab in unmatched_audiobooks
            if bridge_key not in cache_by_abs and bridge_key not in no_match_abs_ids_set
        ]

        total_unmatched = len(unmatched_abs_ids)
        scanned_new_total = len(new_scan_candidates)
        scanned_new_done = 0

        # With the local-LLM pass on, scanning fills the first half of the bar and the LLM the rest.
        llm_pass_enabled = (
            self._ollama_ready()
            and (self._env_true("OLLAMA_RERANK_SUGGESTIONS") or self._env_true("OLLAMA_JUDGE_SUGGESTIONS"))
        )
        scan_scale = 0.5 if llm_pass_enabled else 1.0

        if total_unmatched == 0:
            emit_progress(
                phase="finalizing",
                percent=100,
                message="No unmatched audiobooks to scan",
                scanned_new_done=0,
                scanned_new_total=0,
                reused_cached=reused_cached_count,
                total_unmatched=0,
            )
        else:
            base_initial_percent = (reused_cached_count / total_unmatched) * 100
            initial_percent = base_initial_percent * scan_scale
            if scanned_new_total > 0:
                msg = f"Scanning 0/{scanned_new_total} new audiobooks..."
            else:
                msg = "All unmatched audiobooks served from cache"
            emit_progress(
                phase="scanning",
                percent=initial_percent,
                message=msg,
                scanned_new_done=0,
                scanned_new_total=scanned_new_total,
                reused_cached=reused_cached_count,
                total_unmatched=total_unmatched,
            )

        candidate_pool = []
        if scanned_new_total > 0:
            base_percent = (reused_cached_count / total_unmatched) * 100 if total_unmatched else 0
            percent = base_percent * scan_scale
            emit_progress(
                phase="loading_candidates",
                percent=percent,
                message="Loading ebook candidates...",
                scanned_new_done=0,
                scanned_new_total=scanned_new_total,
                reused_cached=reused_cached_count,
                total_unmatched=total_unmatched,
            )
            candidate_pool = self._build_ebook_candidate_pool()
            self.logger.info(
                "Suggestions scan candidate pool loaded: %s ebooks for %s new audiobooks",
                len(candidate_pool),
                scanned_new_total,
            )

        for idx, (bridge_key, ab) in enumerate(new_scan_candidates, start=1):
            suggestion = self._scan_single_audiobook(ab, candidate_pool)
            if suggestion:
                cache_by_abs[bridge_key] = suggestion
                no_match_abs_ids_set.discard(bridge_key)
            # no-match is finalized AFTER embedding retrieval (which can rescue books that
            # produced no fuzzy candidate) and the judge gate.
            scanned_new_done = idx
            processed_total = reused_cached_count + scanned_new_done
            base_percent = (processed_total / total_unmatched) * 100 if total_unmatched else 100
            percent = base_percent * scan_scale
            emit_progress(
                phase="scanning",
                percent=percent,
                message=f"Scanning {scanned_new_done}/{scanned_new_total} new audiobooks...",
                scanned_new_done=scanned_new_done,
                scanned_new_total=scanned_new_total,
                reused_cached=reused_cached_count,
                total_unmatched=total_unmatched,
            )

        # Embedding nearest-neighbour retrieval: pull semantically-matching ebooks that
        # fuzzy scoring missed (and rescue books with no fuzzy candidate at all).
        if new_scan_candidates and self._ollama_ready():
            base_percent = (reused_cached_count + scanned_new_done) / total_unmatched * 100 if total_unmatched else 100
            percent = base_percent * scan_scale
            emit_progress(
                phase="reranking",
                percent=percent,
                message="Finding matches with embeddings...",
                scanned_new_done=scanned_new_done,
                scanned_new_total=scanned_new_total,
                reused_cached=reused_cached_count,
                total_unmatched=total_unmatched,
            )
            self._embedding_retrieval(new_scan_candidates, candidate_pool, cache_by_abs)

        # Batched Ollama pass (embed-rerank then judge-gate) over every freshly-built
        # suggestion, so each model loads once instead of swapping per book.
        fresh_suggestions = [
            cache_by_abs[bk] for bk, _ab in new_scan_candidates if bk in cache_by_abs
        ]
        if fresh_suggestions and self._ollama_ready():
            base_percent = (reused_cached_count + scanned_new_done) / total_unmatched * 100 if total_unmatched else 100
            percent = base_percent * scan_scale
            emit_progress(
                phase="reranking",
                percent=percent,
                message="Refining matches with local LLM...",
                scanned_new_done=scanned_new_done,
                scanned_new_total=scanned_new_total,
                reused_cached=reused_cached_count,
                total_unmatched=total_unmatched,
            )
            def progress_cb(done, total):
                pct = 50 + 50 * (done / total) if total else 50
                emit_progress(
                    phase="reranking",
                    percent=pct,
                    message=f"Checking matches with local LLM {done}/{total}...",
                    scanned_new_done=scanned_new_done,
                    scanned_new_total=scanned_new_total,
                    reused_cached=reused_cached_count,
                    total_unmatched=total_unmatched,
                )
            suppressed = self._apply_ollama_reranking_batch(fresh_suggestions, progress=progress_cb)
            for bridge_key in suppressed:
                if bridge_key:
                    cache_by_abs.pop(bridge_key, None)

        # Finalize no-match for the newly scanned books (anything still without a suggestion).
        for bridge_key, _ab in new_scan_candidates:
            if bridge_key in cache_by_abs:
                no_match_abs_ids_set.discard(bridge_key)
            else:
                no_match_abs_ids_set.add(bridge_key)

        suggestions = [self._paired_ebooks.filter_suggestion(row) for row in cache_by_abs.values()]
        suggestions = [row for row in suggestions if row is not None]
        suggestions.sort(key=lambda s: s.get('matches', [{}])[0].get('score', 0), reverse=True)

        emit_progress(
            phase="finalizing",
            percent=100,
            message=f"Scan complete. {len(suggestions)} suggestions ready.",
            scanned_new_done=scanned_new_total,
            scanned_new_total=scanned_new_total,
            reused_cached=reused_cached_count,
            total_unmatched=total_unmatched,
        )

        return {
            "suggestions": suggestions,
            "cache_by_abs": cache_by_abs,
            "no_match_abs_ids": sorted(no_match_abs_ids_set),
            "stats": {
                "scanned_new": len(new_scan_candidates),
                "reused_cached": reused_cached_count,
                "total_unmatched": total_unmatched,
                "candidate_pool_size": len(candidate_pool),
            },
        }
