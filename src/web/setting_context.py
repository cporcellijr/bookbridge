"""Presentation-only relevance and advanced controls for the New UI."""

from collections.abc import Mapping, Sequence
from typing import TypedDict

from src.utils.config_loader import DEFAULT_CONFIG
from src.utils.user_config import PER_USER_FIELD_GROUPS
from src.web.service_visibility import ServiceVisibility


SETTING_REQUIRES: dict[str, str] = {
    # The Alignment tab and audio-specific controls elsewhere.
    "CTC_ENABLED": "audio",
    "SMIL_SKIP_CTC": "audio",
    "CTC_MODEL": "audio",
    "CTC_QUARTZNET_MODEL_PATH": "audio",
    "CTC_DEVICE": "audio",
    "TRANSCRIPTION_PROVIDER": "audio",
    "AUDIO_SPLIT_DURATION_MINUTES": "audio",
    "TRANSCRIPT_MIN_COVERAGE": "audio",
    "WHISPER_CPP_URL": "audio",
    "WHISPER_CPP_TIMEOUT": "audio",
    "WHISPER_CPP_CHUNK_MINUTES": "audio",
    "WHISPER_CPP_SEND_ORIGINAL": "audio",
    "DEEPGRAM_API_KEY": "audio",
    "DEEPGRAM_MODEL": "audio",
    "WHISPER_MODEL": "audio",
    "WHISPER_LANGUAGE": "audio",
    "WHISPER_VAD_FILTER": "audio",
    "WHISPER_DEVICE": "audio",
    "WHISPER_COMPUTE_TYPE": "audio",
    "CONTENT_MATCH_GUARD": "audio",
    "CONTENT_MATCH_MIN_OVERLAP": "audio",
    "SMIL_VALIDATION_THRESHOLD": "audio",
    "ALIGNMENT_SEGMENTED_MAPS": "audio",
    "SYNC_DELTA_ABS_SECONDS": "audio",
    "LOCATOR_ROUNDTRIP_TOLERANCE_SECONDS": "audio",
    "REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT": "audio",
    "SUGGESTIONS_AUTO_MATCH_READALONG": "audio",
    "BOOKORBIT_SHELF_WATCH_READALONG": "audio",
    "OLLAMA_ALIGN_FALLBACK": "audio",
    "OLLAMA_ALIGN_SIM_THRESHOLD": "audio",
    "OLLAMA_ALIGN_ANCHOR_RESCUE": "audio",
    "OLLAMA_ALIGN_MAX_WINDOWS": "audio",
    "OLLAMA_ALIGN_CONTENT_GUARD": "audio",
    "OLLAMA_ALIGN_CONTENT_MIN_SIM": "audio",
    "AUDIOBOOKS_DIR": "audio",
    "ALIGNMENT_WORKER_TOKEN": "audio",
    "ALIGNMENT_LOCAL_WORKER": "audio",
    "EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK": "audio",
    "ABS_AUDIO_BOOKMARK_TO_EBOOK": "audio",
    "BOOKLORE_AUDIO_BOOKMARK_TO_EBOOK": "audio",
    "BOOKORBIT_AUDIO_BOOKMARK_TO_EBOOK": "audio",
    "BOOKORBIT_PAIR_ABS_COPY": "audio",
    "ABS_READING_CHECKPOINTS": "abs",
    "STORYTELLER_LISTENING_SESSIONS": "storyteller",
    "STORYTELLER_LIBRARY_DIR": "storyteller",
    "STORYTELLER_ASSETS_DIR": "storyteller",
    "STORYTELLER_RECOVERY_MAX_WAIT_MINUTES": "storyteller",
    "STORYTELLER_RECOVERY_POLL_INTERVAL_MINUTES": "storyteller",
    "HARDCOVER_ANNOTATION_SYNC": "hardcover",
    "KINDLE_POLL_SECONDS": "kindle",
    "KINDLE_POLL_WAIT_FOR_SETTLE": "kindle",
    "KOSYNC_PUT_DEBOUNCE_SECONDS": "kosync",
    "KOSYNC_HASH_RECONCILE_ENABLED": "kosync",
    "KOSYNC_HASH_RECONCILE_MINUTES": "kosync",
    "KOSYNC_BOOKORBIT_DISCOVERY_LIMIT": "bookorbit",
    "KOREADER_ANNOTATION_SYNC": "kosync",
    "KOREADER_STATUS_SYNC_ENABLED": "kosync",
    "KOREADER_SYNC_READ_HISTORY": "kosync",
    "KOREADER_NATIVE_BOOKMARK_SYNC": "kosync",
    "KOSYNC_FURTHEST_WINS": "kosync",
    "GRIMMORY_READING_SESSIONS": "booklore",
    "BOOKORBIT_READING_SESSIONS": "bookorbit",
}

