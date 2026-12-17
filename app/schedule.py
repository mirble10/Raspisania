"""Получение расписания из публичных HTML-страниц колледжа."""

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time
from ipaddress import IPv4Address
import logging
import os
import re
import socket
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException
import httpx

BASE_URL = "https://lk.ks.psuti.ru/"
DATE_PATTERN = r"\d{2}\.\d{2}\.\d{4}"
logger = logging.getLogger(__name__)


class ScheduleError(Exception):
    """Понятная пользователю ошибка загрузки или структуры расписания."""


@dataclass(frozen=True)
class Lesson:
    date: date
    number: str
    start: time
    end: time | None
    subject: str
    teacher: str = ""
    location: str = ""
    method: str = ""
    topic: str = ""
    resource: str = ""
    assignment: str = ""


@dataclass(frozen=True)
class Week:
    group_id: int
    group_name: str
    start: date
    end: date
    lessons: tuple[Lesson, ...]
    previous_id: int | None
    next_id: int | None
    groups: dict[int, str]
    url: str
    id: int | None = None


def parse_date(value: str) -> date:
    return datetime.strptime(value, "%d.%m.%Y").date()


def parse_week(html: str | bytes, group_id: int, url: str = BASE_URL) -> Week:
    soup = BeautifulSoup(html, "html.parser")
    period = re.search(
        rf"с\s+({DATE_PATTERN})\s+по\s+({DATE_PATTERN})",
        soup.get_text(" ", strip=True),
    )
    if not period:
        raise ScheduleError("Сайт вернул страницу без дат расписания. Попробуй позже.")

    groups = {}
    previous_id = next_id = None
    for link in soup.find_all("a", href=True):
        query = parse_qs(urlsplit(link["href"]).query)
        if query.get("mn") != ["2"] or not query.get("obj"):
            continue
        if not query["obj"][0].isdigit():
            continue
        label = link.get_text(" ", strip=True)
        if "wk" not in query and label:
            groups[int(query["obj"][0])] = label
        if query["obj"] == [str(group_id)] and query.get("wk", [""])[0].isdigit():
            if label == "предыдущая неделя":
                previous_id = int(query["wk"][0])
            elif label == "следующая неделя":
                next_id = int(query["wk"][0])

    if group_id not in groups:
        raise ScheduleError("Группа не найдена на сайте. Выбери её заново через /group.")

    lessons = []
    current_date = None
    for row in soup.find_all("tr"):
        # В заголовках дней есть вложенные таблицы. Берём только прямые ячейки.
        cells = row.find_all("td", recursive=False)
        if len(cells) == 1:
            day = re.search(rf"\b({DATE_PATTERN})\s*/", cells[0].get_text(" ", strip=True))
            if day:
                current_date = parse_date(day[1])
        if current_date is None or len(cells) != 7:
            continue
        number = cells[0].get_text(" ", strip=True)
        if number == "№ пары":
            continue
        times = re.fullmatch(
            r"(?:начало\s*(?:в\s*)?)?(\d{1,2}:\d{2})(?:\s*[–—-]\s*(\d{1,2}:\d{2}))?",
            cells[1].get_text(" ", strip=True),
            re.IGNORECASE,
        )
        if not times:
            if re.fullmatch(r"\d+(?:\.\d+)?|консультация|экзамен|зач[её]т", number, re.IGNORECASE):
                raise ScheduleError("Изменился формат времени на сайте. Нужна проверка парсера.")
            continue
        details = list(cells[3].stripped_strings)
        lessons.append(Lesson(
            date=current_date,
            number=number,
            start=time.fromisoformat(times[1].zfill(5)),
            end=time.fromisoformat(times[2].zfill(5)) if times[2] else None,
            subject=details[0] if details else "Занятие",
            teacher=details[1] if len(details) > 1 else "",
            location=" · ".join(details[2:]),
            method=cells[2].get_text(" ", strip=True),
            topic=cells[4].get_text(" ", strip=True),
            resource=cells[5].get_text(" ", strip=True),
            assignment=cells[6].get_text(" ", strip=True),
        ))

    requested_week = parse_qs(urlsplit(url).query).get("wk", [""])[0]
    return Week(
        group_id=group_id,
        group_name=groups[group_id],
        start=parse_date(period[1]),
        end=parse_date(period[2]),
        lessons=tuple(sorted(lessons, key=lambda lesson: (lesson.date, lesson.start, lesson.number))),
        previous_id=previous_id,
        next_id=next_id,
        groups=groups,
        url=url,
        id=int(requested_week) if requested_week.isdigit() else None,
    )


