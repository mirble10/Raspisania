"""Получение расписания из публичных HTML-страниц колледжа."""

import asyncio
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timezone
from email.utils import parsedate_to_datetime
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

CACHE_TTL = 600          # 10 минут — свежие данные
STALE_TTL = 86400        # 24 часа — предел использования старого кеша
FAILED_RETRY_TTL = 60   # Не повторяем неудачную загрузку каждую секунду
CACHE_MAX_SIZE = 128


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
    is_stale: bool = False  # True, если возвращены старые данные после сбоя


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


def retry_delay(value: str | None, default: float) -> float:
    """Retry-After может содержать секунды или HTTP-дату."""
    if value:
        try:
            return max(default, float(int(value)))
        except ValueError:
            try:
                moment = parsedate_to_datetime(value)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                return max(default, (moment - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    return default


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
        self._failures: dict[tuple[int, int | None], tuple[float, str]] = {}
        # Запросы одной группы и недели не дублируются при одновременном вызове.
        self._locks = [asyncio.Lock() for _ in range(32)]
        self._reader_lock = asyncio.Lock()
        self._reader_until = 0.0
        self._origin_until = 0.0

    async def close(self):
        await self.http.aclose()

    async def _reader_get(self, params: dict) -> httpx.Response:
        """Jina используется только как последний резервный источник."""
        async with self._reader_lock:
            if not self.reader_key:
                raise ScheduleError("JINA_API_KEY не задан.")
            if monotonic() < self._reader_until:
                raise ScheduleError("Jina AI временно отключён после ошибки API.")

            source_url = str(httpx.URL(BASE_URL).copy_merge_params(params))
            logger.info("Schedule reader request: group=%s week=%s", params["obj"], params.get("wk"))
            response = await self.http.get(
                "https://r.jina.ai/" + source_url,
                headers={
                    "Authorization": "Bearer " + self.reader_key,
                    "X-Proxy": "ru",
                    "X-Engine": "browser",
                    "X-Respond-With": "html",
                    # Не отключаем кеш Jina принудительно.
                },
                timeout=30,
            )
            status = response.status_code
            logger.info("Schedule reader response: status=%s retry_after=%s",
                        status, response.headers.get("Retry-After"))
            if not response.is_success:
                logger.warning("Jina API HTTP %s: %s", status, response.text[:1000].replace(self.reader_key, "[REDACTED]"))
                if status in (401, 403, 402, 429):
                    default_delay = {401: 900, 403: 900, 402: 3600, 429: 60}[status]
                    delay = retry_delay(response.headers.get("Retry-After"), default_delay)
                    self._reader_until = monotonic() + delay
                    logger.warning("Jina cooldown: %.0f seconds", delay)
                response.raise_for_status()

            # Ссылки Telegram должны вести на сайт колледжа, а не на Jina.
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
            headers={"Retry-After": result.headers["Retry-After"]}
            if "Retry-After" in result.headers else None,
            request=httpx.Request("GET", result.url),
        )
        logger.info("Schedule browser response: status=%s", response.status_code)
        return response

    async def _direct_get(self, params: dict) -> httpx.Response:
        """Обычный HTTP-запрос без платных посредников."""
        return await self.http.get(
            BASE_URL, params=params, headers={"Connection": "close"},
            timeout=15,
        )

    async def _load_week(self, group_id: int, week_id: int | None) -> Week:
        params = {"mn": 2, "obj": group_id}
        if week_id is not None:
            params["wk"] = week_id

        if monotonic() < self._origin_until:
            raise ScheduleError("Сайт колледжа временно ограничил частоту запросов.")

        # Если IP явно задан администратором, используем настроенный транспорт первым.
        if self.connect_ip:
            sources = [("curl_cffi", self._browser_get), ("httpx", self._direct_get)]
        else:
            sources = [("httpx", self._direct_get), ("curl_cffi", self._browser_get)]
        if self.reader_key and monotonic() >= self._reader_until:
            sources.append(("jina", self._reader_get))

        errors = []
        for name, fetch in sources:
            if monotonic() < self._origin_until:
                raise ScheduleError("Сайт колледжа временно ограничил частоту запросов.")
            try:
                response = await fetch(params)
                # Не пытаемся обойти ограничение запросов самого сайта колледжа.
                if name != "jina" and response.status_code == 429:
                    self._origin_until = monotonic() + retry_delay(
                        response.headers.get("Retry-After"), 60,
                    )
                    logger.warning("College rate limit: HTTP 429")
                    raise ScheduleError("Сайт колледжа временно ограничил частоту запросов.")
                response.raise_for_status()
                # HTTP 200 не гарантирует, что пришло расписание: проверяем HTML.
                week = parse_week(response.content, group_id, str(response.url))
            except (httpx.HTTPError, ScheduleError, ValueError) as error:
                logger.warning("Schedule source failed: source=%s group=%s week=%s error=%s detail=%s",
                               name, group_id, week_id, type(error).__name__, error)
                if monotonic() < self._origin_until:
                    raise ScheduleError("Сайт колледжа временно ограничил частоту запросов.") from error
                errors.append(name)
                continue

            logger.info("Schedule loaded: source=%s group=%s week=%s", name, group_id, week_id)
            return week

        logger.warning("All schedule sources failed: group=%s week=%s sources=%s",
                       group_id, week_id, ", ".join(errors))
        raise ScheduleError("Сайт расписания сейчас недоступен. Попробуй немного позже.")

    @staticmethod
    def _stale_week(cached: tuple[float, Week] | None, week_id: int | None) -> Week | None:
        if cached is None or monotonic() - cached[0] > STALE_TTL:
            return None
        week = cached[1]
        # Не выдаём уже завершившуюся неделю за текущую после смены дат.
        if week_id is None and date.today() > week.end:
            return None
        return replace(week, is_stale=True)

    async def get_week(self, group_id: int, week_id: int | None = None) -> Week:
        key = (group_id, week_id)
        async with self._locks[hash(key) % len(self._locks)]:
            cached = self._cache.get(key)
            if cached and monotonic() - cached[0] < CACHE_TTL:
                if week_id is not None or date.today() <= cached[1].end:
                    return cached[1]

            failure = self._failures.get(key)
            if failure and monotonic() < failure[0]:
                stale = self._stale_week(cached, week_id)
                if stale is not None:
                    return stale
                raise ScheduleError(failure[1])

            try:
                week = await self._load_week(group_id, week_id)
            except ScheduleError as error:
                if key not in self._failures and len(self._failures) >= CACHE_MAX_SIZE:
                    self._failures.pop(next(iter(self._failures)))
                self._failures[key] = (monotonic() + FAILED_RETRY_TTL, str(error))
                stale = self._stale_week(cached, week_id)
                if stale is not None:
                    logger.warning("Serving stale schedule: group=%s week=%s", group_id, week_id)
                    return stale
                raise

            self._failures.pop(key, None)
            # Вытесняем наиболее старую запись; обновление существующей не удаляет другие.
            if key not in self._cache and len(self._cache) >= CACHE_MAX_SIZE:
                oldest = min(self._cache, key=lambda item: self._cache[item][0])
                self._cache.pop(oldest)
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
