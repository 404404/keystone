from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from keystone.ram_tags import RamTagVocabulary
from keystone.search import SearchService, parse_time_window

TZ = ZoneInfo("America/Los_Angeles")


def ms(local: str) -> int:
    return int(datetime.fromisoformat(local).replace(tzinfo=TZ).timestamp() * 1000)


NOW = ms("2026-12-02 18:00")


@pytest.mark.parametrize(
    ("phrase", "start", "end"),
    [
        ("past 25 minutes", "12-02 17:35", "12-02 18:00"),
        ("last 48 hours", "11-30 18:00", "12-02 18:00"),
        ("in the past 3 days", "11-29 18:00", "12-02 18:00"),
        ("this week", "11-30 00:00", "12-02 18:00"),
        ("last week", "11-23 00:00", "11-30 00:00"),
        ("over the weekend", "11-28 00:00", "11-30 00:00"),
        ("monday", "11-30 00:00", "12-01 00:00"),
        ("last tuesday", "12-01 00:00", "12-02 00:00"),
        ("on wednesday afternoon", "12-02 12:00", "12-02 18:00"),
        ("friday night", "11-27 18:00", "11-28 00:00"),
        ("yesterday at 3pm", "12-01 14:55", "12-01 15:05"),
        ("around 10:30am today", "12-02 10:00", "12-02 11:00"),
        ("tuesday between 2pm and 5pm", "12-01 14:00", "12-01 17:00"),
        ("from 8am to 11am on Dec 1", "12-01 08:00", "12-01 11:00"),
        ("12/1 after 8pm", "12-01 20:00", "12-02 00:00"),
        ("before 9am on December 2", "12-02 00:00", "12-02 09:00"),
        ("yesterday from 11pm to 2am", "12-01 23:00", "12-02 02:00"),
    ],
)
def test_visual_and_local_window(phrase, start, end):
    result = parse_time_window(f"Show me all events of deer {phrase}", NOW, TZ.key)
    assert result["visualQuery"] == "deer"
    assert (result["startTime"], result["endTime"]) == (ms("2026-" + start), ms("2026-" + end))


def test_dst_day_and_elapsed_duration():
    now = ms("2026-03-09 00:00")
    for phrase, hours in [("yesterday", 23), ("last 1 day", 24)]:
        window = parse_time_window(phrase, now, TZ.key)
        assert window["endTime"] - window["startTime"] == hours * 3600000


async def test_nl_parse_wire_and_embedding_input():
    embed = SimpleNamespace(
        embed_text=AsyncMock(return_value=[0.25] * 768), model_name="clip", dimensions=768
    )
    svc = SearchService(
        SimpleNamespace(vehicles={"ABC": "Blueberry"}),
        SimpleNamespace(timezone=TZ.key),
        embed,
        RamTagVocabulary(),
        client_ssl_context=None,
        search_fingerprint=None,
        media_fingerprint="",
    )
    result = await svc._handle_nl_parse(
        {"querySentence": "Search for any Blueberry yesterday after 8pm"}
    )
    embed.embed_text.assert_awaited_once_with("Blueberry")
    assert result["objectTypes"] == ["vehicle"]
    assert {"matchedWord": "Blueberry", "tags": ["vehicle"]} in result["keyTags"]
    assert set(result) == {
        "keyTags",
        "txtEmbed",
        "model",
        "dim",
        "exact_match",
        "objectTypes",
        "startTime",
        "endTime",
        "timeTag",
    }
    result = await svc._handle_nl_parse({"querySentence": "find yesterday"})
    assert embed.embed_text.await_args.args == ("find yesterday",)
    assert not result["keyTags"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("USPS", {"truck", "van", "box", "package"}),
        ("mail truck", {"truck", "van", "box", "package"}),
        ("predators", {"coyote", "fox", "owl", "eagle", "raccoon", "wolf", "bear", "snake"}),
        ("rooster", {"chicken", "hen", "bird"}),
        ("ev", {"car", "vehicle"}),
        ("grey hoodie", {"gray", "sweatshirt"}),
    ],
)
def test_search_aliases(query, expected):
    vocab = RamTagVocabulary()
    tags = {t for row in vocab.match_query_tags(query) for t in row["tags"]}
    assert expected <= tags <= vocab.tags
