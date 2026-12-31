"""Follow Mode's server side: who gets to see which playback, and that none of it becomes progress."""
import threading
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.services import live_follow, write_tracker
from src.services.follow_timeline import FollowSentence, FollowTimeline
from src.services.live_follow import LiveFollowService
from src.utils.user_context import get_current_user_id

BOOK = SimpleNamespace(abs_id="book-1", audio_source="BookOrbit")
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
        self.reads = 0
        self.read_as = set()

    def is_configured(self):
        return self.configured

    def supports_book(self, book):
        return book.audio_source != "Other"

    def _audio_item_id(self, book):
        return self.item_id or book.abs_id

    def get_service_state(self, book, prev_state):
        self.reads += 1
        self.read_as.add(get_current_user_id())
        if self.position is None:
            return None
        steps = int((CLOCK.time() - self.began) / self.every) if self.rate else 0
        return SimpleNamespace(current={
            "pct": 0.5, "ts": self.position + steps * self.every * self.rate,
            "service_updated_at": self.began + steps * self.every,
        })


class Registry:
    def __init__(self, players):
        self.players = players
        self.credentials = {user: {"KEY": "1"} for user in players}
        self.built = []

    def get_clients(self, user_id):
        return SimpleNamespace(credentials=self.credentials[user_id])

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


def _until(service, user_id, wanted, seconds=5):
    """Long-poll the way the plugin does until an answer satisfies ``wanted``."""
    version, deadline = None, time.time() + seconds
    while time.time() < deadline:
        status, body = service.follow(BOOK, user_id, "b.epub", version=version, hold=1)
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
    service._registry.credentials[1] = {"KEY": "2"}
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
    write_tracker.record_write("BookOrbitAudio", BOOK.abs_id, 0.5, user_id=1)
    player.position, player.began = 1010.0, CLOCK.time()
    body = _until(service, 1, lambda b: b["position"] == 1010.0)
    assert body["status"] == "paused"


def test_a_sync_write_to_the_audiobookshelf_copy_is_not_taken_for_playing(make):
    player = Player(1000.0)
    player.item_id = "abs-copy"
    service = make({1: {"ABS": player}})
    _until(service, 1, lambda b: b["position"] == 1000.0)
    write_tracker.record_write("ABS", "abs-copy", 0.5, user_id=1)
    player.position, player.began = 1010.0, CLOCK.time()
    assert _until(service, 1, lambda b: b["position"] == 1010.0)["status"] == "paused"


def test_a_running_follow_notices_that_the_book_was_linked_to_other_audio(make):
    player = Player(1000.0)
    service = make({1: {"BookOrbitAudio": player}})
    assert service.follow(BOOK, 1, "b.epub")[0] == 200
    relinked = SimpleNamespace(abs_id=BOOK.abs_id, audio_source="Other")
    assert service.follow(relinked, 1, "b.epub") == (409, {"status": "unsupported", "reason": "no_player"})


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
