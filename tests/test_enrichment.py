import shutil
import subprocess
from unittest.mock import Mock

import pytest
from mutagen.mp4 import MP4

from ytmusic_artist_downloader import commands
from ytmusic_artist_downloader.enrichment import match_recording
from ytmusic_artist_downloader.livealbumtagger import AlbumInfo, MusicBrainz
from ytmusic_artist_downloader.metadata import RECORDING_ID_TAG, RELEASE_GROUP_ID_TAG

GROUP = "00000000-0000-0000-0000-000000000001"
RECORDING = "00000000-0000-0000-0000-000000000002"
OTHER_RECORDING = "00000000-0000-0000-0000-000000000003"


@pytest.fixture
def track(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required for the M4A fixture")
    path = tmp_path / "Track.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc", "-t", "1", str(path)],
        check=True,
    )
    audio = MP4(path)
    audio["©nam"] = ["Track"]
    audio["©ART"] = ["Artist", "Guest"]
    audio["aART"] = ["Album artist"]
    audio["©alb"] = ["Album"]
    audio["tmpo"] = [117]
    audio.save()
    return path


def test_preview_and_write_preserve_original_tags(track, monkeypatch, capsys):
    album = Mock(return_value=AlbumInfo("Album", ("rock",), GROUP))
    recordings = Mock(return_value={"track": {(RECORDING, 1000)}})
    monkeypatch.setattr(MusicBrainz, "album", album)
    monkeypatch.setattr(MusicBrainz, "release_group_recordings", recordings)
    before = track.read_bytes()
    args = [str(track.parent), "--fields", "genre,musicbrainz"]
    assert commands.main(["albums", "scan", *args]) == 0
    assert track.read_bytes() == before
    assert f"MusicBrainz recording ID={RECORDING}" in capsys.readouterr().out

    assert commands.main(["albums", "tag", *args]) == 0
    assert album.call_args.args == ("Album artist", "Album", ["Track"])
    audio = MP4(track)
    assert audio["©ART"] == ["Artist", "Guest"]
    assert audio["aART"] == ["Album artist"]
    assert audio["©alb"] == ["Album"]
    assert audio["©nam"] == ["Track"]
    assert audio["tmpo"] == [117]
    assert audio["©gen"] == ["rock"]
    assert audio[RELEASE_GROUP_ID_TAG] == [GROUP.encode()]
    assert audio[RECORDING_ID_TAG] == [RECORDING.encode()]

    tagged = track.read_bytes()
    album.return_value = AlbumInfo("Album", ("pop",), GROUP)
    recordings.reset_mock()
    assert commands.main(["albums", "tag", *args]) == 0
    assert track.read_bytes() == tagged
    recordings.assert_not_called()


def test_recording_matching_requires_unique_id_and_duration():
    assert match_recording("Track", 90, {"track": {(RECORDING, 91000)}}) == (RECORDING, "")
    assert match_recording("Track", 90, {"track": {(RECORDING, 120000)}})[0] == ""
    assert match_recording("Track (Live)", 90, {"track": {(RECORDING, 90000)}})[0] == ""
    assert match_recording("Track", 90, {"track": {(RECORDING, 90000), (OTHER_RECORDING, 0)}}) == (
        "", "ambiguous MusicBrainz recording",
    )
    assert match_recording("Track", 90, {"track": {(RECORDING, 0)}})[0] == ""


def test_release_group_recordings_checks_every_page():
    brainz = MusicBrainz()
    releases = [
        {"media": [{"tracks": [{"title": "Track", "length": 90000, "recording": {"id": mid}}]}]}
        for mid in (RECORDING, OTHER_RECORDING)
    ]
    brainz.get = Mock(side_effect=[
        {"release-count": 2, "releases": [release]} for release in releases
    ])
    assert brainz.release_group_recordings(GROUP) == {"track": {(RECORDING, 90000), (OTHER_RECORDING, 90000)}}
    assert [call.kwargs["offset"] for call in brainz.get.call_args_list] == [0, 1]


def test_bpm_only_uses_local_audio_and_keeps_existing_tempo(tmp_path, monkeypatch):
    pytest.importorskip("librosa")
    np = pytest.importorskip("numpy")
    from ytmusic_artist_downloader.tempo import SAMPLE_RATE

    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required for the BPM fixture")
    signal = np.zeros(20 * SAMPLE_RATE, dtype="<f4")
    period = round(SAMPLE_RATE * 60 / 96)
    for start in range(period, len(signal) - 255, period):
        signal[start:start + 256] = np.hanning(256)
    path = tmp_path / "pulses.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "1",
         "-i", "pipe:0", str(path)],
        input=signal.tobytes(), check=True,
    )
    album = Mock(side_effect=AssertionError("BPM-only tagging contacted MusicBrainz"))
    monkeypatch.setattr(MusicBrainz, "album", album)
    args = ["albums", "tag", str(tmp_path), "--fields", "bpm"]
    assert commands.main(args) == 0
    assert MP4(path)["tmpo"][0] == pytest.approx(96, abs=2)
    album.assert_not_called()

    before = path.read_bytes()
    monkeypatch.setattr("ytmusic_artist_downloader.tempo.estimate_bpm",
                        Mock(side_effect=AssertionError("existing BPM was analyzed again")))
    assert commands.main(args) == 0
    assert path.read_bytes() == before
