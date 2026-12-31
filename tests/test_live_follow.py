"""Follow Mode's server side: who gets to see which playback, and that none of it becomes progress."""
import threading
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.services import live_follow, write_tracker
from src.utils.user_context import reset_current_user_id, set_current_user_id
from src.services.follow_timeline import FollowSentence, FollowTimeline
from src.services.live_follow import LiveFollowService
from src.utils.user_context import get_current_user_id

BOOK = SimpleNamespace(abs_id="book-1", audio_source="BookOrbit", abs_ebook_item_id=None)
TIMELINE = FollowTimeline([
    FollowSentence(float(t), t + 4.5, f"/body/p[{t}]/text().0", f"/body/p[{t}]/text().9", 9) for t in range(0, 20000, 5)
])


class Clock:
    """The service's ``time`` module, running 25 times as fast as the test."""

    SPEED = 25
    _began = time.time()

    def time(self):
        return self._began + (time.time() - self._began) * self.SPEED

    def monotonic(self):
        return time.monotonic() * self.SPEED

    def sleep(self, seconds):
        time.sleep(seconds / self.SPEED)


class FastCondition(threading.Condition):
    def wait(self, timeout=None):
        return super().wait(timeout / Clock.SPEED)


CLOCK = Clock()


class Player:
    """One user's audio service. Any call but a read fails the test."""

    def __init__(self, position=0.0, rate=0.0, every=5.0):
        self.position, self.rate, self.every = position, rate, every
        self.began = CLOCK.time()
        self.configured = True
        self.item_id = None
        self.stamped = True
        self.marker = None
        self.reads = 0
        self.read_as = set()

    def is_configured(self):
        return self.configured

    def supports_book(self, book):
        return book.audio_source != "Other"

    def _audio_item_id(self, book):
        return self.item_id or book.abs_id

    resolve_bookorbit_book_id = _audio_item_id

    def get_service_state(self, book, prev_state):
        self.reads += 1
        self.read_as.add(get_current_user_id())
        if self.position is None:
            return None
        steps = int((CLOCK.time() - self.began) / self.every) if self.rate else 0
        return SimpleNamespace(current={
            "pct": 0.5, "ts": self.position + steps * self.every * self.rate,
            "service_updated_at": self.began + steps * self.every if self.stamped else None,
            "_position_marker": self.marker,
        })


class Registry:
    def __init__(self, players):
        self.players = players
        self.credentials = {user: {"BOOKORBIT_USER": "1"} for user in players}
        self.built = []

    def get_clients(self, user_id):
        return SimpleNamespace(credentials=self.credentials[user_id], sync_clients=self.players[user_id])

    def new_clients(self, user_id):
        self.built.append(user_id)
        return SimpleNamespace(credentials=self.credentials[user_id], sync_clients=self.players[user_id])


class Database:
    """Only what Follow Mode may ask for: an unexpected read or any write raises."""

    def __init__(self, method="ctc"):
        self.meta = {"last_updated": datetime(2026, 1, 1), "align_method": method, "quality_score": 1.0}

    def get_alignment_meta(self, abs_id):
        return self.meta


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(live_follow, "time", CLOCK)
    monkeypatch.setattr(live_follow, "threading", SimpleNamespace(
        Thread=threading.Thread, Lock=threading.Lock, Condition=FastCondition))
    monkeypatch.setattr(write_tracker, "time", CLOCK)
    epub = tmp_path / "b.epub"
    epub.write_bytes(b"one")
    services = []

    def build(players, database=None, timeline=TIMELINE):
        parser = SimpleNamespace(resolve_book_path=lambda name: epub if name == "b.epub" else tmp_path / "gone")
        service = LiveFollowService(database or Database(), None, parser, Registry(players))
        service.epub = epub
        patcher = patch.object(live_follow, "build_timeline", return_value=timeline)
        service.build = patcher.start()
        services.append((service, patcher))
        return service

    yield build
    for service, patcher in services:
        for follow in list(service._follows.values()):
            follow.wanted_until = 0.0
        patcher.stop()
    _no_threads_left()


def _threads():
    return [t for t in threading.enumerate() if t.name == "live-follow"]


