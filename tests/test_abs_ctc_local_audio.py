"""Regression for issue #455: ABS audio must be local before CTC runs."""

import logging
from pathlib import Path
from unittest.mock import MagicMock

from src.api.api_clients import ABSClient
from src.services.alignment_workers import AlignmentWorkerCoordinator
from src.services.audio_source_adapters import ABSAudioSourceAdapter, BookLoreAudioSourceAdapter
from src.sync_manager import SyncManager


def test_abs_ctc_preflight_downloads_and_reuses_all_tracks(tmp_path, monkeypatch):
    monkeypatch.setenv("CTC_ENABLED", "true")
    client = MagicMock()
    client.get_audio_files.return_value = [
        {"stream_url": "http://abs/track-1?token=secret", "ext": "mp3"},
        {"stream_url": "http://abs/track-2?token=secret", "ext": "m4b"},
    ]

    def download(_url, destination):
        Path(destination).write_bytes(b"audio" * 300)
        return True

    client.download_file.side_effect = download
    adapter = ABSAudioSourceAdapter(client, tmp_path)

    paths = SyncManager._ctc_local_audio_paths(None, adapter, "item-1", "abs-1")
    assert paths == [
        str(tmp_path / "audio_cache/abs-1/source_tracks/track_000.mp3"),
        str(tmp_path / "audio_cache/abs-1/source_tracks/track_001.m4b"),
    ]
    assert all(Path(path).read_bytes() == b"audio" * 300 for path in paths)
    assert client.download_file.call_count == 2

    assert SyncManager._ctc_local_audio_paths(None, adapter, "item-1", "abs-1") == paths
    assert client.download_file.call_count == 2


