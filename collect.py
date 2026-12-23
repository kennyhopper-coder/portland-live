"""Collect official venue calendars. Only replace a venue after a complete parse."""
import hashlib
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from dateutil.parser import parse
from lxml import html

PORTLAND = ZoneInfo("America/Los_Angeles")
SITES = {
    "pam-exhibitions": "https://portlandartmuseum.org/exhibitions/",
    "tomorrow-theater": "https://tomorrowtheater.org/coming-soon/",
    "pam-events": "https://portlandartmuseum.org/calendar/",
    "turn-turn-turn": "https://app.opendate.io/v/turn-turn-turn-3116?layout=iframe",
    "newmark-theatre": "https://www.portland5.com/events?venue%5B146%5D=146",
    "mississippi-studios": "https://mississippistudios.com/",
    "polaris-hall": "https://polarishall.com/",
    "revolution-hall": "https://www.revolutionhall.com/",
    "crystal-ballroom": "https://www.crystalballroompdx.com/wp-json/tribe/events/v1/events?per_page=50",
    "synth-library-portland": "https://www.synthlibraryportland.org/events",
    "age-of-reflections": "https://ageofreflections.com/Calendar",
    "holocene": "https://www.holocene.org/calendar",
    "doug-fir": "https://dougfirlounge.com/events/",
    "hollywood-theatre": "https://dopdx.com/venues/hollywood-theatre",
    "laurelhurst-theater": "https://laurelhursttheater.com/",
    "clinton-street-theater": "https://cstpdx.com/wp-json/tribe/events/v1/events?per_page=50",
    "wonder-ballroom": "https://wonderballroom.com/events/",
}


def fetch(url):
    req = Request(url, headers={"User-Agent": "PortlandLive/1.0 concert calendar"})
    with urlopen(req, timeout=35) as response:
        return response.read().decode("utf-8")


def nodes(node, cls):
    return node.find_class(cls)


def value(node, xpath):
    return " ".join(str(node.xpath("string(" + xpath + ")")).split())


def show_time(raw):
    match = re.search(r'(?:show\s*:?\s*|^)(\d{1,2}(?::\d{2})?\s*[ap]m)', raw, re.I)
    return parse(match[1]).strftime("%H:%M") if match else ""


def reflection_rows(doc, url):
    cards = doc.xpath('//div[@grid-col][h2 and .//a[@href]]')
    if not cards:
        raise ValueError("Unrecognized Reflections calendar")
    for card in cards:
        title = value(card, './h2')
        for link in card.xpath('.//a[@href]'):
            if link.text_content().strip().upper() != "PORTLAND":
                continue
            # Each city link introduces its own date, room and optional support.
            details = []
            for node in link.itersiblings():
                if node.tail:
                    details.append(node.tail)
            if link.tail:
                details.insert(0, link.tail)
            city = link.getparent() if link.getparent().tag == "b" else link
            if city.tail:
                details.append(city.tail)
            for node in city.itersiblings():
                if node.tag == "a" or node.xpath('.//a'):
                    break
                details.extend((node.text_content(), node.tail or ""))
            fields = [field.strip() for field in details if field.strip()]
            date = parse(fields[0]).date()
            summary = " ".join(fields[2:]) if len(fields) > 2 else ""
            yield title, date, "", urljoin(url, link.get("href")), fields[1], summary


DATE_TEXT = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},\s+\d{4}"


def card_for(link, pattern, selector):
    for card in link.iterancestors():
        if len(card.xpath(selector)) > 1:
            break
        label = " ".join(" ".join(card.itertext()).split())
        match = re.search(pattern, label, re.I)
        if match:
            return label, match
    raise ValueError(f"Missing date on {link.get('href')}")


def museum_exhibitions(url):
    doc = html.fromstring(fetch(url))
    for link in doc.xpath('//h3/a[@href] | //a[@href][h3]'):
        href = urljoin(url, link.get("href"))
        if "/event/" not in href and "/exhib" not in urlsplit(href).path:
            continue
        _, dates = card_for(link, f"({DATE_TEXT})\\s*[-–—]\\s*({DATE_TEXT})", ".//h3")
        yield (link.text_content(), parse(dates[1]).date(), "", href, "", "",
               parse(dates[2]).date(), "Exhibition")