def _no_threads_left():
    deadline = time.time() + 5
    while _threads() and time.time() < deadline:
        time.sleep(0.02)
    assert _threads() == []


def _until(service, user_id, wanted, seconds=5, book=BOOK):
    """Long-poll the way the plugin does until an answer satisfies ``wanted``."""
    version, deadline = None, time.time() + seconds
    while time.time() < deadline:
        status, body = service.follow(book, user_id, "b.epub", version=version, hold=1)
        assert status == 200, body
        if wanted(body):
            return body
        version = body["version"]
    raise AssertionError(f"never happened; last answer {body['status']} at {body['position']}")


def test_a_playing_book_is_answered_with_position_speed_and_sentences(make):
    service = make({1: {"BookOrbitAudio": Player(1000.0, rate=1.5)}})
    body = _until(service, 1, lambda b: b["status"] == "playing" and abs(b["rate"] - 1.5) < 0.05)
    assert body["source"] == "BookOrbit"
    starts = [sentence[0] for sentence in body["sentences"]]
    assert starts[0] <= body["position"] - 15 and starts[-1] >= body["position"] + 290
    assert starts == sorted(starts) and len(starts) <= 66


def test_two_users_on_the_same_book_each_see_their_own_playback(make):
    first, second = Player(1000.0, rate=1.0), Player(9000.0, rate=2.0)
    service = make({1: {"BookOrbitAudio": first}, 2: {"ABS": second}})
    one = _until(service, 1, lambda b: b["status"] == "playing")
    two = _until(service, 2, lambda b: b["status"] == "playing" and b["rate"] > 1.5)
    assert 1000 <= one["position"] < 2000 and one["source"] == "BookOrbit"
    assert 9000 <= two["position"] < 10000 and two["source"] == "Audiobookshelf"
    assert first.read_as == {1} and second.read_as == {2}


def test_an_unchanged_course_is_held_and_a_pause_answers_at_once(make):
    player = Player(1000.0, rate=1.0)
    service = make({1: {"BookOrbitAudio": player}})
    _until(service, 1, lambda b: b["status"] == "playing")
    # Let the speed settle first: each correction is an answer of its own.
    time.sleep(1.5)
    version = service.follow(BOOK, 1, "b.epub")[1]["version"]
    began = time.monotonic()
    body = service.follow(BOOK, 1, "b.epub", version=version, hold=0.8 * Clock.SPEED)[1]
    assert body["version"] == version and time.monotonic() - began >= 0.7
    threading.Timer(0.1, lambda: vars(player).update(position=2000.0, rate=0.0, began=CLOCK.time())).start()
    began = time.monotonic()
    assert service.follow(BOOK, 1, "b.epub", version=version, hold=25)[1]["version"] != version
    assert time.monotonic() - began < 0.9
    assert _until(service, 1, lambda b: b["status"] != "playing")["position"] == 2000.0


