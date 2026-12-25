from app.providers.aniworld.specials import (
    AniworldSpecialEntry,
    SpecialIds,
    fetch_filme_entries,
    parse_filme_entries,
    resolve_special_mapping_from_episode_request,
    resolve_special_mapping_from_query,
)


def test_parse_filme_entries_extracts_current_staffel_zero_markup() -> None:
    html = """
    <table class="table episode-table">
      <tbody>
        <tr class="episode-row"
            onclick="window.location='/anime/naruto/staffel-0/episode-1'">
          <th scope="row" class="episode-number-cell">1</th>
          <td class="fw-medium episode-title-cell">
            <strong class="d-block episode-title-ger" title=""></strong>
            <span class="text-white-50 episode-title-eng"
                  title="Hidden Leaf Village Grand Sports Festival! [OVA]">
              Hidden Leaf Village Grand Sports Festival! [OVA]
            </span>
          </td>
        </tr>
        <tr class="episode-row"
            onclick="window.location='/anime/naruto/staffel-0/episode-2'">
          <th scope="row" class="episode-number-cell">2</th>
          <td class="fw-medium episode-title-cell">
            <strong class="d-block episode-title-ger"
                    title="Geheimmission im Land des ewigen Schnees">
              Geheimmission im Land des ewigen Schnees
            </strong>
            <span class="text-white-50 episode-title-eng"
                  title="Ninja Clash in the Land of Snow [Movie]">
              Ninja Clash in the Land of Snow [Movie]
            </span>
          </td>
        </tr>
      </tbody>
    </table>
    """
    entries = parse_filme_entries(html)
    assert len(entries) == 2
    assert entries[0].film_index == 1
    assert entries[0].href == "/anime/stream/naruto/filme/film-1"
    assert entries[0].title_de == ""
    assert entries[0].title_alt == "Hidden Leaf Village Grand Sports Festival! [OVA]"
    assert entries[0].tags == ("OVA",)
    assert entries[1].film_index == 2
    assert entries[1].title_de == "Geheimmission im Land des ewigen Schnees"
    assert entries[1].title_alt == "Ninja Clash in the Land of Snow [Movie]"
    assert entries[1].tags == ("Movie",)


def test_parse_filme_entries_extracts_season_zero_rows() -> None:
    html = """
    <table>
      <tbody id="season0">
        <tr data-episode-id="49981" data-episode-season-id="4">
          <td class="season0EpisodeID"><a href="/anime/stream/kaguya/filme/film-4">Film 4</a></td>
          <td class="seasonEpisodeTitle">
            <a href="/anime/stream/kaguya/filme/film-4">
              <strong>Kaguya title</strong> - <span>The First Kiss That Never Ends [Movie][Part 3]</span>
            </a>
          </td>
        </tr>
      </tbody>
    </table>
    """
    entries = parse_filme_entries(html)
    assert len(entries) == 1
    assert entries[0].film_index == 4
    assert entries[0].episode_id == 49981
    assert entries[0].episode_season_id == 4
    assert entries[0].title_alt == "The First Kiss That Never Ends [Movie][Part 3]"
    assert "Part 3" in entries[0].tags


