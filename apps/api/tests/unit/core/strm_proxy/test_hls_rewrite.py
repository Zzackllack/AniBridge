from app.core.strm_proxy.hls import rewrite_hls_playlist
from loguru import logger


def test_rewrite_hls_master_playlist():
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n"
        "low/playlist.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=1400000,RESOLUTION=1280x720\n"
        "https://cdn.example.com/high/playlist.m3u8\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",URI="audio/eng/playlist.m3u8"\n'
    )
    base_url = "https://origin.example/dir/master.m3u8"

    def rewrite(u: str) -> str:
        """
        Prefix the given URL with the proxy scheme.

        Parameters:
            u (str): The original URL to rewrite.

        Returns:
            str: The URL prefixed with "proxy://".
        """
        return f"proxy://{u}"

    rewritten = rewrite_hls_playlist(playlist, base_url=base_url, rewrite_url=rewrite)

    assert "proxy://https://origin.example/dir/low/playlist.m3u8" in rewritten
    assert "proxy://https://cdn.example.com/high/playlist.m3u8" in rewritten
    assert (
        'URI="proxy://https://origin.example/dir/audio/eng/playlist.m3u8"' in rewritten
    )


def test_rewrite_hls_media_playlist_with_key_and_map():
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="https://keys.example.com/key.bin"\n'
        "#EXTINF:6.0,\n"
        "segment001.m4s\n"
        "#EXTINF:6.0,\n"
        "segment002.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    base_url = "https://origin.example/media/playlist.m3u8"

    def rewrite(u: str) -> str:
        """
        Prefix the given URL with the proxy scheme.

        Parameters:
            u (str): The original URL to rewrite.

        Returns:
            str: The URL prefixed with "proxy://".
        """
        return f"proxy://{u}"

    rewritten = rewrite_hls_playlist(playlist, base_url=base_url, rewrite_url=rewrite)

    assert 'URI="proxy://https://origin.example/media/init.mp4"' in rewritten
    assert 'URI="proxy://https://keys.example.com/key.bin"' in rewritten
    assert "proxy://https://origin.example/media/segment001.m4s" in rewritten
    assert "proxy://https://origin.example/media/segment002.m4s" in rewritten


def test_playlist_rewrite_preserves_signed_urls_without_logging_them():
    base = "https://cdn.example/master.m3u8?token=base-secret"
    playlist = '#EXTM3U\n#EXT-X-KEY:URI="key.bin?token=key-secret"\nvideo.ts?token=segment-secret\n'
    messages = []
    sink = logger.add(messages.append, level="TRACE")
    try:
        rewritten = rewrite_hls_playlist(playlist, base_url=base, rewrite_url=str)
    finally:
        logger.remove(sink)

    assert "https://cdn.example/key.bin?token=key-secret" in rewritten
    assert "https://cdn.example/video.ts?token=segment-secret" in rewritten
    output = "".join(messages)
    assert "Rewrote HLS playlist" in output
    assert not any(
        secret in output for secret in ("base-secret", "key-secret", "segment-secret")
    )
