#!/usr/bin/env python3
"""
Dependency Injection Container for abs-kosync-bridge.
Using python-dependency-injector library for proper DI functionality.
"""

import logging
from pathlib import Path
import os

from src.utils.config_loader import env_truthy

from dependency_injector import containers, providers

# Import all the classes we'll be using
from src.api.api_clients import ABSClient, KoSyncClient
from src.api.booklore_client import BookloreClient
from src.api.bookfusion_client import BookFusionClient
from src.api.bookorbit_client import BookOrbitClient
from src.api.shelfmark_client import ShelfmarkClient
from src.api.cwa_client import CWAClient
from src.api.cwa_sync_api import CWASyncApi
from src.api.hardcover_client import HardcoverClient
from src.api.llm_client import create_llm_client
from src.api.kavita_client import KavitaClient, KavitaKoSyncClient
from src.api.storygraph_client import StorygraphClient
from src.api.goodreads_client import GoodreadsClient
from src.api.fable_client import FableClient
from src.api.storyteller_api import StorytellerAPIClient
from src.db.database_service import DatabaseService
from src.services.audio_repoint_service import AudioRepointService
from src.utils.ebook_utils import EbookParser
from src.utils.transcriber import AudioTranscriber
from src.utils.smil_extractor import SmilExtractor
from src.utils.polisher import Polisher
from src.services.alignment_service import AlignmentService
from src.services.library_service import LibraryService
from src.services.migration_service import MigrationService
from src.services.forge_service import ForgeService
from src.services.koreader_device_sync_service import KOReaderDeviceSyncService
from src.services.audio_source_adapters import ABSAudioSourceAdapter, BookLoreAudioSourceAdapter, BookOrbitAudioSourceAdapter
from src.services.calibre_identifier_resolver import CalibreIdentifierResolver
from src.services.acquisition_service import AcquisitionService
from src.services.book_mapping_service import BookMappingService
from src.services.shelf_watch_service import ShelfWatchService
from src.services.user_client_registry import UserClientRegistry
from src.sync_clients.abs_sync_client import ABSSyncClient
from src.sync_clients.kosync_sync_client import KoSyncSyncClient
from src.sync_clients.kavita_sync_client import KavitaSyncClient
from src.sync_clients.storyteller_sync_client import StorytellerSyncClient
from src.sync_clients.booklore_sync_client import BookloreSyncClient
from src.sync_clients.bookfusion_sync_client import BookFusionSyncClient
from src.sync_clients.booklore_audio_sync_client import BookLoreAudioSyncClient
from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
from src.sync_clients.bookorbit_audio_sync_client import BookOrbitAudioSyncClient
from src.sync_clients.abs_ebook_sync_client import ABSEbookSyncClient
from src.sync_clients.cwa_sync_client import CWASyncClient
from src.sync_clients.hardcover_sync_client import HardcoverSyncClient
from src.sync_clients.storygraph_sync_client import StorygraphSyncClient
from src.sync_clients.goodreads_sync_client import GoodreadsSyncClient
from src.sync_clients.fable_sync_client import FableSyncClient
from src.sync_manager import SyncManager

logger = logging.getLogger(__name__)