def test_resolve_special_mapping_from_query_uses_metadata_alias(monkeypatch) -> None:
    entries = [
        AniworldSpecialEntry(
            film_index=4,
            episode_id=49981,
            episode_season_id=4,
            href="/anime/stream/kaguya/filme/film-4",
            title_de="Miyuki Shirogane Wants to Talk Things Over / Miko Iino Wants to Talk / About Kaguya Shinomiya",
            title_alt="The First Kiss That Never Ends [Movie][Part 3]",
            tags=("Movie", "Part 3"),
        )
    ]
    payload = {
        "tvdbId": 12345,
        "episodes": [
            {
                "seasonNumber": 0,
                "episodeNumber": 5,
                "title": "Miyuki Shirogane Wants to Talk Things Over / Miko Iino Wants to Talk / About Kaguya Shinomiya",
            }
        ],
    }

    monkeypatch.setattr(
        "app.providers.aniworld.specials.fetch_filme_entries",
        lambda slug, timeout_seconds=8.0: entries,
    )
    monkeypatch.setattr(
        "app.providers.aniworld.specials._resolve_show_payload",
        lambda **_kwargs: payload,
    )

    mapping = resolve_special_mapping_from_query(
        slug="kaguya-sama-love-is-war",
        query="Kaguya sama Love Is War Miyuki Shirogane Wants to Talk Things Over",
        series_title="Kaguya-sama: Love is War",
        ids=SpecialIds(),
    )
    assert mapping is not None
    assert mapping.source_season == 0
    assert mapping.source_episode == 4
    assert mapping.alias_season == 0
    assert mapping.alias_episode == 5


def test_resolve_special_mapping_from_episode_request_maps_requested_alias(
    monkeypatch,
) -> None:
    entries = [
        AniworldSpecialEntry(
            film_index=4,
            episode_id=49981,
            episode_season_id=4,
            href="/anime/stream/kaguya/filme/film-4",
            title_de="Miyuki Shirogane Wants to Talk Things Over / Miko Iino Wants to Talk / About Kaguya Shinomiya",
            title_alt="The First Kiss That Never Ends [Movie][Part 3]",
            tags=("Movie", "Part 3"),
        )
    ]
    payload = {
        "tvdbId": 12345,
        "episodes": [
            {
                "seasonNumber": 0,
                "episodeNumber": 5,
                "title": "Miyuki Shirogane Wants to Talk Things Over / Miko Iino Wants to Talk / About Kaguya Shinomiya",
            }
        ],
    }

    monkeypatch.setattr(
        "app.providers.aniworld.specials.fetch_filme_entries",
        lambda slug, timeout_seconds=8.0: entries,
    )
    monkeypatch.setattr(
        "app.providers.aniworld.specials._resolve_show_payload",
        lambda **_kwargs: payload,
    )

    mapping = resolve_special_mapping_from_episode_request(
        slug="kaguya-sama-love-is-war",
        request_season=0,
        request_episode=5,
        query="Kaguya-sama: Love is War",
        series_title="Kaguya-sama: Love is War",
        ids=SpecialIds(tvdbid=12345),
    )
    assert mapping is not None
    assert mapping.source_season == 0
    assert mapping.source_episode == 4
    assert mapping.alias_season == 0
    assert mapping.alias_episode == 5


def test_fetch_filme_entries_uses_staffel_zero_route(monkeypatch) -> None:
    requested: list[str] = []

    class DummyResponse:
        status_code = 200
        text = """
        <table><tbody>
          <tr onclick="window.location='/anime/naruto/staffel-0/episode-2'">
            <td class="episode-title-cell">
              <strong class="episode-title-ger">Film</strong>
              <span class="episode-title-eng">Movie [Movie]</span>
            </td>
          </tr>
        </tbody></table>
        """

        def raise_for_status(self) -> None:
            return None

    def _http_get(url: str, *, timeout: float):
        del timeout
        requested.append(url)
        return DummyResponse()

    monkeypatch.setattr("app.providers.aniworld.specials.http_get", _http_get)
    entries = fetch_filme_entries(
        "naruto",
        base_url="https://aniworld.example",
    )

    assert requested == ["https://aniworld.example/anime/naruto/staffel-0"]
    assert [entry.film_index for entry in entries] == [2]


def test_fetch_filme_entries_returns_empty_list_on_404(monkeypatch) -> None:
    class DummyResponse:
        status_code = 404
        text = ""

        def raise_for_status(self) -> None:
            raise AssertionError("raise_for_status should not be called for 404")

    monkeypatch.setattr(
        "app.providers.aniworld.specials.http_get",
        lambda _url, timeout: DummyResponse(),
    )
    entries = fetch_filme_entries("missing-show-slug")
    assert entries == []