def museum_events(today):
    url = "https://portlandartmuseum.org/wp-json/tribe/events/v1/events?per_page=50&start_date=" + today.isoformat()
    visited = set()
    while url:
        if url in visited or urlsplit(url).hostname != "portlandartmuseum.org":
            raise ValueError("Unexpected museum pagination")
        visited.add(url)
        page = json.loads(fetch(url))
        for event in page["events"]:
            categories = " ".join(c["name"] for c in event.get("categories", []))
            if not re.search(r"screening|film|performance|cinema|theater|theatre|concert|exhibit", categories + " " + event["title"], re.I):
                continue
            start = parse(event["start_date"])
            end = parse(event["end_date"]).date()
            room = event.get("venue") or {}
            yield (unescape(event["title"]), start.date(),
                   "" if event.get("all_day") else start.strftime("%H:%M"),
                   event["url"], unescape(room.get("venue", "")) if isinstance(room, dict) else "",
                   "", end, "Screening or experience" if "Screenings" in categories else "Event")
        url = page.get("next_rest_url")


def turn_rows(url):
    doc = html.fromstring(fetch(url))
    for link in doc.xpath('//a[contains(@href,"/e/")]'):
        title = " ".join(link.text_content().split())
        if not title or title.lower() in ("buy tickets", "tickets", "get tickets", "more info"):
            continue
        # Links for the poster, title and tickets may share one event URL.
        card = link
        while card is not None:
            hrefs = set(card.xpath('.//a[contains(@href,"/e/")]/@href'))
            if len(hrefs) > 1:
                break
            label = " ".join(" ".join(card.itertext()).split())
            date = re.search(DATE_TEXT, label, re.I)
            if date and re.search(r"show\s*:", label, re.I):
                yield title, parse(date[0]).date(), show_time(label), urljoin(url, link.get("href"))
                break
            card = card.getparent()


def newmark_rows(url):
    visited = set()
    while url:
        if url in visited or urlsplit(url).hostname != "www.portland5.com":
            raise ValueError("Unexpected Newmark pagination")
        visited.add(url)
        doc = html.fromstring(fetch(url))
        for card in nodes(doc, "newmark-theatre"):
            links = nodes(card, "teaser__link")
            if not links:
                continue
            link = links[0]
            label = " ".join(" ".join(nodes(card, "teaser__body")[0].itertext()).split())
            times = re.search(r"\d{1,2}:\d{2}\s*[AP]M", label, re.I)
            dates = label[:times.start()].strip() if times else label
            parts = re.split(r"\s+to\s+|\s+[–—-]\s+", dates, flags=re.I)
            if len(parts) == 2:
                # The venue abbreviates ranges such as December 4 to 6, 2026.
                year = re.search(r"\d{4}", parts[1])[0]
                start = parse(parts[0], default=datetime(int(year), 1, 1)).date()
                if parts[1][0].isdigit():
                    parts[1] = start.strftime("%B ") + parts[1]
                end = parse(parts[1], default=datetime(start.year, start.month, 1)).date()
                if end < start and not re.search(r"\d{4}", parts[0]):
                    start = start.replace(year=start.year - 1)
            else:
                start = end = parse(dates).date()
            yield (link.text_content(), start, show_time(times[0]) if times else "",
                   urljoin(url, link.get("href")), "", "", end, "Performance")
        next_page = doc.xpath('//a[@rel="next"]/@href')
        url = urljoin(url, next_page[0]) if next_page else None



CINEMA_VENUES = ("tomorrow-theater", "hollywood-theatre", "laurelhurst-theater", "clinton-street-theater")
HOLLYWOOD_SHOWTIMES = "https://hollywoodtheatre.org/showtimes/"


def laurelhurst_rows(url):
    raw = fetch(url)
    match = re.search(r"\bvar\s+gbl_movies\s*=\s*", raw)
    if not match:
        raise ValueError("Missing Laurelhurst film schedule")
    movies, _ = json.JSONDecoder().raw_decode(raw[match.end():])
    for movie in movies.values():
        for day, screenings in movie["schedule"].items():
            for screening in screenings:
                start = datetime.strptime(screening["dateTimeCMP"], "%Y%m%d%H%M")
                if start.strftime("%Y%m%d") != day:
                    raise ValueError("Inconsistent Laurelhurst screening date")
                sale = screening.get("onlineSale") == "1"
                sold_out = screening.get("soldOutFlag") == "1"
                ticket = urljoin(url, "/tickets?&rtsPerformanceID=" + screening["rtsPerformanceID"]) if sale and not sold_out else url
                yield (unescape(movie["title"]), start.date(), start.strftime("%H:%M"),
                       ticket, "", "Sold out" if sold_out else "", start.date(), "Film")


def clinton_rows(url, today):
    url += "&start_date=" + today.isoformat()
    visited = set()
    while url:
        if url in visited or urlsplit(url).hostname != "cstpdx.com":
            raise ValueError("Unexpected Clinton Street pagination")
        visited.add(url)
        page = json.loads(fetch(url))
        for event in page["events"]:
            start = parse(event["start_date"])
            categories = {c["name"].casefold() for c in event.get("categories", [])}
            kind = "Film" if "film" in categories or "rocky horror picture show" in event["title"].casefold() else "Event"
            yield (unescape(event["title"]), start.date(),
                   "" if event.get("all_day") else start.strftime("%H:%M"),
                   event["url"], "", "", start.date(), kind)
        url = page.get("next_rest_url")


def hollywood_event(card, url):
    link = card.xpath('.//a[.//h3]')[0]
    event_url = urljoin(url, link.get("href"))
    stamp = re.search(r"/events/(\d{4})/(\d{1,2})/(\d{1,2})/", event_url)
    if not stamp or value(card, './/p[normalize-space()="Hollywood Theatre"]') != "Hollywood Theatre":
        raise ValueError("Unrecognized Hollywood event")
    date = datetime(*map(int, stamp.groups())).date()
    title = value(link, ".//h3")
    label = value(card, './/p[contains(@class,"date")]')
    first_time = show_time(label.split("|")[-1].strip())
    if "(click for showtimes)" not in title.casefold():
        if not first_time:
            raise ValueError("Missing Hollywood screening time")
        return [(title, date, first_time, event_url, "", "", date, "Film")]

    detail = html.fromstring(fetch(event_url))
    description = detail.xpath('//*[@data-event-description]')
    if not description:
        raise ValueError("Missing Hollywood event details")
    first_line = description[0].text_content().splitlines()[0]
    times = re.search(r"Showtimes?\s*:\s*(.*)", first_line, re.I)
    if not times:
        raise ValueError("Missing Hollywood showtimes")
    title = re.sub(r"\s*\(click for showtimes\)", "", title, flags=re.I)
    rows = []
    for match in re.finditer(r"(\d{1,2}(?::\d{2})?\s*[ap]m)(\s*[-–]\s*sold out)?", times[1], re.I):
        rows.append((title, date, show_time(match[1]), event_url, "",
                     "Sold out" if match[2] else "", date, "Film"))
    if not rows:
        raise ValueError("Unrecognized Hollywood showtime list")
    return rows


def cinema_clock_rows():
    # CinemaClock supplies regular screenings missing from Hollywood's DoPDX calendar.
    url = "https://www.cinemaclock.com/portland-or/movie-theaters/hollywood-theatre-portland"
    doc = html.fromstring(fetch(url))
    cards = doc.find_class("showtimeblock")
    if not cards:
        raise ValueError("Unrecognized CinemaClock schedule")
    for card in cards:
        title = value(card, ".//h3")
        for screenings in card.xpath('.//*[@data-earliest-date][.//h4[contains(.,"Hollywood Theatre Portland")]]'):
            anchor = datetime.strptime(screenings.get("data-earliest-date"), "%Y%m%d")
            for label in screenings.find_class("timesdate"):
                start = parse(label.text_content(), default=anchor)
                if start < anchor:
                    start = start.replace(year=anchor.year + 1)
                for stamp in label.getparent().getnext().xpath(".//@data-time"):
                    time = datetime.strptime(stamp.zfill(4), "%H%M").strftime("%H:%M")
                    yield (title, start.date(), time, HOLLYWOOD_SHOWTIMES, "",
                           "", start.date(), "Film")


def film_key(title):
    title = re.sub(r"\s+in\s+\d+mm\b|\s*\(digital\)", "", title.casefold())
    title = re.sub(r"\bthree\b", "3", title)
    return re.sub(r"[^a-z0-9]", "", title)


def hollywood_rows(url):
    # The theater blocks automated access to its own schedule. Its public DoPDX
    # calendar links to the official film pages and includes special screenings.
    visited = set()
    events = []
    while url:
        if url in visited or urlsplit(url).hostname != "dopdx.com":
            raise ValueError("Unexpected Hollywood calendar pagination")
        visited.add(url)
        doc = html.fromstring(fetch(url))
        cards = doc.xpath('//*[@data-card-kind="event"]')
        if not cards:
            raise ValueError("Unrecognized Hollywood calendar")
        for card in cards:
            events.append((card, url))
        next_page = doc.xpath('//nav[@aria-label="Venue event pagination"]/a[normalize-space()="Next"]/@href')
        url = urljoin(url, next_page[0]) if next_page else None
    with ThreadPoolExecutor(max_workers=4) as pool:
        batches = list(pool.map(lambda item: hollywood_event(*item), events))
    primary = [row for batch in batches for row in batch]
    covered = {(film_key(row[0]), row[1]) for row in primary}
    yield from primary
    for row in cinema_clock_rows():
        if (film_key(row[0]), row[1]) not in covered:
            yield row


def tomorrow_rows(url):
    doc = html.fromstring(fetch(url))
    # The theater publishes films and live programs as ScreeningEvent objects.
    graph = []
    for script in doc.xpath('//script[@type="application/ld+json"]/text()'):
        data = json.loads(script)
        if isinstance(data, dict):
            graph.extend(data.get("@graph", []))
    titles = {node["@id"]: unescape(node["name"]) for node in graph if node.get("@type") == "Movie"}
    for event in graph:
        if event.get("@type") != "ScreeningEvent" or event.get("eventStatus", "").endswith("EventCancelled"):
            continue
        title = titles[event["workPresented"]["@id"]]
        start = datetime.fromisoformat(event["startDate"])
        if start.tzinfo:
            start = start.astimezone(PORTLAND)
        live = re.search(r"\ba conversation with\b|\bstand[ -]up\b|\btinder live\b|\bimprov\b", title, re.I)
        yield (title, start.date(), start.strftime("%H:%M"), event["url"],
               "", "", start.date(), "Live event" if live else "Film")


def merge_tomorrow(records, old):
    # Match museum listings to the single auditorium's showtimes, retaining bookmark IDs.
    screenings = {(r["date"], r["time"]): r for r in records if r.get("source") == "tomorrow-theater"}
    for previous in old:
        if previous.get("source") == "tomorrow-theater":
            match = screenings.get((previous["date"], previous["time"]))
            if match and film_key(match["artist"]) == film_key(previous["artist"]):
                match["id"] = previous["id"]
    for item in records:
        if item.get("source") == "pam-events" and "tomorrow theater" in item.get("location", "").casefold():
            match = screenings.get((item["date"], item["time"]))
            if match:
                if film_key(match["artist"]) == film_key(item["artist"]):
                    match["id"] = item["id"]
                continue
            item["venueId"] = "tomorrow-theater"
            item.pop("location")
        yield item


def rows(venue, today):
    url = SITES[venue]
    if venue == "tomorrow-theater":
        yield from tomorrow_rows(url)
        return
    if venue == "hollywood-theatre":
        yield from hollywood_rows(url)
        return
    if venue == "laurelhurst-theater":
        yield from laurelhurst_rows(url)
        return
    if venue == "clinton-street-theater":
        yield from clinton_rows(url, today)
        return
    if venue == "pam-exhibitions":
        yield from museum_exhibitions(url)
        yield from museum_exhibitions(urljoin(url, "/upcoming-exhibitions/"))
        return
    if venue == "pam-events":
        yield from museum_events(today)
        return
    if venue == "turn-turn-turn":
        yield from turn_rows(url)
        return
    if venue == "newmark-theatre":
        yield from newmark_rows(url)
        return
    visited = set()
    calendar_pages = set()
    while url:
        if url in visited or urlsplit(url).hostname != urlsplit(SITES[venue]).hostname:
            raise ValueError("Unexpected calendar pagination")
        visited.add(url)
        raw = fetch(url)
        url = None
        if venue == "crystal-ballroom":
            page = json.loads(raw)
            for event in page["events"]:
                start = datetime.fromisoformat(event["start_date"])
                yield unescape(event["title"]), start.date(), start.strftime("%H:%M"), event["url"]
            url = page.get("next_rest_url")
            continue
        doc = html.fromstring(json.loads(raw) if raw.lstrip().startswith(chr(34)) else raw)
        if venue == "age-of-reflections":
            yield from reflection_rows(doc, SITES[venue])
        elif venue == "holocene":
            for card in nodes(doc, "crow"):
                link = nodes(card, "crow-title")[0].xpath(".//a")[0]
                path = link.get("href")
                stamp = re.search(r"/events/(\d{4}-\d{2}-\d{2})-", path)
                if not stamp:
                    raise ValueError(f"Missing Holocene event date in {path}")
                date = datetime.fromisoformat(stamp[1]).date()
                when = value(card, './/*[@class="crow-when"]')
                tickets = value(card, './/a[contains(@class,"spec-buy")]/@href')
                yield link.text_content(), date, show_time(when), urljoin(SITES[venue], tickets or path)
        elif venue == "synth-library-portland":
            cards = nodes(doc, "eventlist-event")
            if not cards:
                raise ValueError("Unrecognized Synth Library calendar")
            for card in cards:
                link = nodes(card, "eventlist-title-link")[0]
                calendar = card.xpath('.//a[contains(@href,"calendar/event") and contains(@href,"dates=")]/@href')[0]
                params = parse_qs(urlsplit(calendar).query)
                stamp = params["dates"][0].split("/")[0]
                start = datetime.fromisoformat(stamp)
                if start.tzinfo:
                    start = start.astimezone(PORTLAND)
                location = params.get("location", [""])[0]
                if location and not re.search(r"\bPortland\b", location, re.I):
                    continue
                paragraphs = [" ".join(p.text_content().split()) for p in card.xpath(".//p")]
                summary = next((p for p in paragraphs if len(p) >= 40), "")
                if len(summary) > 220:
                    summary = summary[:217].rsplit(" ", 1)[0] + "…"
                yield (link.text_content(), start.date(), start.strftime("%H:%M") if "T" in stamp else "",
                       urljoin(SITES[venue], link.get("href")), location, summary)
        elif venue in ("wonder-ballroom", "doug-fir"):
            cards = nodes(doc, "eventWrapper")
            signature = tuple(value(card,'.//a[@id="eventTitle"]/@href') for card in cards)
            if signature in calendar_pages:
                break
            calendar_pages.add(signature)
            if not cards and len(visited)>1:
                break
            for card in cards:
                link = card.xpath('.//a[@id="eventTitle"]')[0]
                if venue == "doug-fir":
                    if "/doug-fir/" not in link.get("href"):
                        continue
                    month = value(card, 'preceding::span[contains(@class,"rhp-events-list-separator-month")][1]')
                    label = value(card, './/*[@id="eventDate"]')
                    date = parse(f"{label} {month.split()[-1]}").date()
                    time = show_time(value(card, './/*[contains(@class,"eventDoorStartDate")]'))
                    yield link.text_content(), date, time, link.get("href")
                elif "/wonder-ballroom/" in link.get("href"):
                    yield link.text_content().strip(), parse(value(card,'.//*[@id="eventDate"]')).date(), show_time(value(card,'.//*[contains(@class,"eventDoorStartDate")]')), link.get("href")
            url = value(doc,'//link[@rel="next"]/@href')
        elif venue == "polaris-hall":
            for card in nodes(doc, "event"):
                label = nodes(card,"event__date")[0].text_content().strip()
                # The venue prints weekday and month/day. Match both across New Year.
                for year in range(today.year-1,today.year+3):
                    date = parse(f"{label} {year}").date()
                    if date.strftime("%A") == label.split(",")[0] and date >= today-timedelta(days=90):
                        break
                else:
                    raise ValueError(f"Unresolved date {label}")
                yield nodes(card,"event__title")[0].text_content(), date, show_time(value(card,'.//*[contains(@class,"event__time--show")]/*[last()]')), nodes(card,"event__action")[0].get("href")
        else:
            room = "16896" if venue == "mississippi-studios" else "16897"
            for card in doc.xpath('//*[@data-venue-id=$id][.//*[@data-event-doors]]',id=room):
                link = card.xpath('.//*[self::h2 or self::h3]/a')[0]
                doors = card.xpath('.//*[@data-event-doors]')[0]
                stamp = doors.get("data-event-doors")
                if stamp:
                    date = parse(stamp).astimezone(PORTLAND).date()
                else:
                    label = value(card,'.//*[@class="event-date--full"]')
                    date = parse(label, default=datetime(today.year,1,1)).date()
                yield link.text_content(), date, show_time(doors.text_content()), link.get("href")
            if venue == "revolution-hall":
                page = len(visited) + 1
                if doc.xpath('//a[@data-pagination-page=$p]',p=str(page)):
                    url = f"{SITES[venue]}wp-json/wlcr/v1/events/all/page/{page}?style=default&page_id=6"
            if venue == "mississippi-studios":
                for card in nodes(doc,"weekday-event"):
                    if value(card,'.//*[@class="event-venue"]') != "Mississippi Studios":
                        continue
                    month = value(card,'ancestor::*[@data-month-handle][1]/@data-month-handle')
                    day = value(card,'../*[@class="day-header"]').split("/")[-1]
                    date = datetime.strptime(month + day.zfill(2),"%Y%m%d").date()
                    link = nodes(card,"event-title")[0].xpath('.//a')[0]
                    yield link.text_content(), date, "", link.get("href")


