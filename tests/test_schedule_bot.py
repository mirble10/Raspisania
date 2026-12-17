import asyncio
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import CurlOpt
from curl_cffi.requests.exceptions import RequestException
import httpx
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters
from telegram.request import BaseRequest

from app.schedule import BASE_URL, ScheduleClient, ScheduleError, parse_week
from app.telegram_views import day_messages, text_length
from bot import (
    CALLBACK_PATTERN, COMMANDS, TOMORROW, GroupStore,
    callback, command, day_buttons, menu, message, show_schedule,
)


def page(start="14.12.2026", end="20.12.2026", day="17.12.2026", next_id=901):
    # Вложенная таблица в заголовке дня соответствует структуре реального сайта.
    return f"""
    <html><body>
    <p>с {start} по {end}</p>
    <a href='?mn=2&amp;obj=174&amp;wk=377'>предыдущая неделя</a>
    <a href='?mn=2&amp;obj=174&amp;wk={next_id}'><h3>следующая неделя</h3></a>
    <table>
      <tr><td colspan='7'><table><tr><td><h3>Четверг {day} / 16 неделя</h3></td></tr></table></td></tr>
      <tr><td>№ пары</td><td>Время</td><td>Способ</td><td>Предмет</td><td>Тема</td><td>Ресурс</td><td>Задание</td></tr>
      <tr><td>2</td><td>09:40 – 11:10</td><td></td><td>Физическая культура<br>Иванова Регина Геннадьевна<font><br>Московское шоссе, 120<br>Кабинет: 318</font></td><td></td><td></td><td></td></tr>
      <tr><td>4.1</td><td>13:20 — 14:50</td><td></td><td>Защита &amp; сети<br>Преподаватель<br>Кабинет: 244</td><td>Тема</td><td></td><td>Прочитать главу 2</td></tr>
    </table>
    <a href='?mn=2&amp;obj=174'><b>ИБ-8</b></a>
    <a href='?mn=2&amp;obj=175'><b>ИБ-9</b></a>
    </body></html>
    """


def session_page():
    html = page("21.12.2026", "27.12.2026", "21.12.2026", 1500)
    events = []
    for day, kind, start in (
        ("22.12.2026", "Консультация", "09:00"),
        ("23.12.2026", "Экзамен", "10:30"),
        ("24.12.2026", "Консультация", "09:00"),
        ("25.12.2026", "Экзамен", "10:30"),
    ):
        events.append(f"""
        <tr><td colspan='7'><table><tr><td><h3>День {day} / 17 неделя</h3></td></tr></table></td></tr>
        <tr><td>№ пары</td><td>Время занятий</td><td>Способ</td><td>Дисциплина, преподаватель</td><td>Тема</td><td>Ресурс</td><td>Задание</td></tr>
        <tr><td>{kind}</td><td>начало в {start}</td><td></td>
        <td>Эксплуатация компьютерных сетей<br>Гончарова Анастасия Александровна<br>Кабинет: 129</td>
        <td></td><td></td><td></td></tr>
        """)
    return html.replace("</table>\n    <a href", "".join(events) + "</table>\n    <a href", 1)


