"""Hub ``source_device`` values of highlights generated from audiobook bookmarks."""

BOOKORBIT_AUDIO_SOURCE = "bookorbit-audio"
ABS_AUDIO_SOURCE = "abs-audio"
GRIMMORY_AUDIO_SOURCE = "grimmory-audio"
# Generated rows are never exported as quotes and never translated back into bookmarks.
AUDIO_BOOKMARK_SOURCES = frozenset({BOOKORBIT_AUDIO_SOURCE, ABS_AUDIO_SOURCE, GRIMMORY_AUDIO_SOURCE})
# Title prefix of an audio bookmark made from an ebook highlight; forward scans never import these.
HIGHLIGHT_BOOKMARK_MARKER = "📖 "
# Note prefix of a highlight made from an audio bookmark; reverse export never sends these back.
AUDIO_NOTE_MARKER = "🎧 "
