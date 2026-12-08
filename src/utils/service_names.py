"""Display names for the reader services a book's progress lives in."""

# State client keys (lowercase) and source names (as stored on books) -> the name readers see.
SERVICE_DISPLAY_NAMES = {
    "abs": "Audiobookshelf", "absebook": "Audiobookshelf", "bookorbit": "BookOrbit",
    "bookorbitaudio": "BookOrbit", "booklore": "Grimmory", "bookloreaudio": "Grimmory",
    "kavita": "Kavita", "cwa": "Calibre-Web", "bookfusion": "BookFusion",
    "storyteller": "Storyteller", "kosync": "KOReader", "kindle": "Kindle",
    "BookOrbit": "BookOrbit", "BookLore": "Grimmory", "Booklore": "Grimmory", "Kavita": "Kavita", "CWA": "Calibre-Web",
    "ABS": "Audiobookshelf", "BookFusion": "BookFusion",
}

# State client keys whose position is an audio timestamp.
AUDIO_CLIENT_KEYS = frozenset({"abs", "bookorbitaudio", "bookloreaudio"})