class ParserTests(unittest.TestCase):
    def test_consultations_and_exams_with_start_only_are_not_dropped(self):
        week = parse_week(session_page(), 174)
        self.assertEqual(len(week.lessons), 6)
        consultation = next(lesson for lesson in week.lessons if lesson.date == date(2026, 12, 22))
        exam = next(lesson for lesson in week.lessons if lesson.date == date(2026, 12, 23))
        self.assertEqual(consultation.number, "Консультация")
        self.assertEqual(consultation.start.hour, 9)
        self.assertIsNone(consultation.end)
        self.assertIn("Гончарова", consultation.teacher)
        self.assertIn("129", consultation.location)
        self.assertEqual(exam.number, "Экзамен")
        self.assertEqual(exam.start.strftime("%H:%M"), "10:30")
        self.assertIsNone(exam.end)
        text = day_messages(consultation.date, [consultation], week.group_name)[0]
        self.assertIn("Консультация", text)
        self.assertIn("начало в 09:00", text)
        self.assertNotIn("—", text)

    def test_menu_has_day_navigation_instead_of_tomorrow_button(self):
        buttons = [button.text for row in menu().keyboard for button in row]
        self.assertNotIn(TOMORROW, buttons)
        self.assertNotIn("tomorrow", COMMANDS)
        week = parse_week(session_page(), 174, BASE_URL + "?mn=2&obj=174&wk=901")
        monday = day_buttons(date(2026, 12, 21), week).inline_keyboard[0]
        self.assertEqual(monday[0].callback_data, "day:2026-12-20:377")
        self.assertEqual(monday[1].callback_data, "day:2026-12-22:901")
        sunday = day_buttons(date(2026, 12, 27), week).inline_keyboard[0]
        self.assertEqual(sunday[1].callback_data, "day:2026-12-28:1500")

    def test_extracts_lesson_fields_and_real_navigation_ids(self):
        week = parse_week(page(), 174)
        self.assertEqual(week.start, date(2026, 12, 14))
        self.assertEqual(week.group_name, "ИБ-8")
        self.assertEqual(week.next_id, 901)
        self.assertEqual(week.previous_id, 377)
        self.assertEqual(len(week.lessons), 2)
        self.assertEqual(week.lessons[0].date, date(2026, 12, 17))
        self.assertEqual(week.lessons[0].teacher, "Иванова Регина Геннадьевна")
        self.assertIn("318", week.lessons[0].location)
        self.assertEqual(week.lessons[1].number, "4.1")
        self.assertEqual(week.lessons[1].assignment, "Прочитать главу 2")
        self.assertEqual(week.groups[175], "ИБ-9")

    def test_rejects_non_schedule_pages_and_unknown_groups(self):
        for html, group in [("<h1>Технические работы</h1>", 174), (page(), 999)]:
            with self.subTest(group=group), self.assertRaises(ScheduleError):
                parse_week(html, group)

    def test_messages_escape_html_and_preserve_every_lesson_when_split(self):
        lesson = replace(parse_week(page(), 174).lessons[0], subject="Сети <TCP> & безопасность")
        messages = day_messages(lesson.date, [lesson] * 40, "ИБ-8")
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(text_length(message) <= 3800 for message in messages))
        self.assertEqual(sum(message.count("<blockquote>") for message in messages), 40)
        self.assertIn("&lt;TCP&gt; &amp;", messages[0])
        self.assertTrue(all(message.count("<blockquote>") == message.count("</blockquote>") for message in messages))

    def test_single_long_lesson_stays_within_telegram_limit(self):
        value = "<&😀" * 5000
        lesson = replace(
            parse_week(page(), 174).lessons[0], subject=value, teacher=value,
            location=value, method=value, topic=value, resource=value, assignment=value,
        )
        messages = day_messages(lesson.date, [lesson], "ИБ-8")
        self.assertEqual(len(messages), 1)
        self.assertLessEqual(text_length(messages[0]), 3800)
        self.assertEqual(len(BeautifulSoup(messages[0], "html.parser").find_all("blockquote")), 1)

    def test_missing_day_is_reported_as_unpublished(self):
        message = day_messages(date(2026, 12, 20), [], "ИБ-8")[0]
        self.assertIn("ВОСКРЕСЕНЬЕ", message)
        self.assertIn("не опубликованы", message)

    def test_group_choice_survives_restart_and_is_per_user(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            GroupStore(path).set(1, 175)
            reopened = GroupStore(path)
            self.assertEqual(reopened.get(1, 174), 175)
            self.assertEqual(reopened.get(2, 174), 174)


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []

        def transport(request):
            self.requests.append(request)
            if request.url.params.get("wk") == "901":
                html = session_page()
            elif request.url.params.get("wk") == "1500":
                html = page("28.12.2026", "03.01.2027", "28.12.2026", 2000)
            else:
                html = page()
            return httpx.Response(200, text=html)

        self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(transport)))
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_message=SimpleNamespace(reply_text=AsyncMock()),
        )
        self.context = SimpleNamespace(bot_data={
            "schedule": self.client, "default_group": 174,
            "timezone": ZoneInfo("Europe/Samara"),
            "store": SimpleNamespace(get=lambda user_id, default: default),
        })

    async def asyncTearDown(self):
        await self.client.close()

    def clock(self, value):
        fake = patch("bot.datetime")
        clock = fake.start()
        self.addCleanup(fake.stop)
        clock.now.return_value = value.replace(tzinfo=ZoneInfo("Europe/Samara"))
        clock.combine.side_effect = datetime.combine

    async def test_next_week_follows_site_link_and_is_cached(self):
        self.clock(datetime(2026, 12, 17, 12))
        await show_schedule(self.update, self.context, "nextweek")
        self.assertEqual(self.requests[1].url.params["wk"], "901")
        messages = [call.args[0] for call in self.update.effective_message.reply_text.await_args_list]
        self.assertIn("21.12.2026 — 27.12.2026", messages[0])
        self.assertTrue(any("ВТОРНИК, 22.12.26" in text and "Консультация" in text for text in messages))
        self.assertTrue(any("СРЕДА, 23.12.26" in text and "Экзамен" in text for text in messages))
        await self.client.get_week(174)
        self.assertEqual(len(self.requests), 2)

    async def test_tomorrow_on_sunday_loads_monday_from_next_week(self):
        self.clock(datetime(2026, 12, 20, 12))
        await show_schedule(self.update, self.context, "tomorrow")
        message = self.update.effective_message.reply_text.await_args.args[0]
        self.assertIn("ПОНЕДЕЛЬНИК, 21.12.26", message)
        self.assertIn("Физическая культура", message)
        self.assertEqual(self.requests[-1].url.params["wk"], "901")

    async def test_next_lesson_ignores_finished_lessons(self):
        self.clock(datetime(2026, 12, 17, 12))
        await show_schedule(self.update, self.context, "next")
        message = self.update.effective_message.reply_text.await_args.args[0]
        self.assertIn("13:20", message)
        self.assertNotIn("09:40", message)

    async def test_next_event_after_monday_is_tuesday_consultation(self):
        self.clock(datetime(2026, 12, 21, 16))
        await show_schedule(self.update, self.context, "next")
        text = self.update.effective_message.reply_text.await_args.args[0]
        self.assertIn("ВТОРНИК, 22.12.26", text)
        self.assertIn("Консультация", text)
        self.assertIn("начало в 09:00", text)

    async def test_day_callback_uses_open_week_and_shows_consultation(self):
        self.clock(datetime(2026, 12, 17, 12))
        self.update.callback_query = SimpleNamespace(
            answer=AsyncMock(), data="day:2026-12-22:901",
        )
        await callback(self.update, self.context)
        self.update.callback_query.answer.assert_awaited_once()
        sent = self.update.effective_message.reply_text.await_args
        self.assertIn("ВТОРНИК, 22.12.26", sent.args[0])
        self.assertIn("Консультация", sent.args[0])
        buttons = sent.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual(buttons[1].callback_data, "day:2026-12-23:901")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.params["wk"], "901")

    async def test_date_browsing_can_go_further_than_next_week(self):
        week = await self.client.for_date(174, date(2026, 12, 28))
        self.assertEqual(week.id, 1500)
        self.assertEqual(week.start, date(2026, 12, 28))
        self.assertEqual([request.url.params.get("wk") for request in self.requests], [None, "901", "1500"])

    async def test_day_callback_crosses_into_the_week_after_next(self):
        self.clock(datetime(2026, 12, 17, 12))
        self.update.callback_query = SimpleNamespace(
            answer=AsyncMock(), data="day:2026-12-28:1500",
        )
        await callback(self.update, self.context)
        text = self.update.effective_message.reply_text.await_args.args[0]
        self.assertIn("ПОНЕДЕЛЬНИК, 28.12.26", text)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.params["wk"], "1500")

    async def test_source_error_gets_a_readable_reply(self):
        await self.client.close()
        self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503))))
        self.context.bot_data["schedule"] = self.client
        self.clock(datetime(2026, 12, 17, 12))
        with self.assertLogs("app.schedule", level="WARNING") as logs:
            await show_schedule(self.update, self.context, "today")
        message = self.update.effective_message.reply_text.await_args.args[0]
        self.assertIn("сейчас недоступен", message)
        self.assertIn("HTTP 503", message)
        self.assertIn("HTTPStatusError", logs.output[0])

    async def test_connection_error_keeps_diagnostic_cause_in_logs(self):
        await self.client.close()

        def disconnected(request):
            raise httpx.ConnectError("Name or service not known", request=request)

        self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(disconnected)))
        with self.assertLogs("app.schedule", level="WARNING") as logs:
            with self.assertRaises(ScheduleError):
                await self.client.get_week(174)
        self.assertIn("ConnectError", logs.output[0])
        self.assertIn("Name or service not known", logs.output[0])

    async def test_timeout_is_reported_separately(self):
        await self.client.close()

        def timeout(request):
            raise httpx.ReadTimeout("Timed out", request=request)

        self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(timeout)))
        with self.assertLogs("app.schedule", level="WARNING"):
            with self.assertRaisesRegex(ScheduleError, "вовремя"):
                await self.client.get_week(174)

    async def test_closed_connection_is_retried_and_schedule_recovers(self):
        await self.client.close()
        requests = []

        def disconnected_once(request):
            requests.append(request)
            if len(requests) == 1:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
            return httpx.Response(200, text=page())

        self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(disconnected_once)))
        with patch("app.schedule.asyncio.sleep", new_callable=AsyncMock), self.assertLogs("app.schedule", level="WARNING"):
            week = await self.client.get_week(174)
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(week.lessons), 2)
        self.assertTrue(all(request.headers["Connection"] == "close" for request in requests))

    async def test_permanent_disconnect_stops_after_two_attempts(self):
        await self.client.close()
        requests = []

        def disconnected(request):
            requests.append(request)
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)

        self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(disconnected)))
        self.client._browser_get = AsyncMock(side_effect=httpx.RemoteProtocolError("Server disconnected without sending a response."))
        with patch("app.schedule.asyncio.sleep", new_callable=AsyncMock), self.assertLogs("app.schedule", level="WARNING") as logs:
            with self.assertRaisesRegex(ScheduleError, "без HTTP-ответа"):
                await self.client.get_week(174)
        self.assertEqual(len(requests), 2)
        self.client._browser_get.assert_awaited_once_with({"mn": 2, "obj": 174})
        self.assertIn("RemoteProtocolError", logs.output[-1])

    async def test_browser_fallback_recovers_schedule_after_python_disconnects(self):
        await self.client.close()

        def disconnected(request):
            raise httpx.RemoteProtocolError("Server disconnected", request=request)

        self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(disconnected)))
        self.client._browser_get = AsyncMock(return_value=httpx.Response(
            200, text=session_page(), request=httpx.Request("GET", BASE_URL + "?mn=2&obj=174&wk=901"),
        ))
        with patch("app.schedule.asyncio.sleep", new_callable=AsyncMock), self.assertLogs("app.schedule", level="WARNING"):
            week = await self.client.get_week(174, 901)
        self.client._browser_get.assert_awaited_once_with({"mn": 2, "obj": 174, "wk": 901})
        self.assertEqual(week.id, 901)
        self.assertTrue(any(lesson.number == "Консультация" for lesson in week.lessons))

    async def test_browser_transport_preserves_url_without_double_decompression(self):
        result = SimpleNamespace(
            status_code=200, content=session_page().encode(),
            url=BASE_URL + "?mn=2&obj=174&wk=901",
        )
        fake_session = AsyncMock()
        fake_session.__aenter__.return_value = fake_session
        fake_session.get.return_value = result
        address = [(2, 1, 6, "", ("192.0.2.1", 443))]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", new=AsyncMock(return_value=address)), patch("app.schedule.AsyncSession", return_value=fake_session) as constructor:
            response = await self.client._browser_get({"mn": 2, "obj": 174, "wk": 901})
        self.assertEqual(constructor.call_args.kwargs["impersonate"], "chrome")
        self.assertFalse(constructor.call_args.kwargs["trust_env"])
        self.assertEqual(response.content, result.content)
        self.assertEqual(parse_week(response.content, 174, str(response.url)).id, 901)

    async def test_browser_tries_second_dns_address_after_first_disconnects(self):
        bad = AsyncMock()
        bad.__aenter__.return_value = bad
        bad.get.side_effect = RequestException("Connection closed abruptly")
        good = AsyncMock()
        good.__aenter__.return_value = good
        good.get.return_value = SimpleNamespace(status_code=200, content=page().encode(), url=BASE_URL)
        addresses = [(2, 1, 6, "", (ip, 443)) for ip in ("192.0.2.1", "192.0.2.2")]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", new=AsyncMock(return_value=addresses)), patch("app.schedule.AsyncSession", side_effect=[bad, good]) as constructor, self.assertLogs("app.schedule", level="WARNING"):
            response = await self.client._browser_get({"mn": 2, "obj": 174})
        self.assertEqual(response.status_code, 200)
        options = [call.kwargs["curl_options"][CurlOpt.RESOLVE] for call in constructor.call_args_list]
        self.assertEqual(options, [["lk.ks.psuti.ru:443:192.0.2.1"], ["lk.ks.psuti.ru:443:192.0.2.2"]])

    async def test_configured_ip_bypasses_dns_and_regular_client(self):
        await self.client.close()
        with patch.dict("os.environ", {"SCHEDULE_CONNECT_IP": "192.0.2.2"}):
            self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: self.fail("Regular client must not run"))))
        session = AsyncMock()
        session.__aenter__.return_value = session
        session.get.return_value = SimpleNamespace(status_code=200, content=page().encode(), url=BASE_URL)
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", new=AsyncMock(side_effect=AssertionError("DNS must not run"))), patch("app.schedule.AsyncSession", return_value=session) as constructor:
            week = await self.client.get_week(174)
        self.assertEqual(len(week.lessons), 2)
        self.assertEqual(constructor.call_args.kwargs["curl_options"][CurlOpt.RESOLVE], ["lk.ks.psuti.ru:443:192.0.2.2"])

    async def test_reader_routes_to_ru_and_preserves_original_week_links(self):
        await self.client.close()
        requests = []

        def reader(request):
            requests.append(request)
            return httpx.Response(200, text=session_page())

        with patch.dict("os.environ", {"JINA_API_KEY": "test-reader-key", "SCHEDULE_CONNECT_IP": "192.0.2.2"}):
            self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(reader)))
        week = await self.client.get_week(174, 901)
        self.assertEqual(requests[0].url.host, "r.jina.ai")
        self.assertEqual(requests[0].headers["X-Proxy"], "ru")
        self.assertEqual(requests[0].headers["X-Respond-With"], "html")
        self.assertEqual(requests[0].headers["Authorization"], "Bearer test-reader-key")
        self.assertEqual(week.url, BASE_URL + "?mn=2&obj=174&wk=901")
        self.assertEqual(week.id, 901)
        await self.client.get_week(174, 901)
        self.assertEqual(len(requests), 1)

    async def test_reader_rejects_invalid_key_without_logging_credentials(self):
        await self.client.close()
        with patch.dict("os.environ", {"JINA_API_KEY": "private-test-key"}):
            self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(401, text="private-test-key"))))
        with self.assertLogs("app.schedule", level="INFO") as logs:
            with self.assertRaisesRegex(ScheduleError, "JINA_API_KEY"):
                await self.client.get_week(174)
        self.assertNotIn("private-test-key", "\n".join(logs.output))

    async def test_reader_handles_rate_limit_without_parsing_error_as_timetable(self):
        await self.client.close()
        with patch.dict("os.environ", {"JINA_API_KEY": "test-reader-key"}):
            self.client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(429))))
        with self.assertRaisesRegex(ScheduleError, "лимит"):
            await self.client.get_week(174)