class Container(containers.DeclarativeContainer):
    """Main dependency injection container using dependency-injector library."""

    # Configuration
    config = providers.Configuration()

    # Configuration values from environment (Lazy evaluation)
    data_dir = providers.Factory(
        lambda: Path(os.environ.get("DATA_DIR", "/data"))
    )
    
    books_dir = providers.Factory(
        lambda: Path(os.environ.get("BOOKS_DIR", "/books"))
    )
    
    db_file = providers.Factory(
        lambda data_dir: data_dir / "mapping_db.json",
        data_dir=data_dir
    )
    state_file = providers.Factory(
        lambda data_dir: data_dir / "last_state.json",
        data_dir=data_dir
    )
    epub_cache_dir = providers.Factory(
        lambda data_dir: data_dir / "epub_cache",
        data_dir=data_dir
    )
    
    # Lazy load specific config values
    delta_abs_thresh = providers.Factory(lambda: float(os.getenv("SYNC_DELTA_ABS_SECONDS", 60)))
    delta_kosync_thresh = providers.Factory(lambda: float(os.getenv("SYNC_DELTA_KOSYNC_PERCENT", 1)) / 100.0)
    kosync_use_percentage_from_server = providers.Factory(lambda: env_truthy("KOSYNC_USE_PERCENTAGE_FROM_SERVER", "false"))

    # API Clients
    abs_client = providers.Singleton(ABSClient)

    kosync_client = providers.Singleton(KoSyncClient)

    # SQLAlchemy Database Service - Moved up for dependency injection
    database_service = providers.Singleton(
        DatabaseService,
        providers.Factory(
            lambda data_dir: str(data_dir / "database.db"),
            data_dir=data_dir
        )
    )

    # Historical provider name kept for compatibility with existing services; the
    # object is now selected by LLM_PROVIDER.
    ollama_client = providers.Singleton(create_llm_client)

    booklore_client = providers.Singleton(
        BookloreClient,
        database_service=database_service,
        ollama_client=ollama_client
    )
    bookfusion_client = providers.Singleton(
        BookFusionClient,
        database_service=database_service,
    )
    bookorbit_client = providers.Singleton(BookOrbitClient, ollama_client=ollama_client)
    kavita_client = providers.Singleton(KavitaClient)
    kavita_kosync_client = providers.Singleton(KavitaKoSyncClient)

    hardcover_client = providers.Singleton(HardcoverClient)
    storygraph_client = providers.Singleton(StorygraphClient)
    goodreads_client = providers.Singleton(GoodreadsClient, database_service=database_service)
    fable_client = providers.Singleton(FableClient, database_service=database_service)
    shelfmark_client = providers.Singleton(ShelfmarkClient)

    cwa_client = providers.Singleton(CWAClient)

    cwa_sync_api = providers.Singleton(
        CWASyncApi,
        cwa_client=cwa_client
    )

    calibre_identifier_resolver = providers.Singleton(
        CalibreIdentifierResolver,
        cwa_client=cwa_client,
    )

    # Ebook parser
    ebook_parser = providers.Singleton(
        EbookParser,
        books_dir,
        epub_cache_dir=epub_cache_dir,
        ollama_client=ollama_client,
        calibre_file_ids=database_service,
    )

    # Smil Extractor Provider
    smil_extractor = providers.Singleton(
        SmilExtractor
    )

    # Polisher
    polisher = providers.Singleton(
        Polisher
    )

    # Services
    alignment_service = providers.Singleton(
        AlignmentService,
        database_service=database_service,
        polisher=polisher,
        ollama_client=ollama_client
    )

    library_service = providers.Singleton(
        LibraryService,
        database_service=database_service,
        booklore_client=booklore_client,
        cwa_client=cwa_client,
        abs_client=abs_client,
        epub_cache_dir=epub_cache_dir,
        bookorbit_client=bookorbit_client,
        kavita_client=kavita_client,
    )

    koreader_device_sync_service = providers.Singleton(
        KOReaderDeviceSyncService,
        database_service=database_service,
        ebook_parser=ebook_parser,
        abs_client=abs_client,
        booklore_client=booklore_client,
        cwa_client=cwa_client,
        kavita_client=kavita_client,
        epub_cache_dir=epub_cache_dir,
        bookorbit_client=bookorbit_client,
    )

    migration_service = providers.Singleton(
        MigrationService,
        database_service=database_service,
        alignment_service=alignment_service,
        data_dir=data_dir
    )

    # Storyteller client with factory
    storyteller_client = providers.Singleton(
        StorytellerAPIClient
    )

    # Transcriber
    transcriber = providers.Singleton(
        AudioTranscriber,
        data_dir,
        smil_extractor,
        polisher,
        ollama_client=ollama_client
    )

    # Sync clients
    abs_sync_client = providers.Singleton(
        ABSSyncClient,
        abs_client,
        transcriber,
        ebook_parser,
        alignment_service
    )

    kosync_sync_client = providers.Singleton(
        KoSyncSyncClient,
        kosync_client,
        ebook_parser
    )

    kavita_sync_client = providers.Singleton(
        KavitaSyncClient,
        kavita_kosync_client,
        ebook_parser,
    )

    storyteller_sync_client = providers.Singleton(
        StorytellerSyncClient,
        storyteller_client,
        ebook_parser,
        database_service
    )

    booklore_sync_client = providers.Singleton(
        BookloreSyncClient,
        booklore_client,
        ebook_parser
    )

    bookfusion_sync_client = providers.Singleton(
        BookFusionSyncClient,
        bookfusion_client,
        ebook_parser
    )

    booklore_audio_sync_client = providers.Singleton(
        BookLoreAudioSyncClient,
        booklore_client,
        ebook_parser,
        alignment_service=alignment_service,
    )

    bookorbit_sync_client = providers.Singleton(
        BookOrbitSyncClient,
        bookorbit_client,
        ebook_parser,
    )

    bookorbit_audio_sync_client = providers.Singleton(
        BookOrbitAudioSyncClient,
        bookorbit_client,
        ebook_parser,
        alignment_service=alignment_service,
    )

    abs_ebook_sync_client = providers.Singleton(
        ABSEbookSyncClient,
        abs_client,
        ebook_parser
    )

    cwa_sync_client = providers.Singleton(
        CWASyncClient,
        cwa_sync_api,
        cwa_client,
        ebook_parser
    )

    hardcover_sync_client = providers.Singleton(
        HardcoverSyncClient,
        hardcover_client,
        ebook_parser,
        abs_client,
        database_service,
        ollama_client=ollama_client,
        booklore_client=booklore_client,
        bookorbit_client=bookorbit_client,
        kavita_client=kavita_client,
    )

    storygraph_sync_client = providers.Singleton(
        StorygraphSyncClient,
        storygraph_client,
        ebook_parser,
        abs_client,
        database_service,
        ollama_client=ollama_client,
        booklore_client=booklore_client,
        bookorbit_client=bookorbit_client,
        kavita_client=kavita_client,
    )

    goodreads_sync_client = providers.Singleton(
        GoodreadsSyncClient,
        goodreads_client,
        ebook_parser,
        abs_client,
        database_service,
        ollama_client=ollama_client,
        booklore_client=booklore_client,
        bookorbit_client=bookorbit_client,
        kavita_client=kavita_client,
    )

    fable_sync_client = providers.Singleton(
        FableSyncClient,
        fable_client,
        ebook_parser,
        abs_client,
        database_service,
        ollama_client=ollama_client,
        booklore_client=booklore_client,
        bookorbit_client=bookorbit_client,
        kavita_client=kavita_client,
    )

    abs_audio_source_adapter = providers.Singleton(
        ABSAudioSourceAdapter,
        abs_client=abs_client,
        data_dir=data_dir,
    )

    booklore_audio_source_adapter = providers.Singleton(
        BookLoreAudioSourceAdapter,
        booklore_client=booklore_client,
        data_dir=data_dir,
    )

    bookorbit_audio_source_adapter = providers.Singleton(
        BookOrbitAudioSourceAdapter,
        bookorbit_client=bookorbit_client,
        data_dir=data_dir,
    )

    audio_source_adapters = providers.Dict(
        ABS=abs_audio_source_adapter,
        BookLore=booklore_audio_source_adapter,
        BookOrbit=bookorbit_audio_source_adapter,
    )

    # Sync clients dictionary for reuse
    sync_clients = providers.Dict(
        ABS=abs_sync_client,
        ABSEbook=abs_ebook_sync_client,
        KoSync=kosync_sync_client,
        Kavita=kavita_sync_client,
        Storyteller=storyteller_sync_client,
        BookLore=booklore_sync_client,
        BookFusion=bookfusion_sync_client,
        BookLoreAudio=booklore_audio_sync_client,
        BookOrbit=bookorbit_sync_client,
        BookOrbitAudio=bookorbit_audio_sync_client,
        CWA=cwa_sync_client,
        Hardcover=hardcover_sync_client,
        StoryGraph=storygraph_sync_client,
        Goodreads=goodreads_sync_client,
        Fable=fable_sync_client,
    )

    # Constructed after the sync clients so forge completion can run the same
    # Hardcover/StoryGraph automatch as the regular match path.
    forge_service = providers.Singleton(
        ForgeService,
        database_service=database_service,
        abs_client=abs_client,
        booklore_client=booklore_client,
        bookorbit_client=bookorbit_client,
        kavita_client=kavita_client,
        storyteller_client=storyteller_client,
        library_service=library_service,
        ebook_parser=ebook_parser,
        transcriber=transcriber,
        alignment_service=alignment_service,
        sync_clients=providers.Dict(
            Hardcover=hardcover_sync_client,
            StoryGraph=storygraph_sync_client,
            Goodreads=goodreads_sync_client,
            Fable=fable_sync_client,
        ),
    )

    # Per-user client registry (multi-user). Builds per-user API + sync clients
    # from each user's stored credentials, reusing the shared catalog services.
    user_client_registry = providers.Singleton(
        UserClientRegistry,
        database_service=database_service,
        ebook_parser=ebook_parser,
        alignment_service=alignment_service,
        transcriber=transcriber,
        ollama_client=ollama_client,
        epub_cache_dir=epub_cache_dir,
    )

    # Bulk audio-provider repoint (ABS -> BookOrbit) for already-matched books.
    audio_repoint_service = providers.Singleton(
        AudioRepointService,
        database_service=database_service,
        bookorbit_client=bookorbit_client,
    )

    # Book mapping helper for shelf-watch auto-matches + ebook-only fallbacks.
    # Constructed late so it can pull sync_clients (also a Singleton) for Hardcover/StoryGraph automatch.
    book_mapping_service = providers.Singleton(
        BookMappingService,
        database_service=database_service,
        booklore_client=booklore_client,
        bookorbit_client=bookorbit_client,
        kavita_client=kavita_client,
        ebook_parser=ebook_parser,
        abs_client=abs_client,
        sync_clients=providers.Dict(
            Hardcover=hardcover_sync_client,
            StoryGraph=storygraph_sync_client,
            Goodreads=goodreads_sync_client,
            Fable=fable_sync_client,
        ),
        user_client_registry=user_client_registry,
    )

    # "Up Next" shelf watchers (Grimmory + BookOrbit). SuggestionsService is
    # lazy-imported from web_server at first use to avoid the module-load-time
    # cycle (web_server owns the closures the SuggestionsService captures).
    shelf_watch_service = providers.Singleton(
        ShelfWatchService,
        booklore_client=booklore_client,
        database_service=database_service,
        book_mapping_service=book_mapping_service,
        source_name='BookLore',
        env_prefix='BOOKLORE',
        user_client_registry=user_client_registry,
    )

    shelf_watch_service_bookorbit = providers.Singleton(
        ShelfWatchService,
        booklore_client=bookorbit_client,
        database_service=database_service,
        book_mapping_service=book_mapping_service,
        forge_service=forge_service,
        source_name='BookOrbit',
        env_prefix='BOOKORBIT',
        user_client_registry=user_client_registry,
    )

    shelf_watch_service_kavita = providers.Singleton(
        ShelfWatchService,
        booklore_client=kavita_client,
        database_service=database_service,
        book_mapping_service=book_mapping_service,
        source_name='Kavita',
        env_prefix='KAVITA',
        user_client_registry=user_client_registry,
    )

    shelf_watch_services = providers.List(
        shelf_watch_service,
        shelf_watch_service_bookorbit,
        shelf_watch_service_kavita,
    )

    shelf_watch_services_by_client = providers.Dict(
        BookLore=shelf_watch_service,
        BookOrbit=shelf_watch_service_bookorbit,
        Kavita=shelf_watch_service_kavita,
    )

    # Follows readers' BookOrbit requests to arrival and pairs them with the book they already had.
    acquisition_service = providers.Singleton(
        AcquisitionService,
        database_service=database_service,
        book_mapping_service=book_mapping_service,
        shelf_watch_service=shelf_watch_service_bookorbit,
    )

    # Sync Manager
    sync_manager = providers.Singleton(
        SyncManager,
        abs_client=abs_client,
        booklore_client=booklore_client,
        bookfusion_client=bookfusion_client,
        bookorbit_client=bookorbit_client,
        kavita_client=kavita_client,
        hardcover_client=hardcover_client,
        storyteller_client=storyteller_client,
        transcriber=transcriber,
        ebook_parser=ebook_parser,
        database_service=database_service,
        sync_clients=sync_clients,
        
        # Injected services
        alignment_service=alignment_service,
        library_service=library_service,
        migration_service=migration_service,
        shelf_watch_service=shelf_watch_service,
        shelf_watch_services=shelf_watch_services,
        acquisition_service=acquisition_service,
        audio_source_adapters=audio_source_adapters,

        epub_cache_dir=epub_cache_dir,
        data_dir=data_dir,
        books_dir=books_dir,
        user_client_registry=user_client_registry,
        defer_network_startup_checks=True,
    )


# Global container instance
container = Container()

def create_container() -> Container:
    """Create and configure the DI container with all application dependencies."""
    return container
