"""Per-user client registry (multi-user Phase 2).

Builds and caches a per-user bundle of API + sync clients, each constructed
with that user's stored credentials (overlaid on the global config). Catalog
services — database, ebook parser, alignment, transcriber, ollama — are SHARED
(passed in) because the library/mappings/alignments are shared across users.

A bundle mirrors the client wiring in di_container, but scoped to one user.
"""

import logging
import threading
from dataclasses import dataclass, field
from typing import Optional

from src.utils.user_config import (
    PER_USER_CREDENTIAL_KEYS,
    PER_USER_PREFERENCE_KEYS,
    _ALLOW_GLOBAL_FALLBACK_KEY,
    global_fallback_allowed,
)

from src.api.api_clients import ABSClient, KoSyncClient
from src.api.storyteller_api import StorytellerAPIClient
from src.api.cwa_client import CWAClient
from src.api.cwa_sync_api import CWASyncApi
from src.api.bookorbit_client import BookOrbitClient
from src.api.bookfusion_client import BookFusionClient
from src.api.bookfusion_upload_client import BookFusionUploadClient
from src.api.booklore_client import BookloreClient
from src.api.kavita_client import KavitaClient, KavitaKoSyncClient
from src.api.hardcover_client import HardcoverClient
from src.api.storygraph_client import StorygraphClient
from src.api.goodreads_client import GoodreadsClient
from src.api.fable_client import FableClient
from src.api.shelfmark_client import ShelfmarkClient

from src.sync_clients.abs_sync_client import ABSSyncClient
from src.sync_clients.abs_ebook_sync_client import ABSEbookSyncClient
from src.sync_clients.kosync_sync_client import KoSyncSyncClient
from src.sync_clients.kavita_sync_client import KavitaSyncClient
from src.sync_clients.storyteller_sync_client import StorytellerSyncClient
from src.sync_clients.booklore_sync_client import BookloreSyncClient
from src.sync_clients.bookfusion_sync_client import BookFusionSyncClient
from src.sync_clients.kindle_sync_client import KindleSyncClient
from src.sync_clients.booklore_audio_sync_client import BookLoreAudioSyncClient
from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
from src.sync_clients.bookorbit_audio_sync_client import BookOrbitAudioSyncClient
from src.sync_clients.cwa_sync_client import CWASyncClient
from src.sync_clients.hardcover_sync_client import HardcoverSyncClient
from src.sync_clients.storygraph_sync_client import StorygraphSyncClient
from src.sync_clients.goodreads_sync_client import GoodreadsSyncClient
from src.sync_clients.fable_sync_client import FableSyncClient
from src.services.library_service import LibraryService

logger = logging.getLogger(__name__)


@dataclass
class UserClients:
    """A user's API clients + sync-client dict (catalog services are shared)."""
    user_id: int
    abs_client: object
    kosync_client: object
    storyteller_client: object
    cwa_client: object
    bookorbit_client: object
    bookfusion_client: object
    bookfusion_upload_client: object
    booklore_client: object
    hardcover_client: object
    storygraph_client: object
    goodreads_client: object = None
    fable_client: object = None
    kavita_client: object = None
    shelfmark_client: object = None
    library_service: object = None
    sync_clients: dict = field(default_factory=dict)
    credentials: dict = field(default_factory=dict)