def test_abs_ctc_preflight_falls_back_to_stream_on_failed_download(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("CTC_ENABLED", "true")
    client = MagicMock()
    client.get_audio_files.return_value = [
        {"stream_url": "http://abs/track-1", "ext": "mp3"},
    ]
    client.download_file.return_value = False
    adapter = ABSAudioSourceAdapter(client, tmp_path)

    assert SyncManager._ctc_local_audio_paths(None, adapter, "item-1", "abs-1") is None
    assert "ABS track download failed for item_id=item-1 track_index=0" in caplog.text
    assert client.get_audio_files.return_value[0]["stream_url"] == "http://abs/track-1"
    assert not (tmp_path / "audio_cache/abs-1/source_tracks/track_000.mp3").exists()


def test_abs_audio_stays_remote_when_ctc_is_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("CTC_ENABLED", "false")
    client = MagicMock()
    client.get_audio_files.return_value = [{"stream_url": "http://abs/track", "ext": "mp3"}]
    files = ABSAudioSourceAdapter(client, tmp_path).get_audio_files("item-1", bridge_key="abs-1")
    assert files == [{"stream_url": "http://abs/track", "ext": "mp3"}]
    client.download_file.assert_not_called()


def test_abs_mounted_tracks_skip_download_in_track_order(tmp_path, monkeypatch):
    mount = tmp_path / "audiobooks"
    mount.mkdir()
    first = mount / "first.mp3"
    second = mount / "second.m4b"
    first.write_bytes(b"first track")
    second.write_bytes(b"second track")
    monkeypatch.setenv("ABS_SERVER", "http://abs")
    monkeypatch.setenv("ABS_KEY", "secret")
    monkeypatch.setenv("AUDIOBOOKS_DIR", str(mount))
    monkeypatch.setenv("CTC_ENABLED", "true")

    client = ABSClient()
    response = MagicMock(status_code=200)
    response.json.return_value = {"media": {"audioFiles": [
        {"ino": "2", "track": 2, "ext": "m4b", "metadata": {"path": str(second), "size": second.stat().st_size}},
        {"ino": "1", "track": 1, "ext": "mp3", "metadata": {"path": str(first), "size": str(first.stat().st_size)}},
    ]}}
    client.session.get = MagicMock(return_value=response)
    client.download_file = MagicMock()
    adapter = ABSAudioSourceAdapter(client, tmp_path)

    assert SyncManager._ctc_local_audio_paths(None, adapter, "item-1", "abs-1") == [str(first), str(second)]
    client.download_file.assert_not_called()
    assert not (tmp_path / "audio_cache/abs-1/source_tracks").exists()

    monkeypatch.setenv("CTC_ENABLED", "false")
    assert [entry["local_path"] for entry in adapter.get_audio_files("item-1")] == [str(first), str(second)]
    client.download_file.assert_not_called()


def test_abs_mounted_path_mismatch_or_escape_uses_stream_fallback(tmp_path, monkeypatch):
    mount = tmp_path / "audiobooks"
    mount.mkdir()
    short = mount / "short.mp3"
    outside = tmp_path / "outside.mp3"
    short.write_bytes(b"short")
    outside.write_bytes(b"outside")
    monkeypatch.setenv("ABS_SERVER", "http://abs")
    monkeypatch.setenv("ABS_KEY", "secret")
    monkeypatch.setenv("AUDIOBOOKS_DIR", str(mount))
    monkeypatch.setenv("CTC_ENABLED", "false")

    client = ABSClient()
    response = MagicMock(status_code=200)
    response.json.return_value = {"media": {"audioFiles": [
        {"ino": "1", "ext": "mp3", "metadata": {"path": str(short), "size": 999}},
        {"ino": "2", "ext": "mp3", "metadata": {"path": str(outside), "size": outside.stat().st_size}},
        {"ino": "3", "ext": "mp3", "metadata": {"path": str(short)}},
    ]}}
    client.session.get = MagicMock(return_value=response)
    client.download_file = MagicMock()
    adapter = ABSAudioSourceAdapter(client, tmp_path)

    assert all("local_path" not in entry for entry in adapter.get_audio_files("item-1"))
    client.download_file.assert_not_called()

    def download(_url, destination):
        Path(destination).write_bytes(b"remote audio")
        return True

    monkeypatch.setenv("CTC_ENABLED", "true")
    client.download_file.side_effect = download
    files = adapter.get_audio_files("item-1", bridge_key="abs-1")
    assert client.download_file.call_count == 3
    assert all(Path(entry["local_path"]).read_bytes() == b"remote audio" for entry in files)


def test_abs_track_download_log_hides_stream_token(tmp_path, caplog):
    client = ABSClient(credentials={"ABS_KEY": "secret"})
    response = MagicMock()
    response.headers = {"Content-Length": "1500"}
    response.__enter__.return_value = response
    response.iter_content.return_value = [b"audio" * 300]
    client.session = MagicMock()
    client.session.get.return_value = response

    with caplog.at_level(logging.INFO, logger="src.api.api_clients"):
        assert client.download_file("http://abs/track?token=secret", tmp_path / "track.mp3")
    assert "http://abs/track" in caplog.text
    assert "secret" not in caplog.text

    caplog.clear()
    client.session.get.side_effect = RuntimeError("GET http://abs/track?token=secret failed")
    with caplog.at_level(logging.ERROR, logger="src.api.api_clients"):
        assert not client.download_file("http://abs/track?token=secret", tmp_path / "failed.mp3")
    assert "secret" not in caplog.text


def _library(client, *releases):
    """Two tracks of a release; ``client.release`` picks which one the library holds now."""
    client.release = 0

    def files(_item_id):
        return [{"stream_url": f"http://abs/{client.release}/{i}", "ext": "mp3", "size": len(track)}
                for i, track in enumerate(releases[client.release])]

    def download(url, destination):
        release, track = url.split("/")[-2:]
        Path(destination).write_bytes(releases[int(release)][int(track)])
        return True

    client.get_audio_files.side_effect = files
    client.download_file.side_effect = download
    return client


def test_727_replaced_audio_is_downloaded_again(tmp_path, monkeypatch, caplog):
    """The old release's tracks sit under the names the new release's tracks get."""
    monkeypatch.setenv("CTC_ENABLED", "true")
    client = _library(MagicMock(), [b"old one", b"old track two"], [b"the new one", b"old track two", b"new three"])
    adapter = ABSAudioSourceAdapter(client, tmp_path)

    def audio():
        return [Path(entry["local_path"]).read_bytes() for entry in adapter.get_audio_files("item-1", bridge_key="abs-1")]

    assert audio() == [b"old one", b"old track two"]
    client.release = 1
    with caplog.at_level(logging.INFO):
        assert audio() == [b"the new one", b"old track two", b"new three"]
    assert "Kept audio track 'track_000.mp3' has 7 bytes and the library's file 11" in caplog.text
    assert client.download_file.call_count == 4, "a track that did not change is kept"
    audio()
    assert client.download_file.call_count == 4


def test_727_a_replaced_track_that_cannot_be_downloaded_is_not_served_from_the_old_release(tmp_path, monkeypatch):
    monkeypatch.setenv("CTC_ENABLED", "true")
    client = _library(MagicMock(), [b"old one"], [b"the new one"])
    adapter = ABSAudioSourceAdapter(client, tmp_path)
    adapter.get_audio_files("item-1", bridge_key="abs-1")
    client.release, client.download_file.side_effect = 1, lambda *_: False
    assert "local_path" not in adapter.get_audio_files("item-1", bridge_key="abs-1")[0]


def test_727_an_alignment_worker_is_not_handed_a_track_of_the_old_release(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    client = _library(MagicMock(), [b"old one"], [b"the new one"])
    for release, audio in enumerate([b"old one", b"the new one"]):
        client.release = release
        entry = client.get_audio_files("item-1")[0]
        assert AlignmentWorkerCoordinator._local_audio_file("abs-1", 0, entry, client).read_bytes() == audio


def test_727_replaced_grimmory_audio_is_downloaded_again(tmp_path):
    client = MagicMock()
    adapter = BookLoreAudioSourceAdapter(client, tmp_path)
    audio = {}
    client.download_audiobook_track.side_effect = lambda _id, _index, path: Path(path).write_bytes(audio["now"]) > 0

    def aligned(now, info):
        audio["now"] = now
        client.get_audiobook_info.return_value = info
        return Path(adapter.get_audio_files("7")[0]["local_path"]).read_bytes()

    def tracks(size):
        return {"tracks": [{"index": 0, "fileName": "a.mp3", "fileSizeBytes": size}]}

    assert aligned(b"old", tracks(3)) == b"old"
    assert aligned(b"newer", tracks(5)) == b"newer"
    assert aligned(b"ignored", tracks(5)) == b"newer"
    # A single file with chapter marks: Grimmory reports whole kilobytes.
    single = {"extension": "mp3", "chapters": [{"title": "1"}], "totalSizeBytes": 2048}
    assert aligned(b"s" * 2500, single) == b"s" * 2500
    assert aligned(b"t" * 2500, single) == b"s" * 2500
    assert aligned(b"u" * 9000, {**single, "totalSizeBytes": 8192}) == b"u" * 9000


def test_abs_reports_the_size_of_each_track(monkeypatch):
    monkeypatch.setenv("ABS_SERVER", "http://abs")
    monkeypatch.setenv("ABS_KEY", "secret")
    client = ABSClient()
    response = MagicMock(status_code=200)
    response.json.return_value = {"media": {"audioFiles": [
        {"ino": "1", "ext": "mp3", "metadata": {"path": "/a/1.mp3", "size": 263560}},
        {"ino": "2", "ext": "mp3", "metadata": {"path": "/a/2.mp3"}},
    ]}}
    client.session.get = MagicMock(return_value=response)
    assert [entry.get("size") for entry in client.get_audio_files("item-1")] == [263560, None]