class FakeTelegram(BaseRequest):
    """Локальный Telegram API: проверяем диспетчер без токена и внешних сообщений."""

    def __init__(self):
        self.calls = []

    @property
    def read_timeout(self):
        return 5

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        import json

        endpoint = url.rsplit("/", 1)[-1]
        params = request_data.parameters if request_data else {}
        self.calls.append((endpoint, params))
        if endpoint == "getMe":
            result = {"id": 123456, "is_bot": True, "first_name": "Test", "username": "schedule_test_bot"}
        elif endpoint == "sendMessage":
            result = {
                "message_id": len(self.calls), "date": 1,
                "chat": {"id": params["chat_id"], "type": "private"},
                "text": params["text"],
            }
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


class TelegramDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_application_dispatches_week_and_group_commands(self):
        api = FakeTelegram()
        application = Application.builder().token("123456:LOCAL_TEST_ONLY").request(api).build()
        application.add_handler(CommandHandler([*COMMANDS, "tomorrow"], command))
        application.add_handler(CallbackQueryHandler(callback, pattern=CALLBACK_PATTERN))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message))
        client = ScheduleClient(http=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page()))))
        with TemporaryDirectory() as directory:
            store = GroupStore(Path(directory) / "groups.db")
            application.bot_data.update(
                schedule=client, store=store, default_group=174,
                timezone=ZoneInfo("Europe/Samara"),
            )
            try:
                async with application:
                    for index, text in enumerate(("/week", "/group ИБ-9"), 1):
                        update = Update.de_json({
                            "update_id": index,
                            "message": {
                                "message_id": index, "date": 1,
                                "chat": {"id": 7, "type": "private"},
                                "from": {"id": 7, "is_bot": False, "first_name": "Test"},
                                "text": text,
                                "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
                            },
                        }, application.bot)
                        await application.process_update(update)
                sent = [params for endpoint, params in api.calls if endpoint == "sendMessage"]
                self.assertIn("14.12.2026 — 20.12.2026", sent[0]["text"])
                self.assertIn("<blockquote>", sent[1]["text"])
                self.assertEqual(sent[1]["parse_mode"], "HTML")
                self.assertEqual(store.get(7, 174), 175)
                self.assertTrue(any("Группа сохранена" in params["text"] for params in sent))
            finally:
                await client.close()


if __name__ == "__main__":
    unittest.main()