class UserClientRegistry:
    def __init__(self, database_service, ebook_parser, alignment_service,
                 transcriber=None, ollama_client=None, epub_cache_dir=None):
        self.database_service = database_service
        self.ebook_parser = ebook_parser
        self.alignment_service = alignment_service
        self.transcriber = transcriber
        self.ollama_client = ollama_client
        self.epub_cache_dir = epub_cache_dir
        self._cache = {}
        self._lock = threading.RLock()

    def _user_credentials(self, user_id: int) -> dict:
        """Per-user override dict, limited to recognized per-user keys and
        reading preferences (sync cycles read both from this dict).

        Raises on database exceptions so the caller can distinguish a transient
        DB failure from a legitimately empty credential set (which is valid and
        should be cached).
        """
        stored = self.database_service.get_user_credentials(user_id) or {}
        creds = {k: v for k, v in stored.items()
                 if k in PER_USER_CREDENTIAL_KEYS or k in PER_USER_PREFERENCE_KEYS}
        user = self.database_service.get_user(user_id)
        creds[_ALLOW_GLOBAL_FALLBACK_KEY] = global_fallback_allowed(self.database_service, user)
        return creds

    def get_clients(self, user_id: int) -> UserClients:
        """Return the cached per-user bundle, building it on first access.

        On a transient DB exception the bundle is returned but NOT cached, so
        a subsequent request re-reads the DB. A legitimately empty credential
        set is cached normally.
        """
        with self._lock:
            bundle = self._cache.get(user_id)
            if bundle is None:
                try:
                    creds = self._user_credentials(user_id)
                except Exception as exc:
                    logger.warning(
                        "Transient DB error building client bundle for user %s: %s "
                        "(returning fallback, not caching)",
                        user_id,
                        exc,
                        exc_info=True,
                    )
                    return self._build(user_id, {_ALLOW_GLOBAL_FALLBACK_KEY: False})
                bundle = self._build(user_id, creds)
                self._cache[user_id] = bundle
            return bundle

    def new_clients(self, user_id: Optional[int]) -> UserClients:
        """A bundle nobody else holds, for a reader that looks at a service on its own schedule.

        The API clients remember the last position they read and send its revision with
        the next write. A second reader of the shared bundle would refresh that behind
        the sync cycle's back and hide a move the service would otherwise refuse to
        overwrite. ``None`` is an install without accounts.
        """
        return self._build(user_id, None if user_id is None else self._user_credentials(user_id))

    def invalidate(self, user_id: int = None) -> None:
        """Drop cached bundle(s) — call after a user's credentials change."""
        with self._lock:
            if user_id is None:
                self._cache.clear()
            else:
                self._cache.pop(user_id, None)

    def _build(self, user_id: int, creds: dict) -> UserClients:
        ep = self.ebook_parser
        align = self.alignment_service
        db = self.database_service

        abs_client = ABSClient(credentials=creds)
        kosync_client = KoSyncClient(credentials=creds)
        storyteller_client = StorytellerAPIClient(credentials=creds)
        cwa_client = CWAClient(credentials=creds)
        cwa_sync_api = CWASyncApi(cwa_client=cwa_client, credentials=creds)
        bookorbit_client = BookOrbitClient(ollama_client=self.ollama_client, credentials=creds)
        bookfusion_client = BookFusionClient(credentials=creds, database_service=db, user_id=user_id)
        bookfusion_upload_client = BookFusionUploadClient(credentials=creds, database_service=db, user_id=user_id)
        booklore_client = BookloreClient(database_service=db, ollama_client=self.ollama_client, credentials=creds)
        kavita_client = KavitaClient(credentials=creds)
        kavita_kosync_client = KavitaKoSyncClient(credentials=creds)
        hardcover_client = HardcoverClient(credentials=creds)
        storygraph_client = StorygraphClient(credentials=creds)
        goodreads_client = GoodreadsClient(credentials=creds, database_service=db, user_id=user_id)
        fable_client = FableClient(credentials=creds, database_service=db, user_id=user_id)
        shelfmark_client = ShelfmarkClient(credentials=creds)

        # Per-user library service for ebook acquisition/search (uses this
        # user's abs/cwa/booklore/bookorbit clients). Requires an epub cache dir.
        library_service = None
        if self.epub_cache_dir is not None:
            library_service = LibraryService(
                database_service=db,
                booklore_client=booklore_client,
                cwa_client=cwa_client,
                abs_client=abs_client,
                epub_cache_dir=self.epub_cache_dir,
                bookorbit_client=bookorbit_client,
                kavita_client=kavita_client,
            )

        sync_clients = {
            "ABS": ABSSyncClient(abs_client, self.transcriber, ep, align, db, user_id),
            "ABSEbook": ABSEbookSyncClient(abs_client, ep),
            "KoSync": KoSyncSyncClient(kosync_client, ep),
            "Kavita": KavitaSyncClient(kavita_kosync_client, ep),
            "Storyteller": StorytellerSyncClient(storyteller_client, ep, db),
            "BookLore": BookloreSyncClient(booklore_client, ep),
            "BookFusion": BookFusionSyncClient(bookfusion_client, ep, database_service=db, user_id=user_id),
            "Kindle": KindleSyncClient(ep, database_service=db, user_id=user_id),
            "BookLoreAudio": BookLoreAudioSyncClient(booklore_client, ep, alignment_service=align, database_service=db, user_id=user_id),
            "BookOrbit": BookOrbitSyncClient(bookorbit_client, ep, database_service=db, user_id=user_id),
            "BookOrbitAudio": BookOrbitAudioSyncClient(bookorbit_client, ep, alignment_service=align, database_service=db, user_id=user_id),
            "CWA": CWASyncClient(cwa_sync_api, cwa_client, ep),
            "Hardcover": HardcoverSyncClient(hardcover_client, ep, abs_client, db, ollama_client=self.ollama_client, booklore_client=booklore_client, bookorbit_client=bookorbit_client, kavita_client=kavita_client, user_id=user_id),
            "StoryGraph": StorygraphSyncClient(storygraph_client, ep, abs_client, db, ollama_client=self.ollama_client, booklore_client=booklore_client, bookorbit_client=bookorbit_client, kavita_client=kavita_client),
            "Goodreads": GoodreadsSyncClient(goodreads_client, ep, abs_client, db, ollama_client=self.ollama_client, booklore_client=booklore_client, bookorbit_client=bookorbit_client, kavita_client=kavita_client),
            "Fable": FableSyncClient(fable_client, ep, abs_client, db, ollama_client=self.ollama_client, booklore_client=booklore_client, bookorbit_client=bookorbit_client, kavita_client=kavita_client),
        }

        return UserClients(
            user_id=user_id,
            abs_client=abs_client,
            kosync_client=kosync_client,
            storyteller_client=storyteller_client,
            cwa_client=cwa_client,
            bookorbit_client=bookorbit_client,
            bookfusion_client=bookfusion_client,
            bookfusion_upload_client=bookfusion_upload_client,
            booklore_client=booklore_client,
            kavita_client=kavita_client,
            hardcover_client=hardcover_client,
            storygraph_client=storygraph_client,
            goodreads_client=goodreads_client,
            fable_client=fable_client,
            shelfmark_client=shelfmark_client,
            library_service=library_service,
            sync_clients=sync_clients,
            credentials=creds,
        )
