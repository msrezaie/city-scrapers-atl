import re
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import scrapy
from city_scrapers_core.constants import (
    ADVISORY_COMMITTEE,
    BOARD,
    COMMISSION,
    COMMITTEE,
)
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from curl_cffi import requests as cffi_requests
from dateutil.relativedelta import relativedelta
from scrapy import signals
from scrapy.http import HtmlResponse
from twisted.python.failure import Failure


class AtlBoeSourceError(Exception):
    """A source could not be read, so meetings would be missed."""


class AtlBoeSpider(CityScrapersSpider):
    """Meetings come from the APS Board of Education calendar (Finalsite).
    Simbli, the board's agenda system, only adds each meeting's agenda link.

    The calendar is behind Cloudflare, which answers Scrapy, curl and a Chrome
    TLS fingerprint with a JavaScript challenge, so it is fetched with
    curl-cffi using a Firefox fingerprint, as atl_water_and_sewer_appeals_board
    does for Akamai.
    """

    name = "atl_boe"
    agency = "Atlanta Board of Education"
    timezone = "America/New_York"
    tzinfo = ZoneInfo(timezone)

    calendar_url = "https://www.atlantapublicschools.us/boe/boe-calendar"
    calendar_element_url = "https://www.atlantapublicschools.us/fs/elements/110257"
    calendar_page_id = "17848"
    # Calendar months read before and after the current one; set with -a,
    # e.g. -a months_back=1
    months_back = 12
    months_ahead = 6
    # curl-cffi 0.15.0 (Pipfile.lock)'s default Firefox target
    cloudflare_impersonate = "firefox147"
    cloudflare_timeout = 30
    cloudflare_challenge_re = re.compile(r"Just a moment|_cf_chl_opt", re.I)
    excluded_title_re = re.compile(r"community conversation", re.I)
    # Standard text in every event's description, which would otherwise make
    # _get_status mark every meeting cancelled
    standard_notice_re = re.compile(
        r"dates and times are subject to change\s*/\s*cancell?ation\.?", re.I
    )

    # The listing page renders its newest 50 meetings, about 13 months. Its
    # API and each meeting's page are behind bot checks that Scrapy can't
    # pass, so only the listing is read.
    simbli_school_id = "36031014"
    simbli_url = (
        "https://simbli.eboardsolutions.com/SB_Meetings/SB_MeetingListing.aspx"
        "?S={school_id}"
    )
    simbli_meeting_url = (
        "https://simbli.eboardsolutions.com/SB_Meetings/ViewMeeting.aspx"
        "?S={school_id}&MID={meeting_id}"
    )
    simbli_date_format = "%m/%d/%Y - %I:%M %p"
    view_meeting_re = re.compile(r'ViewMeeting\(\s*"[^"]*"\s*,\s*"(\d+)"')
    simbli_bot_check_re = re.compile(r"Pardon Our Interruption", re.I)

    custom_settings = {
        "ROBOTSTXT_OBEY": False,
        "COOKIES_ENABLED": True,
        "DEFAULT_REQUEST_HEADERS": {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",  # noqa
            "Accept-Language": "en-US,en;q=0.5",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0",  # noqa
        },
    }

    default_location = {
        "name": "Alonzo A. Crim Center for Learning and Leadership",
        "address": "130 Trinity Ave SW, Atlanta, GA 30303",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.months_back = int(self.months_back)
        self.months_ahead = int(self.months_ahead)
        self._failed_requests = 0
        self._meetings_parsed = 0

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        yield scrapy.Request(
            self.simbli_url.format(school_id=self.simbli_school_id),
            callback=self.parse,
            errback=self._handle_simbli_error,
            dont_filter=True,
        )

    def parse(self, response):
        """Read Simbli's agenda links, then the calendar's meetings."""
        yield from self._parse_calendar_meetings(self._parse_simbli(response))

    def _handle_simbli_error(self, failure):
        """Without Simbli the meetings are still read, without agenda links."""
        self._count_failure(failure.value)
        yield from self._parse_calendar_meetings({})

    def _parse_calendar_meetings(self, simbli_links):
        seen = set()
        for month in self._calendar_months():
            response = self._cloudflare_get(self._calendar_month_url(month))
            if response is None:
                continue
            for meeting in self.parse_calendar(response, simbli_links):
                key = (meeting["start"], meeting["title"])
                if key in seen:
                    continue
                seen.add(key)
                self._meetings_parsed += 1
                yield meeting

    def _calendar_months(self):
        this_month = datetime.now(self.tzinfo).date().replace(day=1)
        for offset in range(-self.months_back, self.months_ahead + 1):
            yield this_month + relativedelta(months=offset)

    def _calendar_month_url(self, month):
        if month == datetime.now(self.tzinfo).date().replace(day=1):
            return self.calendar_url
        return (
            f"{self.calendar_element_url}?cal_date={month:%Y-%m-%d}"
            f"&is_draft=false&is_load_more=true&page_id={self.calendar_page_id}"
            "&parent_id=110257"
        )

    def _event_url(self, occur_id):
        return (
            f"{self.calendar_element_url}?occur_id={quote(occur_id, safe='')}"
            "&show_ath_event=false&show_event=true&is_draft=false"
        )

    def _cloudflare_get(self, url, required=True):
        """GET a page behind Cloudflare. Returns an HtmlResponse, or None
        after counting the failure, or only logging it when not required.
        Blocks the reactor while it runs."""
        try:
            r = cffi_requests.get(
                url,
                impersonate=self.cloudflare_impersonate,
                timeout=self.cloudflare_timeout,
            )
            if r.status_code == 200 and not self.cloudflare_challenge_re.search(r.text):
                return HtmlResponse(url=url, body=r.content, encoding="utf-8")
            reason = f"{url}: HTTP {r.status_code} (Cloudflare challenge)"
        except Exception as e:
            reason = f"{url}: {e!r}"
        if required:
            self._count_failure(reason)
        else:
            self.logger.warning("Request failed: %s", reason)
        return None

    def parse_calendar(self, response, simbli_links):
        """All-day events (holidays and breaks) have an "All Day" label
        instead of start and end times, and are skipped."""
        for event in response.css(".fsCalendarDaybox .fsCalendarInfo"):
            if event.css(".fsAllDayEvent"):
                continue
            meeting = self._parse_calendar_event(event, simbli_links)
            if meeting:
                yield meeting

    def _parse_calendar_event(self, event, simbli_links):
        link = event.css("a.fsCalendarEventLink")
        title = self._clean(
            link.attrib.get("title") or " ".join(link.css("::text").getall())
        )
        if not title or self.excluded_title_re.search(title):
            return None
        start = self._parse_iso(event.css("time.fsStartTime::attr(datetime)").get())
        if not start:
            self.logger.warning("Skipping calendar event %r with no start", title)
            return None
        end = self._parse_iso(event.css("time.fsEndTime::attr(datetime)").get())
        occur_id = link.attrib.get("data-occur-id")
        description = self._parse_description(occur_id) if occur_id else ""
        classification = self._parse_classification(title)
        meeting = Meeting(
            title=title,
            description=description,
            classification=classification,
            start=start,
            end=end if end and end > start else None,
            all_day=False,
            time_notes="",
            location=self._parse_location(
                self._clean(" ".join(event.css(".fsLocation ::text").getall()))
            ),
            links=self._match_simbli_links(start, classification, simbli_links),
            source=self.calendar_url,
        )
        status_item = dict(meeting)
        status_item["description"] = self.standard_notice_re.sub("", description)
        meeting["status"] = self._get_status(status_item)
        meeting["id"] = self._get_id(meeting)
        return meeting

    def _parse_description(self, occur_id):
        response = self._cloudflare_get(self._event_url(occur_id), required=False)
        if response is None:
            return ""
        return self._clean(" ".join(response.css(".fsDescription ::text").getall()))

    def _parse_iso(self, value):
        """ "2026-12-07T14:30:00-05:00" as a naive Atlanta time."""
        if not value:
            return None
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            self.logger.warning("Unparseable calendar time %r", value)
            return None
        if dt.tzinfo:
            dt = dt.astimezone(self.tzinfo).replace(tzinfo=None)
        return dt

    def _parse_location(self, text):
        """ "Name - Street, City, ST ZIP". The board's own building gets one
        cleaned-up address."""
        if not text:
            return {"name": "TBD", "address": ""}
        if re.search(r"\b130 Trinity\b", text, re.I):
            return self.default_location
        name, sep, address = text.partition(" - ")
        if sep:
            return {"name": name.strip(), "address": address.strip()}
        if re.match(r"^\d+\s", text):
            return {"name": "", "address": text}
        return {"name": text, "address": ""}

    def _parse_classification(self, title):
        text = title.lower()
        if "advisory" in text:
            return ADVISORY_COMMITTEE
        if "commission" in text:
            return COMMISSION
        if "committee" in text:
            return COMMITTEE
        return BOARD

    def _parse_simbli(self, response):
        """Simbli's agenda links by meeting date:
        {date: [(start, classification, links), ...]}"""
        rows = response.css("table#ContentPlaceHolder1_MeetingGrid tbody tr")
        if not rows:
            if self.simbli_bot_check_re.search(response.text):
                reason = "bot check page"
            else:
                reason = "no meetings table"
            self._count_failure(f"Simbli listing: {reason}")
            return {}
        links_by_date = {}
        for row in rows:
            date_text = self._clean(
                " ".join(row.css("td:nth-child(1) ::text").getall())
            )
            try:
                start = datetime.strptime(date_text, self.simbli_date_format)
            except ValueError:
                self.logger.warning("Skipping Simbli row with date %r", date_text)
                continue
            links = self._parse_simbli_links(row)
            if not links:
                continue
            title = self._clean(" ".join(row.css("td:nth-child(2) a ::text").getall()))
            links_by_date.setdefault(start.date(), []).append(
                (start, self._parse_classification(title), links)
            )
        return links_by_date

    def _parse_simbli_links(self, row):
        onclick = row.css("td:nth-child(2) a::attr(onclick)").get() or ""
        match = self.view_meeting_re.search(onclick)
        if not match:
            return []
        return [
            {
                "title": "Agenda",
                "href": self.simbli_meeting_url.format(
                    school_id=self.simbli_school_id, meeting_id=match.group(1)
                ),
            }
        ]

    def _match_simbli_links(self, start, classification, simbli_links):
        """The Simbli meeting at the same start time, or else the only one
        that day of the same kind (the two sources' times sometimes
        differ)."""
        candidates = simbli_links.get(start.date(), [])
        for simbli_start, _, links in candidates:
            if simbli_start == start:
                return links
        same_kind = [links for _, kind, links in candidates if kind == classification]
        if len(same_kind) == 1:
            return same_kind[0]
        return []

    def _clean(self, text):
        return re.sub(r"\s+", " ", text or "").strip()

    def _count_failure(self, reason):
        self._failed_requests += 1
        self.logger.warning("Request failed: %s", reason)

    def _on_spider_closed(self, spider, reason):
        """Report one error per run if requests failed or no meetings were
        found, so a blocked run doesn't finish as a quiet success. Follows
        City-Bureau/city-scrapers-colgo#39."""
        problems = []
        if self._failed_requests:
            problems.append(f"{self._failed_requests} failed request(s)")
        if reason == "finished" and self._meetings_parsed == 0:
            problems.append("0 meetings parsed")
        if not problems:
            return
        self._report_error(
            AtlBoeSourceError(
                f"{self.name}: {'; '.join(problems)} "
                f"(finish_reason={reason}, meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        """Report the way Scrapy reports callback errors: ERROR log,
        spider_exceptions stat, and the spider_error signal that
        scrapy_sentry_errors forwards to Sentry."""
        self.logger.error(str(exc))
        self.crawler.stats.inc_value(
            f"spider_exceptions/{exc.__class__.__name__}", spider=self
        )
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )
