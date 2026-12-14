from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock, patch

import pytest
from city_scrapers_core.constants import (
    BOARD,
    CANCELLED,
    COMMISSION,
    COMMITTEE,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy import signals
from scrapy.http import HtmlResponse, Request

from city_scrapers.spiders.atl_boe import AtlBoeSourceError, AtlBoeSpider

simbli_url = (
    "https://simbli.eboardsolutions.com/SB_Meetings/SB_MeetingListing.aspx?S=36031014"
)
calendar_url = "https://www.atlantapublicschools.us/boe/boe-calendar"
simbli_response = file_response(
    join(dirname(__file__), "files", "atl_boe_simbli.html"), url=simbli_url
)
calendar_response = file_response(
    join(dirname(__file__), "files", "atl_boe_calendar.html"), url=calendar_url
)
# An event's /fs/elements/110257?occur_id=... page (the Jul 30, 2026 Ethics
# Committee Meeting), used for every event's description
event_response = file_response(
    join(dirname(__file__), "files", "atl_boe_event.html"),
    url="https://www.atlantapublicschools.us/fs/elements/110257?occur_id=77866448_2026-07-30T13%3A00%3A00Z_2026-07-30T14%3A00%3A00Z&show_ath_event=false&show_event=true&is_draft=false",  # noqa
)


def _fake_cloudflare_get(url, required=True):
    if url == calendar_url:
        return calendar_response
    if "occur_id=" in url:
        return event_response
    return None


def _crawl(spider, response=simbli_response):
    with freeze_time("2026-12-14"), patch.object(
        spider, "_cloudflare_get", side_effect=_fake_cloudflare_get
    ):
        return list(spider.parse(response))


spider = AtlBoeSpider(months_back=0, months_ahead=0)
parsed_items = _crawl(spider)


def test_count():
    """December's 4 meetings: its community conversation and 32 all-day
    entries are skipped."""
    assert len(parsed_items) == 4


def test_title():
    assert [item["title"] for item in parsed_items] == [
        "Monthly Board Meeting",
        "Board Development Committee Meeting",
        "Policy Committee Meeting",
        "Budget Commission Meeting",
    ]


def test_description():
    assert (
        parsed_items[0]["description"]
        == "Dates and times are subject to change/cancellation"
    )


def test_start():
    assert parsed_items[0]["start"] == datetime(2026, 12, 7, 14, 30)


def test_end():
    assert parsed_items[0]["end"] == datetime(2026, 12, 7, 20, 0)


def test_time_notes():
    assert parsed_items[0]["time_notes"] == ""


def test_id():
    assert parsed_items[0]["id"] == "atl_boe/202612071430/x/monthly_board_meeting"


def test_status():
    assert [item["status"] for item in parsed_items] == [
        PASSED,
        TENTATIVE,
        TENTATIVE,
        TENTATIVE,
    ]


def test_location():
    assert parsed_items[0]["location"] == {
        "name": "Alonzo A. Crim Center for Learning and Leadership",
        "address": "130 Trinity Ave SW, Atlanta, GA 30303",
    }


def test_source():
    assert parsed_items[0]["source"] == calendar_url


def test_links():
    assert parsed_items[0]["links"] == [
        {
            "title": "Agenda",
            "href": "https://simbli.eboardsolutions.com/SB_Meetings/ViewMeeting.aspx?S=36031014&MID=136383",  # noqa
        }
    ]
    # Not in Simbli yet
    assert parsed_items[1]["links"] == []


def test_classification():
    assert [item["classification"] for item in parsed_items] == [
        BOARD,
        COMMITTEE,
        COMMITTEE,
        COMMISSION,
    ]


@pytest.mark.parametrize("item", parsed_items)
def test_all_day(item):
    assert item["all_day"] is False


def test_cancelled_in_description():
    meeting = {
        "title": "Policy Committee Meeting",
        "description": "This meeting has been cancelled.",
        "start": datetime(2027, 1, 20, 12, 15),
    }
    assert spider._get_status(meeting) == CANCELLED


def test_match_simbli_links_same_day_same_kind():
    simbli_links = {
        datetime(2026, 11, 18).date(): [
            (datetime(2026, 11, 18, 16, 0), COMMITTEE, ["audit"]),
            (datetime(2026, 11, 18, 14, 30), COMMISSION, ["budget"]),
        ]
    }
    assert spider._match_simbli_links(
        datetime(2026, 11, 18, 14, 30), COMMISSION, simbli_links
    ) == ["budget"]
    assert spider._match_simbli_links(
        datetime(2026, 11, 18, 15, 0), COMMISSION, simbli_links
    ) == ["budget"]
    assert (
        spider._match_simbli_links(datetime(2026, 11, 18, 9, 0), BOARD, simbli_links)
        == []
    )


@pytest.mark.parametrize(
    "text,location",
    [
        (
            "Alonzo A. Crim Center for Learning and Leadership - 130 Trinity Ave, SW Atlanta, GA 30303",  # noqa
            AtlBoeSpider.default_location,
        ),
        (
            "Booker T. Washington High School - 45 Whitehouse Dr SW, Atlanta, GA 30314",  # noqa
            {
                "name": "Booker T. Washington High School",
                "address": "45 Whitehouse Dr SW, Atlanta, GA 30314",
            },
        ),
        ("", {"name": "TBD", "address": ""}),
    ],
)
def test_parse_location(text, location):
    assert spider._parse_location(text) == location


def test_calendar_month_urls():
    test_spider = AtlBoeSpider()
    with freeze_time("2026-12-14"):
        urls = [
            test_spider._calendar_month_url(m) for m in test_spider._calendar_months()
        ]
    assert len(urls) == 19
    assert urls[0] == (
        "https://www.atlantapublicschools.us/fs/elements/110257"
        "?cal_date=2025-12-01&is_draft=false&is_load_more=true"
        "&page_id=17848&parent_id=110257"
    )
    assert urls[12] == calendar_url


def test_event_url():
    assert spider._event_url("77866448_2026-07-30T13:00:00Z_2026-07-30T14:00:00Z") == (
        "https://www.atlantapublicschools.us/fs/elements/110257?occur_id="
        "77866448_2026-07-30T13%3A00%3A00Z_2026-07-30T14%3A00%3A00Z"
        "&show_ath_event=false&show_event=true&is_draft=false"
    )


def _spider_with_crawler(**kwargs):
    test_spider = AtlBoeSpider(**kwargs)
    test_spider.crawler = MagicMock()
    return test_spider


def _reported_errors(test_spider):
    return [
        call.kwargs["failure"].value
        for call in test_spider.crawler.signals.send_catch_log.call_args_list
        if call.kwargs.get("signal") is signals.spider_error
    ]


def test_no_report_after_good_crawl():
    test_spider = _spider_with_crawler(months_back=0, months_ahead=0)
    _crawl(test_spider)
    test_spider._on_spider_closed(test_spider, "finished")
    assert _reported_errors(test_spider) == []


def test_simbli_bot_check_reported():
    test_spider = _spider_with_crawler(months_back=0, months_ahead=0)
    bot_check = HtmlResponse(
        url=simbli_url,
        body=b"<html><body><h1>Pardon Our Interruption</h1></body></html>",
        encoding="utf-8",
        request=Request(simbli_url),
    )
    items = _crawl(test_spider, bot_check)
    assert len(items) == 4
    assert all(item["links"] == [] for item in items)
    test_spider._on_spider_closed(test_spider, "finished")
    errors = _reported_errors(test_spider)
    assert len(errors) == 1
    assert isinstance(errors[0], AtlBoeSourceError)
    assert "1 failed request(s)" in str(errors[0])
    test_spider.crawler.stats.inc_value.assert_called_once_with(
        "spider_exceptions/AtlBoeSourceError", spider=test_spider
    )


def test_cloudflare_challenge_reported():
    test_spider = _spider_with_crawler(months_back=0, months_ahead=1)
    challenge = MagicMock(
        status_code=403, text="<title>Just a moment...</title>", content=b""
    )
    with freeze_time("2026-12-14"), patch(
        "city_scrapers.spiders.atl_boe.cffi_requests.get", return_value=challenge
    ):
        assert list(test_spider.parse(simbli_response)) == []
    test_spider._on_spider_closed(test_spider, "finished")
    errors = _reported_errors(test_spider)
    assert len(errors) == 1
    assert "2 failed request(s); 0 meetings parsed" in str(errors[0])


def test_description_failure_only_warns():
    test_spider = _spider_with_crawler(months_back=0, months_ahead=0)

    def calendar_only(url, required=True):
        if url == calendar_url:
            return calendar_response
        assert required is False
        return None

    with freeze_time("2026-12-14"), patch.object(
        test_spider, "_cloudflare_get", side_effect=calendar_only
    ):
        items = list(test_spider.parse(simbli_response))
    assert len(items) == 4
    assert all(item["description"] == "" for item in items)
    test_spider._on_spider_closed(test_spider, "finished")
    assert _reported_errors(test_spider) == []


def test_unrequired_failure_not_counted():
    test_spider = AtlBoeSpider()
    challenge = MagicMock(
        status_code=403, text="<title>Just a moment...</title>", content=b""
    )
    with patch(
        "city_scrapers.spiders.atl_boe.cffi_requests.get", return_value=challenge
    ) as get:
        assert test_spider._cloudflare_get(calendar_url, required=False) is None
    assert test_spider._failed_requests == 0
    assert get.call_args.kwargs["impersonate"] == "firefox147"