class ScheduleClient:
    def __init__(self, default_group: int = 174, *, http: httpx.AsyncClient | None = None):
        self.default_group = default_group
        self.reader_key = os.environ.get("JINA_API_KEY", "").strip()
        self.connect_ip = os.environ.get("SCHEDULE_CONNECT_IP", "").strip()
        if self.connect_ip:
            try:
                self.connect_ip = str(IPv4Address(self.connect_ip))
            except ValueError:
                raise ScheduleError("SCHEDULE_CONNECT_IP должен содержать IPv4-адрес сайта.") from None
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=10),
            follow_redirects=True,
            transport=httpx.AsyncHTTPTransport(
                retries=1, limits=httpx.Limits(max_keepalive_connections=0),
            ),
        )
        self._cache: dict[tuple[int, int | None], tuple[float, Week]] = {}

    async def close(self):
        await self.http.aclose()

    async def _reader_get(self, params: dict) -> httpx.Response:
        """Получение публичного HTML через сервис с выбранной страной выхода."""
        source_url = str(httpx.URL(BASE_URL).copy_merge_params(params))
        logger.info("Schedule reader request: country=ru group=%s week=%s", params["obj"], params.get("wk"))
        response = await self.http.get(
            "https://r.jina.ai/" + source_url,
            headers={
                "Authorization": "Bearer " + self.reader_key,
                "X-Proxy": "ru",
                "X-Engine": "browser",
                "X-Respond-With": "html",
                "X-No-Cache": "true",
            },
            timeout=60,
        )
        logger.info("Schedule reader response: status=%s", response.status_code)
        if response.status_code in (401, 403):
            raise ScheduleError("Сервис загрузки расписания отклонил запрос. Проверь JINA_API_KEY и доступ к выбранному режиму.")
        if response.status_code in (402, 429):
            raise ScheduleError("Исчерпана квота или достигнут лимит сервиса загрузки расписания.")
        if not response.is_success:
            raise ScheduleError("Сервис загрузки расписания не смог получить страницу сайта. Попробуй позже.")
        # Ссылки в Telegram должны открывать исходный сайт, а не API посредника.
        return httpx.Response(
            200, content=response.content,
            request=httpx.Request("GET", source_url),
        )

    async def _browser_get(self, params: dict) -> httpx.Response:
        """Дополнительный клиент для серверов, отклоняющих обычный Python TLS."""
        logger.info("Schedule browser fallback: host=lk.ks.psuti.ru group=%s week=%s", params["obj"], params.get("wk"))
        try:
            if self.connect_ip:
                ips = [self.connect_ip]
            else:
                # Системный DNS; пробуем каждый адрес отдельным соединением.
                addresses = await asyncio.get_running_loop().getaddrinfo(
                    "lk.ks.psuti.ru", 443, family=socket.AF_INET, type=socket.SOCK_STREAM,
                )
                ips = list(dict.fromkeys(address[4][0] for address in addresses))
            last_error = None
            for ip in ips:
                logger.info("Schedule browser connecting: ip=%s", ip)
                try:
                    async with AsyncSession(
                        impersonate="chrome", trust_env=False,
                        curl_options={CurlOpt.RESOLVE: [f"lk.ks.psuti.ru:443:{ip}"]},
                    ) as session:
                        result = await session.get(BASE_URL, params=params, timeout=15, allow_redirects=True)
                    break
                except RequestException as error:
                    last_error = error
                    logger.warning("Schedule browser IP failed: ip=%s error=%s", ip, type(error).__name__)
            else:
                if last_error is not None:
                    raise last_error
                raise OSError("DNS returned no IPv4 addresses")
        except (RequestException, OSError) as error:
            raise httpx.ConnectError(
                f"Browser transport {type(error).__name__}: {error}",
                request=httpx.Request("GET", BASE_URL, params=params),
            ) from error
        # curl уже распаковал тело; не переносим Content-Encoding, иначе HTTPX распакует его повторно.
        response = httpx.Response(
            result.status_code, content=result.content,
            request=httpx.Request("GET", result.url),
        )
        logger.info("Schedule browser response: status=%s", response.status_code)
        return response

    async def get_week(self, group_id: int, week_id: int | None = None) -> Week:
        key = (group_id, week_id)
        cached = self._cache.get(key)
        if cached and monotonic() - cached[0] < 60:
            return cached[1]
        params = {"mn": 2, "obj": group_id}
        if week_id is not None:
            params["wk"] = week_id
        try:
            for attempt in range(2):
                try:
                    if self.reader_key:
                        response = await self._reader_get(params)
                    elif self.connect_ip:
                        response = await self._browser_get(params)
                    else:
                        response = await self.http.get(
                            BASE_URL, params=params, headers={"Connection": "close"},
                        )
                    break
                except httpx.RemoteProtocolError:
                    if attempt == 1:
                        response = await self._browser_get(params)
                        break
                    logger.warning(
                        "Schedule connection closed before response; retrying once: group=%s week=%s",
                        group_id, week_id,
                    )
                    await asyncio.sleep(0.5)
            response.raise_for_status()
        except httpx.HTTPError as error:
            logger.warning(
                "Schedule request failed: host=lk.ks.psuti.ru group=%s week=%s error=%s detail=%s cause=%s",
                group_id, week_id, type(error).__name__, str(error),
                str(error.__cause__) if error.__cause__ else "none",
            )
            if isinstance(error, httpx.HTTPStatusError):
                detail = f"Сервер сайта вернул HTTP {error.response.status_code}."
            elif isinstance(error, httpx.TimeoutException):
                detail = "Сайт не ответил серверу бота вовремя."
            elif isinstance(error, httpx.RemoteProtocolError):
                detail = "Сайт закрыл соединение с сервером бота без HTTP-ответа."
            else:
                detail = "С сервера бота не удалось установить соединение с сайтом."
            raise ScheduleError(f"Сайт расписания сейчас недоступен. {detail} Попробуй немного позже.") from error
        try:
            week = parse_week(response.content, group_id, str(response.url))
        except ValueError as error:
            raise ScheduleError("Не удалось прочитать даты или время на сайте. Попробуй позже.") from error
        if len(self._cache) >= 128:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = (monotonic(), week)
        return week

    async def get_groups(self) -> dict[int, str]:
        return (await self.get_week(self.default_group)).groups

    async def for_date(self, group_id: int, target: date, week_id: int | None = None) -> Week:
        week = await self.get_week(group_id, week_id)
        # При пролистывании начинаем с уже открытой недели, а не с текущей.
        visited = set()
        while (week.start, week.end) not in visited:
            if week.start <= target <= week.end:
                return week
            visited.add((week.start, week.end))
            adjacent_id = week.next_id if target > week.end else week.previous_id
            if adjacent_id is None:
                break
            week = await self.get_week(group_id, adjacent_id)
        raise ScheduleError("На сайте пока нет страницы расписания на эту дату.")