ADVANCED_SETTINGS: frozenset[str] = frozenset({
    "CTC_MODEL", "CTC_QUARTZNET_MODEL_PATH", "CTC_DEVICE",
    "AUDIO_SPLIT_DURATION_MINUTES", "TRANSCRIPT_MIN_COVERAGE",
    "WHISPER_CPP_TIMEOUT", "WHISPER_CPP_CHUNK_MINUTES",
    "WHISPER_DEVICE", "WHISPER_COMPUTE_TYPE",
    "CONTENT_MATCH_MIN_OVERLAP", "SMIL_VALIDATION_THRESHOLD",
    "ALIGNMENT_SEGMENTED_MAPS",
    "KOSYNC_PUT_DEBOUNCE_SECONDS", "KINDLE_POLL_SECONDS",
    "KOSYNC_HASH_RECONCILE_MINUTES", "KOSYNC_BOOKORBIT_DISCOVERY_LIMIT",
    "SYNC_COMPLETION_THRESHOLD", "SYNC_ROLLBACK_VETO_SECONDS",
    "KOREADER_SESSION_GAP_MINUTES", "READING_SESSION_MERGE_MINUTES",
    "SYNC_DELTA_ABS_SECONDS", "SYNC_DELTA_KOSYNC_PERCENT",
    "SYNC_DELTA_BETWEEN_CLIENTS_PERCENT", "FUZZY_MATCH_THRESHOLD",
    "LOCATOR_ROUNDTRIP_TOLERANCE_SECONDS",
    "LLM_NUM_CTX", "OLLAMA_KEEP_ALIVE", "OLLAMA_RERANK_BAND_MIN",
    "OLLAMA_SUGGEST_AUTOKEEP_SCORE", "OLLAMA_JUDGE_MARGIN",
    "OLLAMA_JUDGE_CONFIDENCE_MIN", "OLLAMA_ALIGN_SIM_THRESHOLD",
    "OLLAMA_ALIGN_MAX_WINDOWS", "OLLAMA_ALIGN_CONTENT_MIN_SIM",
    "STORYTELLER_RECOVERY_MAX_WAIT_MINUTES",
    "STORYTELLER_RECOVERY_POLL_INTERVAL_MINUTES",
    "DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES", "JOB_MAX_RETRIES",
    "JOB_RETRY_DELAY_MINS", "DIAGNOSTICS_MAX_PAYLOAD_BYTES",
})

_TRUTHY = frozenset({"true", "1", "yes", "on"})
_FALSEY = frozenset({"false", "0", "no", "off"})


class FieldContext(TypedDict):
    hidden: bool
    advanced: bool


def _differs(value: str, default: str) -> bool:
    # Only boolean defaults admit equivalent spellings. Do not normalize paths,
    # secrets or other text: an explicit nondefault value must remain visible.
    if default in ("true", "false"):
        normalized = value.lower()
        if normalized in _TRUTHY:
            return default != "true"
        if normalized in _FALSEY:
            return default != "false"
    return value != default


def setting_context(
    values: Mapping[str, str],
    services: Sequence[ServiceVisibility],
    has_audio_books: bool,
    *,
    reader: bool = False,
    validation_error: bool = False,
    inherited_values: Mapping[str, str] | None = None,
) -> dict[str, FieldContext]:
    """Return effective hiding flags, never values or credentials.

    A reader's absent preference is not a choice; explicit preference overrides
    remain visible even when they happen to agree with the server default.
    On validation failure show all contextual/advanced rows for correction.
    """
    if validation_error:
        return {}
    used = {row["key"] for row in services if row["location"] == "sidebar"}
    if has_audio_books or used.intersection({"abs", "storyteller"}):
        used.add("audio")
    reader_fields = {key: kind for _, fields in PER_USER_FIELD_GROUPS
                     for key, _, kind in fields}
    result: dict[str, FieldContext] = {}
    for key in sorted(SETTING_REQUIRES.keys() | ADVANCED_SETTINGS):
        if reader and key not in reader_fields:
            continue
        default = DEFAULT_CONFIG.get(key, "")
        value = values.get(key, default)
        if reader and (key not in values or value in (None, "")):
            inherited = (inherited_values or {}).get(key, default)
            changed = bool(inherited) and _differs(inherited, default)
        elif reader and reader_fields[key] == "pref":
            changed = bool(value)
        else:
            changed = _differs(value, default)
        result[key] = {
            "hidden": not changed and key in SETTING_REQUIRES and SETTING_REQUIRES[key] not in used,
            "advanced": not changed and key in ADVANCED_SETTINGS,
        }
    return result