def test_two_readers_of_one_user_share_the_look_and_both_are_told(make):
    player = Player(1000.0, rate=1.0)
    service = make({1: {"BookOrbitAudio": player}})
    answers = []
    readers = [threading.Thread(target=lambda: answers.append(_until(service, 1, lambda b: b["status"] == "playing")))
               for _ in range(2)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join()
    assert len(answers) == 2 and len(_threads()) == 1


def test_the_player_that_is_running_wins_over_one_with_an_old_position(make):
    service = make({1: {"ABS": Player(5000.0), "BookOrbitAudio": Player(1000.0, rate=1.0)}})
    assert _until(service, 1, lambda b: b["status"] == "playing")["source"] == "BookOrbit"


def test_looking_stops_soon_after_the_last_request(make, monkeypatch):
    monkeypatch.setattr(live_follow, "_MAX_HOLD_SECONDS", 1.0)
    monkeypatch.setattr(live_follow, "_LINGER_SECONDS", 1.0)
    player = Player(1000.0, rate=1.0)
    service = make({1: {"BookOrbitAudio": player}})
    for _ in range(5):
        assert service.follow(BOOK, 1, "b.epub")[0] == 200
        _no_threads_left()
        assert service._follows == {}
    reads = player.reads
    time.sleep(0.2)
    assert player.reads == reads


def test_changed_credentials_replace_the_clients_of_a_running_follow(make):
    old, new = Player(1000.0), Player(7000.0)
    service = make({1: {"BookOrbitAudio": old}})
    _until(service, 1, lambda b: b["position"] == 1000.0)
    service._registry.credentials[1] = {"BOOKORBIT_USER": "2"}
    service._registry.players[1] = {"BookOrbitAudio": new}
    assert _until(service, 1, lambda b: b["position"] == 7000.0)
    assert service._registry.built == [1, 1]


def test_a_service_that_is_switched_off_or_not_a_supported_player_is_not_read(make):
    off, grimmory, ebook = Player(1.0), Player(1.0), Player(1.0)
    off.configured = False
    service = make({1: {"BookOrbitAudio": off, "BookLoreAudio": grimmory, "KoSync": ebook}})
    assert service.follow(BOOK, 1, "b.epub") == (409, {"status": "unsupported", "reason": "no_player"})
    assert off.reads == grimmory.reads == ebook.reads == 0 and _threads() == []


def test_a_failing_service_waits_and_recovers(make):
    player = Player(None)
    service = make({1: {"BookOrbitAudio": player}})
    body = service.follow(BOOK, 1, "b.epub")[1]
    assert (body["status"], body["position"], body["sentences"]) == ("waiting", None, [])
    player.position = 1000.0
    assert _until(service, 1, lambda b: b["position"] == 1000.0)


@pytest.mark.parametrize("meta, epub, reason", [
    (None, "b.epub", "not_matched_yet"),
    ({"last_updated": None, "align_method": "linear"}, "b.epub", "coarse_alignment"),
    ({"last_updated": None, "align_method": "storyteller_linear"}, "b.epub", "coarse_alignment"),
    ({"last_updated": None, "align_method": "ctc"}, None, "no_ebook"),
    ({"last_updated": None, "align_method": "ctc"}, "gone.epub", "no_ebook"),
])
def test_a_book_that_cannot_be_followed_says_why(make, meta, epub, reason):
    database = Database()
    database.meta = meta
    service = make({1: {"BookOrbitAudio": Player(1000.0)}}, database)
    assert service.follow(BOOK, 1, epub) == (409, {"status": "unsupported", "reason": reason})
    assert _threads() == []


@pytest.mark.parametrize("timeline, reason", [(None, "different_ebook"), (FollowTimeline([]), "coarse_alignment")])
def test_a_map_without_usable_sentences_is_refused(make, timeline, reason):
    service = make({1: {"BookOrbitAudio": Player(1000.0)}}, timeline=timeline)
    assert service.follow(BOOK, 1, "b.epub") == (409, {"status": "unsupported", "reason": reason})


def test_a_new_alignment_or_epub_rebuilds_the_timeline_and_nothing_else_does(make):
    service = make({1: {"BookOrbitAudio": Player(1000.0)}})
    for _ in range(3):
        service.follow(BOOK, 1, "b.epub")
    assert service.build.call_count == 1
    service._db.meta["last_updated"] = datetime(2026, 2, 2)
    service.follow(BOOK, 1, "b.epub")
    assert service.build.call_count == 2
    service.epub.write_bytes(b"another file")
    service.follow(BOOK, 1, "b.epub")
    assert service.build.call_count == 3


def test_only_so_many_books_are_followed_at_once(make, monkeypatch):
    monkeypatch.setattr(live_follow, "_MAX_FOLLOWS", 1)
    service = make({1: {"BookOrbitAudio": Player(1000.0)}, 2: {"BookOrbitAudio": Player(1000.0)}})
    assert service.follow(BOOK, 1, "b.epub")[0] == 200
    assert service.follow(BOOK, 2, "b.epub") == (503, {"status": "busy"})


def test_a_restart_forgets_playback_and_answers_an_old_version_at_once(make):
    service = make({1: {"BookOrbitAudio": Player(1000.0, rate=1.0)}})
    old = _until(service, 1, lambda b: b["status"] == "playing")
    time.sleep(0.01)
    restarted = make({1: {"BookOrbitAudio": Player(None)}})
    began = time.monotonic()
    body = restarted.follow(BOOK, 1, "b.epub", version=old["version"], hold=25)[1]
    assert time.monotonic() - began < 1
    assert (body["status"], body["position"]) == ("waiting", None)


def test_our_own_write_is_not_taken_for_playing(make):
    player = Player(1000.0)
    service = make({1: {"BookOrbitAudio": player}})
    _until(service, 1, lambda b: b["position"] == 1000.0)
    time.sleep(0.2)  # long enough for the next position to look like playing
    write_tracker.record_write("BookOrbitAudio", BOOK.abs_id, 0.5, user_id=1)
    player.position, player.began = 1005.0, CLOCK.time()
    body = _until(service, 1, lambda b: b["position"] >= 1005.0)
    assert body["status"] == "waiting"


@pytest.mark.parametrize("held, written_pct, status", [
    ("ours", 0.51, "waiting"),  # BookBridge counts another length for the book than the service
    ("the listener's", 0.5, "playing"),  # heard right after our write, a few seconds on from it
])
def test_the_services_own_mark_says_whose_position_it_holds(make, held, written_pct, status):
    player = Player(1000.0)
    service = make({1: {"BookOrbitAudio": player}})
    _until(service, 1, lambda b: b["position"] == 1000.0)
    time.sleep(0.2)  # long enough for the next position to look like playing
    write_tracker.record_write("BookOrbitAudio", BOOK.abs_id, written_pct, user_id=1, marker="ours")
    vars(player).update(position=1005.0, began=CLOCK.time(), marker=held)
    assert _until(service, 1, lambda b: b["position"] >= 1005.0)["status"] == status


def test_a_sync_write_to_the_audiobookshelf_copy_is_not_taken_for_playing(make):
    player = Player(1000.0)
    player.item_id = "abs-copy"
    service = make({1: {"ABS": player}})
    _until(service, 1, lambda b: b["position"] == 1000.0)
    time.sleep(0.2)  # long enough for the next position to look like playing
    write_tracker.record_write("ABS", "abs-copy", 0.5, user_id=1)
    player.position, player.began = 1005.0, CLOCK.time()
    assert _until(service, 1, lambda b: b["position"] >= 1005.0)["status"] == "waiting"


def test_a_running_follow_notices_that_the_book_was_linked_to_other_audio(make):
    player = Player(1000.0)
    service = make({1: {"BookOrbitAudio": player}})
    assert service.follow(BOOK, 1, "b.epub")[0] == 200
    relinked = SimpleNamespace(abs_id=BOOK.abs_id, audio_source="Other")
    assert service.follow(relinked, 1, "b.epub") == (409, {"status": "unsupported", "reason": "no_player"})


def test_the_first_answer_after_linking_other_audio_says_nothing_of_the_old_one(make):
    player = Player(1000.0, rate=1.0)
    player._audio_item_id = player.resolve_bookorbit_book_id = lambda book: book.recording
    book = SimpleNamespace(abs_id=BOOK.abs_id, audio_source="BookOrbit", recording=1)
    service = make({1: {"BookOrbitAudio": player}})
    _until(service, 1, lambda b: b["status"] == "playing", book=book)
    follow, = service._follows.values()
    follow.look = lambda: None  # the next look has not come yet
    time.sleep(0.1)
    relinked = SimpleNamespace(abs_id=BOOK.abs_id, audio_source="BookOrbit", recording=2)
    body = service.follow(relinked, 1, "b.epub")[1]
    assert (body["status"], body["position"], body["sentences"]) == ("waiting", None, [])


def test_an_answer_about_the_old_audio_that_arrives_after_linking_other_audio_is_dropped():
    player = Player(1000.0)
    player.resolve_bookorbit_book_id = lambda book: book.recording
    old, new = (SimpleNamespace(abs_id="book-1", audio_source="BookOrbit", recording=n) for n in (1, 2))
    follow = live_follow._Follow(old, 1, SimpleNamespace(credentials={}, sync_clients={"BookOrbitAudio": player}))

    def read(book, prev_state):
        follow.book = new
        follow.forget_replaced(new, follow.clients)
        return Player.get_service_state(player, book, prev_state)

    player.get_service_state = read
    follow.look()
    assert follow.trackers == {}


def test_an_install_without_accounts_can_follow(make):
    service = make({None: {"BookOrbitAudio": Player(1000.0, rate=1.0)}})
    service._registry.credentials[None] = None
    assert _until(service, None, lambda b: b["status"] == "playing")


def test_a_rewind_to_the_very_start_is_followed(make):
    player = Player(1000.0, rate=1.0)
    service = make({1: {"BookOrbitAudio": player}})
    _until(service, 1, lambda b: b["status"] == "playing")
    vars(player).update(position=0.0, rate=0.0, began=CLOCK.time())
    assert _until(service, 1, lambda b: b["position"] < 500)["position"] < 60
    vars(player).update(rate=1.0, began=CLOCK.time())
    assert _until(service, 1, lambda b: b["status"] == "playing" and b["position"] > 5)["position"] < 60


def test_a_book_nobody_started_has_no_position(make):
    player = Player(0.0)
    player.stamped = False
    service = make({1: {"BookOrbitAudio": player}})
    service.follow(BOOK, 1, "b.epub")
    time.sleep(0.2)
    body = service.follow(BOOK, 1, "b.epub")[1]
    assert player.reads and (body["status"], body["position"]) == ("waiting", None)


@pytest.mark.parametrize("change", ["switched off", "other audio", "other account"])
def test_playback_from_a_source_that_was_replaced_is_forgotten(make, change):
    old, new = Player(1000.0, rate=1.0), Player(5000.0 if change == "switched off" else None)
    service = make({1: {"BookOrbitAudio": old, "ABS": new}})
    assert _until(service, 1, lambda b: b["status"] == "playing")["source"] == "BookOrbit"
    if change == "switched off":
        old.configured = False
        enough = new.reads + 2
        while new.reads < enough:
            time.sleep(0.005)
        assert service.follow(BOOK, 1, "b.epub")[1]["position"] == 5000.0, "still at the old source"
    elif change == "other audio":
        vars(old).update(position=5000.0, rate=0.0, began=CLOCK.time(), item_id="another recording")
    else:
        service._registry.credentials[1] = {"BOOKORBIT_USER": "2"}
        service._registry.players[1] = {"BookOrbitAudio": Player(5000.0)}
    body = _until(service, 1, lambda b: (b["position"] or 0) > 4000)
    assert (body["status"], body["position"]) == ("waiting", 5000.0), "the old playback vouched for the new position"
    assert body["source"] == ("Audiobookshelf" if change == "switched off" else "BookOrbit")

    service._registry.credentials[1] = {"BOOKORBIT_USER": "3"}
    service._registry.players[1] = {"BookOrbitAudio": Player(None)}
    assert _until(service, 1, lambda b: b["position"] is None)["source"] is None


def test_a_login_to_another_service_does_not_interrupt(make):
    """Goodreads hands out new cookies by itself."""
    player = Player(1000.0, rate=1.0)
    service = make({1: {"BookOrbitAudio": player}})
    _until(service, 1, lambda b: b["status"] == "playing")
    service._registry.credentials[1] = {"BOOKORBIT_USER": "1", "GOODREADS_SESSION_COOKIE": "new"}
    assert service.follow(BOOK, 1, "b.epub")[1]["status"] == "playing"
    assert service._registry.built == [1, 1]


def test_a_look_is_about_one_book_though_it_is_linked_to_other_audio_meanwhile():
    player, read = Player(1000.0), []
    follow = live_follow._Follow(BOOK, 1, SimpleNamespace(credentials={}, sync_clients={"BookOrbitAudio": player}))

    def resolve(book):
        follow.book = SimpleNamespace(abs_id="book-1", audio_source="BookOrbit")
        return book.abs_id

    player.resolve_bookorbit_book_id = resolve
    player.get_service_state = lambda book, prev_state: read.append(book)
    follow.look()
    assert read == [BOOK] and read[0] is BOOK


def test_an_answer_that_arrives_after_the_login_changed_is_dropped(make):
    old, new = Player(1000.0, rate=1.0), Player(None)
    service = make({1: {"BookOrbitAudio": old}})
    _until(service, 1, lambda b: b["status"] == "playing")
    follow, = service._follows.values()

    def read(book, prev_state):
        service._registry.credentials[1] = {"BOOKORBIT_USER": "2"}
        service._registry.players[1] = {"BookOrbitAudio": new}
        follow.use(service._registry.new_clients(1))
        return Player.get_service_state(old, book, prev_state)

    old.get_service_state = read
    while not new.reads:
        time.sleep(0.005)
    assert service.follow(BOOK, 1, "b.epub")[1]["position"] is None


def test_books_being_followed_keep_their_timelines(make, monkeypatch):
    monkeypatch.setattr(live_follow, "_TIMELINES_KEPT", 1)
    service = make({1: {"BookOrbitAudio": Player(1000.0)}})
    books = [SimpleNamespace(abs_id=f"book-{n}", audio_source="BookOrbit") for n in range(4)]
    for book in books:
        service.follow(book, 1, "b.epub")
    built = service.build.call_count
    for book in books + books:
        service.follow(book, 1, "b.epub")
    assert service.build.call_count <= built + 1


def test_following_reads_through_clients_of_its_own():
    """A shared BookOrbit client would send the revision Follow Mode read with the sync cycle's next
    write, and BookOrbit would let that write replace a position the listener reached meanwhile."""
    from src.services.user_client_registry import UserClientRegistry
    database = SimpleNamespace(get_user_credentials=lambda uid: {}, get_user=lambda uid: SimpleNamespace(role="admin"))
    with patch("src.services.user_client_registry.global_fallback_allowed", return_value=True):
        registry = UserClientRegistry(database, None, None)
        shared, own = registry.get_clients(1), registry.new_clients(1)
        assert registry.get_clients(1) is shared
    assert own.credentials == shared.credentials
    assert own.sync_clients["BookOrbitAudio"].client is not shared.sync_clients["BookOrbitAudio"].client
    assert own.sync_clients["ABS"].abs_client is not shared.sync_clients["ABS"].abs_client


def _sessions(*devices):
    return {"sessions": [{"deviceInfo": {"clientName": name, "manufacturer": maker}} for name, maker in devices]}


@pytest.mark.parametrize("devices, marks", [
    ([("BookBridge", "BookBridge"), ("Absorb (ebook)", "Apple"), ("Absorb", "Apple"), ("Abs Web", None)], 5.0),
    # just_audio on Android is asked once a second, so its reports lie up to a second past the mark.
    ([("Absorb", "samsung"), ("Absorb", "Apple")], None),
    ([("Abs Web", None), ("Absorb", "Apple")], None),
    ([], None),
])
def test_only_the_player_heard_last_decides_about_the_marks(devices, marks):
    client = SimpleNamespace(abs_client=SimpleNamespace(
        get_item_listening_sessions=lambda item_id, items_per_page: _sessions(*devices)))
    assert live_follow._Follow._report_marks("ABS", client, "item") == marks


def test_a_chapter_of_the_book_is_answered_with_its_sentences_and_the_audio_chapters(make):
    """For "Audiobook time here": the reader finds the sentence, and says where it is by chapter."""
    timeline = FollowTimeline([
        FollowSentence(10.0, 12.0, "/body/DocFragment[2]/body/p/text().0", "/body/DocFragment[2]/body/p/text().9", 9),
        FollowSentence(12.0, 15.0, "/body/DocFragment[2]/body/p[2]/text().0", "/body/DocFragment[2]/body/p[2]/text().7", 7),
        FollowSentence(700.0, 702.0, "/body/DocFragment[20]/body/p/text().0", "/body/DocFragment[20]/body/p/text().5", 5),
    ])
    player = Player(1000.0)
    asked = []
    details = {"media": {"chapters": [{"start": 0, "end": 600.5, "title": "One"}, {"start": 600.5, "end": 900, "title": None}]}}
    player.abs_client = SimpleNamespace(get_item_details=lambda item_id: asked.append(item_id) or details)
    service = make({1: {"ABS": player}}, timeline=timeline)

    status, body = service.sentences(BOOK, 1, "b.epub", 2)

    assert status == 200
    assert body["sentences"] == [
        [10.0, 12.0, "/body/DocFragment[2]/body/p/text().0", "/body/DocFragment[2]/body/p/text().9"],
        [12.0, 15.0, "/body/DocFragment[2]/body/p[2]/text().0", "/body/DocFragment[2]/body/p[2]/text().7"],
    ]
    assert body["chapters"] == [[0.0, 600.5, "One"], [600.5, 900.0, ""]]
    assert service.sentences(BOOK, 1, "b.epub", 20)[1]["sentences"][0][0] == 700.0
    assert service.sentences(BOOK, 1, "b.epub", 3)[1]["sentences"] == []
    assert set(asked) == {BOOK.abs_id}
    assert service._follows == {} and player.reads == 0


def test_the_chapters_are_only_ever_the_ones_the_readers_present_login_may_see(make):
    """Two users with one book, one of them without access to it in Audiobookshelf; then a new login."""
    allowed, denied = Player(1000.0), Player(1000.0)
    details = {"media": {"chapters": [{"start": 0, "end": 600, "title": "One"}]}}
    allowed.abs_client = SimpleNamespace(get_item_details=lambda item_id: details,
                                         get_item_listening_sessions=lambda item_id, items_per_page: None)
    denied.abs_client = SimpleNamespace(get_item_details=lambda item_id: None)
    service = make({1: {"ABS": allowed}, 2: {"ABS": denied}})
    service.follow(BOOK, 1, "b.epub")
    assert service.sentences(BOOK, 1, "b.epub", 1)[1]["chapters"] == [[0.0, 600.0, "One"]]
    assert service.sentences(BOOK, 2, "b.epub", 1)[1]["chapters"] == []
    service._registry.credentials[1] = {"ABS_KEY": "other"}
    service._registry.players[1] = {"ABS": denied}
    assert service.sentences(BOOK, 1, "b.epub", 1)[1]["chapters"] == []


def test_sentences_of_a_book_that_cannot_be_followed_are_refused_and_a_player_without_chapters_gives_none(make):
    assert make({1: {"BookOrbitAudio": Player(5.0)}}, Database("linear")).sentences(BOOK, 1, "b.epub", 1) == (
        409, {"status": "unsupported", "reason": "coarse_alignment"})
    assert make({1: {"BookOrbitAudio": Player(5.0)}}).sentences(BOOK, 1, "b.epub", 1)[1]["chapters"] == []


def test_absorb_is_known_by_name_and_the_last_speed_is_kept_for_the_next_follow(make):
    player = Player(1000.0, rate=2.0)
    sessions = _sessions(("BookBridge", "BookBridge"), ("Absorb", "Apple"))
    asked = []
    player.abs_client = SimpleNamespace(
        get_item_listening_sessions=lambda item_id, items_per_page=100: asked.append(item_id) or sessions)
    service = make({1: {"ABS": player}})
    _until(service, 1, lambda b: b["status"] == "playing" and abs(b["rate"] - 2.0) < 0.05)
    follow = service._follows[(1, BOOK.abs_id)]
    assert follow.trackers["ABS"].marks == 5.0 and asked == [BOOK.abs_id]
    follow.wanted_until = 0.0
    _no_threads_left()

    # Nothing plays now, so nothing but the last time can tell the speed.
    vars(player).update(position=1000.0, rate=0.0)
    assert _until(service, 1, lambda b: b["position"] is not None)["rate"] == pytest.approx(2.0, abs=0.05)
    # Another recording, and later another login: other listening, so not that speed.
    player.item_id = "another recording"
    vars(player).update(position=3000.0)
    assert _until(service, 1, lambda b: b["position"] == 3000.0)["rate"] == 1.0
    player.item_id = None
    vars(player).update(position=1000.0)
    assert _until(service, 1, lambda b: b["position"] == 1000.0)["rate"] == pytest.approx(2.0, abs=0.05)
    service._registry.credentials[1] = {"ABS_KEY": "other"}
    service._registry.players[1] = {"ABS": Player(2000.0)}
    assert _until(service, 1, lambda b: b["position"] == 2000.0)["rate"] == 1.0


def _follow_of(player, **book):
    return live_follow._Follow(SimpleNamespace(**{**vars(BOOK), **book}), 1,
                               SimpleNamespace(credentials={"ABS_KEY": "1"}, sync_clients={"ABS": player}))


def _heard(player, position, ago=0.0):
    """What Audiobookshelf holds from now on: a report made ``ago`` seconds back."""
    state = SimpleNamespace(current={"pct": 0.5, "ts": position, "service_updated_at": time.time() - ago})
    player.get_service_state = lambda book, prev_state: state


def test_what_was_learned_of_one_listener_does_not_survive_an_answer_that_comes_after_a_new_login():
    """The old login's Absorb was read when the login changed. Its marks made the new listener's
    web player, stopped at a whole five seconds, read as playing."""
    old, new = Player(), Player()
    old.abs_client = SimpleNamespace(get_item_listening_sessions=lambda item_id, items_per_page: _sessions(("Absorb", "Apple")))
    new.abs_client = SimpleNamespace(get_item_listening_sessions=lambda item_id, items_per_page: _sessions(("Abs Web", None)))
    follow = _follow_of(old)
    _heard(old, 995.0)
    follow.look()
    assert follow.trackers["ABS"].marks == 5.0
    answer = old.get_service_state

    def read(book, prev_state):
        follow.use(SimpleNamespace(credentials={"ABS_KEY": "2"}, sync_clients={"ABS": new}))
        return answer(book, prev_state)

    old.get_service_state = read
    follow.look()
    assert follow.trackers == {} and follow._seen == {} and follow._marks == {}
    _heard(new, 1000.0)
    follow.look()
    assert follow.trackers["ABS"].marks is None
    assert follow.estimate(time.time()).state == "waiting"


def test_after_a_silence_the_player_is_asked_for_again():
    """The web player went quiet without a word, and the listener went on in Absorb."""
    player, device = Player(), ["Abs Web", None]
    player.abs_client = SimpleNamespace(get_item_listening_sessions=lambda item_id, items_per_page: _sessions(device))
    follow = _follow_of(player)
    for ago in (100, 90, 80):
        with patch.object(live_follow, "time", SimpleNamespace(time=lambda now=time.time() - ago: now)):
            _heard(player, 1100.0 - ago, ago)
            follow.look()
    assert follow.trackers["ABS"].state == "playing" and follow.trackers["ABS"].marks is None
    device[:] = ["Absorb", "Apple"]
    _heard(player, 1050.0)
    follow.look()
    assert follow.trackers["ABS"].marks == 5.0


@pytest.mark.parametrize("ebook_item, state", [(None, "playing"), ("the ebook's own item", "paused")])
def test_only_an_ebook_in_the_same_item_can_put_a_new_time_on_the_audio(ebook_item, state):
    player = Player()
    follow = _follow_of(player, abs_ebook_item_id=ebook_item)
    for ago in (30, 20, 10):
        with patch.object(live_follow, "time", SimpleNamespace(time=lambda now=time.time() - ago: now)):
            _heard(player, 1100.0 - ago, ago)
            follow.look()
    write_tracker.record_write("ABS_Ebook", BOOK.abs_id, user_id=1)
    _heard(player, 1090.0)
    follow.look()
    assert follow.estimate(time.time()).state == state


def test_saving_the_ebooks_place_in_audiobookshelf_is_not_taken_for_a_pause(make):
    """2026-12-31 14:36: a sync cycle wrote the ebook position into the record the audio position
    lives in. Same second of audio, new time on it: the reader stood still for 20 s."""
    player = Player(1000.0, rate=1.0, every=20.0)
    service = make({1: {"ABS": player}})
    _until(service, 1, lambda b: b["status"] == "playing")
    follow = service._follows[(1, BOOK.abs_id)]
    state = player.get_service_state(BOOK, None).current
    restamped = SimpleNamespace(current=dict(state, service_updated_at=CLOCK.time()))
    token = set_current_user_id(1)
    try:
        write_tracker.record_write("ABS_Ebook", BOOK.abs_id)
    finally:
        reset_current_user_id(token)
    with patch.object(player, "get_service_state", return_value=restamped):
        time.sleep(3 / Clock.SPEED)
        assert service.follow(BOOK, 1, "b.epub")[1]["status"] == "playing"
        assert follow._not_the_player["ABS"] == (state["ts"], restamped.current["service_updated_at"])
    # Without such a write, the same position at a new time is the player saying it stopped.
    with patch.object(live_follow, "get_recent_write", return_value=None):
        assert not follow._is_ebook_write("ABS", BOOK.abs_id, (state["ts"], CLOCK.time()))
