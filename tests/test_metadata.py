from unittest.mock import Mock

from ytmusic_artist_downloader.metadata import MetadataProcessor


def test_manual_cli_uses_release_credits_only_for_matching_staged_files(tmp_path, monkeypatch):
    (tmp_path / "01 - Song.m4a").touch()
    (tmp_path / "02 - Other.m4a").touch()
    song = {"©nam": ["Song"], "trkn": [(1, 0)]}
    other = {"©nam": ["Other"], "aART": ["Original"]}
    save = Mock()

    class Audio(dict):
        def save(self):
            save(dict(self))

    monkeypatch.setattr("mutagen.mp4.MP4", lambda path: Audio(song if path.name.startswith("01") else other))
    provider = Mock()
    provider.client.get_album.return_value = {
        "title": "Release", "artists": [{"name": "Album artist"}],
        "tracks": [{"title": "SONG", "videoId": "abcdefghijk", "artists": [{"name": "Singer"}]}],
    }
    monkeypatch.setattr("ytmusic_artist_downloader.metadata.YTMusicDiscoveryProvider", lambda: provider)
    MetadataProcessor().process_release_folder(tmp_path, "https://music.youtube.com/browse/MPRE1")
    provider.client.get_album.assert_called_once_with("MPRE1")
    save.assert_called_once_with({
        "©nam": ["SONG"], "trkn": [(1, 0)], "©ART": ["Singer"],
        "aART": ["Album artist"], "©alb": ["Release"],
    })