def collect(venue, today):
    result = {}
    for title, date, time, url, *location in rows(venue,today):
        artist = " ".join(title.split())
        if not artist or urlsplit(url).scheme not in ("http","https") or not urlsplit(url).hostname:
            raise ValueError("Incomplete event")
        end = location[2] if len(location) > 2 else date
        if end < today:
            continue
        etix = re.search(r'etix\.com/ticket/p/(\d+)',url)
        key = etix[1] if etix else urlsplit(url).path.rstrip("/")
        if venue in ("pam-events", "newmark-theatre", "turn-turn-turn"):
            key += "|" + time
        if venue in CINEMA_VENUES:
            key = film_key(artist) + "|" + time
        uid = "auto-" + hashlib.sha256(f"{venue}|{key}|{date}".encode()).hexdigest()[:24]
        if uid not in result or time:
            result[uid] = dict(id=uid, artist=artist,date=date.isoformat(),time=time,venueId="portland-art-museum" if venue.startswith("pam-") else venue,ticketUrl=url,source=venue)
            if end > date:
                result[uid]["endDate"] = end.isoformat()
            if len(location) > 3:
                result[uid]["kind"] = location[3]
            if location and location[0]:
                result[uid]["location"] = location[0]
            if len(location) > 1 and location[1]:
                result[uid]["summary"] = location[1]
    if not result and venue not in ("synth-library-portland", "age-of-reflections"):
        raise ValueError("No validated upcoming shows")
    return list(result.values())


def main():
    path = Path("shows.json")
    old = json.loads(path.read_text())
    today = datetime.now(PORTLAND).date()
    manual = [r for r in old if r.get("source") not in SITES]
    records = list(manual)
    failures = []
    for venue in SITES:
        try:
            batch = collect(venue,today)
            print(venue,len(batch),flush=True)
        except Exception as exc:
            failures.append(venue)
            print(f"::warning::{venue}: {exc}. Keeping published records.",flush=True)
            batch = [r for r in old if r.get("source")==venue]
        for item in batch:
            if not any(m["id"]==item["id"] or (m["venueId"]==item["venueId"] and m["date"]==item["date"] and m.get("artist","").casefold()==item["artist"].casefold() and (not m.get("time") or m["time"]==item["time"])) for m in manual):
                records.append(item)
    records = list(merge_tomorrow(records, old))
    records.sort(key=lambda r:(r["date"],r["venueId"],r.get("time",""),r["id"]))
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(records,ensure_ascii=False,indent=2)+"\n")
    temp.replace(path)
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
