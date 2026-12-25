"""Imported lazily by build_episode after configuring upstream storage."""

from urllib.parse import urlsplit

from aniworld.models import AniworldEpisode as UpstreamEpisode


class UnderscoreSlugEpisode(UpstreamEpisode):
    @staticmethod
    def is_valid_aniworld_episode_url(url: str) -> bool:
        # 5.8.5 rejects real slugs such as ghost-in-the-shell-sac_2045.
        # Apply its full URL checks to a validation-only copy. The URL passed
        # to the model and fetched from AniWorld keeps the original slug.
        if not isinstance(url, str):
            return False
        parts = urlsplit(url)
        path = parts.path.replace("_", "-")
        return UpstreamEpisode.is_valid_aniworld_episode_url(
            parts._replace(path=path).geturl()
        )
