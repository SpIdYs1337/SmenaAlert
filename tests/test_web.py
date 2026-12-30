import asyncio
import imaplib
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

try:
    import flask  # noqa: F401
    import cryptography  # noqa: F401
except ImportError as error:
    raise unittest.SkipTest("Install requirements-web.txt to test the panel.") from error

from shiftbot.config import DAYS, MSK
from shiftbot.domain import Shift
from shiftbot.iiko import IikoError
from shiftbot.web.app import create_app
from shiftbot.web.mail import Mailbox, Mailer, MailError
from shiftbot.web.service import Service
from shiftbot.web.settings import Vault
from shiftbot.web.storage import Database


class FixtureMail:
    def __init__(self):
        self.messages = []
        self.rejected = set()

    def send(self, settings, password, recipient, subject, body, *, key):
        if recipient in self.rejected:
            raise MailError("Адрес временно недоступен.", retryable=True)
        self.messages.append((recipient, subject, body, password))
        return f"<test-{key}@example.org>"


class FixtureMailbox:
    def __init__(self):
        self.received = set()
        self.error = None

    def probe(self, _settings, _password):
        if self.error is not None:
            raise self.error

    def contains(self, settings, password, message_id):
        self.probe(settings, password)
        return message_id in self.received


class WebPanelTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        directory = Path(folder.name)
        self.db = Database(directory / "panel.sqlite3")
        self.vault = Vault(directory / "key")
        self.smtp = FixtureMail()
        self.imap = FixtureMailbox()
        self.current = datetime(2026, 11, 18, 9, 10, tzinfo=MSK)
        source = self

        class FixtureIiko:
            def __init__(self, *_):
                pass

            async def probe(self):
                source.probes += 1

            async def shifts(self, outlet, _now):
                source.shift_requests.append(outlet.name)
                if outlet.name == "Сбой":
                    raise IikoError("Нет ответа iiko.")
                return source.shifts.get(outlet.name, [])

            async def close(self):
                pass

        self.shifts = {}
        self.shift_requests = []
        self.probes = 0
        self.service = Service(self.db, self.vault, mailer=self.smtp, mailbox=self.imap,
                               iiko_factory=FixtureIiko, now=lambda: self.current)
        self.app = create_app(self.service, admin="admin", password="fixture-panel-password")
        self.client = self.app.test_client()

    def login(self):
        self.assertEqual(self.client.get("/api/dashboard").status_code, 401)
        form = self.client.get("/login").get_data(as_text=True)
        csrf = re.search('name="csrf" value="([^"]+)"', form)[1]
        self.assertEqual(self.client.post("/login", data={"csrf": csrf, "login": "admin", "password": "fixture-panel-password"}).status_code, 302)
        page = self.client.get("/").get_data(as_text=True)
        self.token = re.search('name="csrf" content="([^"]+)"', page)[1]

    def test_landing_before_login_has_no_workspace_access(self):
        for path in ("/", "/about"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            page = response.get_data(as_text=True)
            self.assertIn('id="header-start" href="/login"', page)
            self.assertIn('id="tab-inventory"', page)
            self.assertNotIn('name="csrf"', page)
        self.assertEqual(self.client.get("/api/work/inventory").status_code, 401)
        self.login()
        self.assertIn('id="header-start" href="/"', self.client.get("/about").get_data(as_text=True))
        self.assertIn('id="module-menu"', self.client.get("/").get_data(as_text=True))

    def write(self, method, path, data, expected=200):
        response = self.client.open("/api" + path, method=method, json=data, headers={"X-CSRF-Token": self.token})
        self.assertEqual(response.status_code, expected, response.get_data(as_text=True))
        return response.get_json()

    def configure(self):
        self.login()
        self.write("PUT", "/smtp", {"host": "smtp.example.org", "port": 587, "security": "starttls",
            "login": "alerts@example.org", "sender": "alerts@example.org", "sender_name": "Контроль", "password": "fixture-smtp-secret"})
        server = self.write("POST", "/servers", {"name": "Chain", "base_url": "https://chain.example.org/resto", "timezone": "Europe/Moscow",
            "login": "api", "password": "fixture-iiko-secret"}, 201)["id"]
        return server

    def point(self, server, name, people, uuid_suffix):
        return self.write("POST", "/points", {"server": server, "name": name, "department_id": f"22222222-2222-4222-8222-{uuid_suffix:012}",
            "week": dict.fromkeys(DAYS, "09:00"), "people": people}, 201)["id"]

    def add_person(self, name, email, points=()):
        return self.write("POST", "/people", {"name": name, "email": email, "points": list(points)}, 201)["id"]

    def test_network_duty_replaces_assignments_and_restores_them_after_last_day(self):
        server = self.configure()
        regular = self.add_person("Анна", "anna@example.org")
        first = self.add_person("Иван", "ivan@example.org")
        second = self.add_person("Ольга", "olga@example.org")
        point = self.point(server, "Арбат", [regular], 1)
        self.point(server, "Сокол", [], 2)
        failed = self.point(server, "Сбой", [regular], 3)
        self.write("POST", "/duties", {"person": first, "start": "2026-12-31", "end": "2027-01-01"}, 201)
        self.write("POST", "/duties", {"person": second, "start": "2027-01-02"}, 201)
        self.write("PUT", "/monitor", {"enabled": True})
        self.current = datetime(2026, 12, 30, 9, 15, tzinfo=MSK)
        for expected in (["anna"], ["ivan", "ivan"], ["ivan", "ivan"], ["olga", "olga"], ["anna"]):
            self.smtp.messages.clear()
            self.shifts["Арбат"] = [Shift(1, self.current.replace(minute=5))]
            for _ in range(2):
                asyncio.run(self.service.check())
                asyncio.run(self.service.deliver())
            self.assertEqual([msg[0] for msg in self.smtp.messages], [name + "@example.org" for name in expected])
            self.assertTrue(any("Смена открыта с опозданием · Арбат" in msg[1] for msg in self.smtp.messages))
            if len(expected) == 2:
                self.assertTrue(any("Смена не открыта · Сокол" in msg[1] for msg in self.smtp.messages))
            self.current += timedelta(days=1)
        self.assertEqual(self.db.links(), {point: [regular], failed: [regular]})

    def test_duty_rechecks_queue_and_retries_after_reassignment(self):
        server = self.configure()
        regular = self.add_person("Анна", "anna@example.org")
        first = self.add_person("Иван", "ivan@example.org")
        second = self.add_person("Ольга", "olga@example.org")
        point = self.point(server, "Арбат", [regular], 1)
        self.write("PUT", "/monitor", {"enabled": True})
        self.current = self.current.replace(minute=15)
        asyncio.run(self.service.check())
        day = self.current.date().isoformat()
        duty = self.write("POST", "/duties", {"person": first, "start": day}, 201)["id"]
        self.smtp.rejected.add("ivan@example.org")
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        self.assertFalse(self.smtp.messages)
        self.assertEqual(self.db.targets(point)[0]["id"], regular)
        self.write("POST", f"/points/{point}/send", {"people": [first]}, 400)
        self.write("PUT", f"/duties/{duty}", {"person": second, "start": day})
        self.smtp.rejected.clear()
        self.current += timedelta(minutes=1)
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        self.assertEqual([msg[0] for msg in self.smtp.messages], ["olga@example.org"])
        self.assertEqual({row["recipient"]: row["status"] for row in self.db.history()},
                         {"anna@example.org": "cancelled", "ivan@example.org": "cancelled", "olga@example.org": "sent"})
        self.write("DELETE", f"/duties/{duty}", {})
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        self.assertEqual([msg[0] for msg in self.smtp.messages], ["olga@example.org", "anna@example.org"])

    def test_multiple_duties_route_per_store_and_fall_back_without_duplicates(self):
        server = self.configure()
        regular = self.add_person("Анна", "anna@example.org")
        first = self.add_person("Иван", "ivan@example.org")
        second = self.add_person("Ольга", "olga@example.org")
        arbat = self.point(server, "Арбат", [regular, first], 1)
        shared = self.point(server, "Сокол", [regular], 2)
        other = self.point(server, "Парк", [regular], 3)
        single = self.point(server, "Центр", [], 4)
        ids = self.write("POST", "/duties", {"start": "2026-11-18", "assignments": [
            {"person": first, "points": [arbat, shared, arbat]},
            {"person": second, "points": [shared, single]},
        ]}, 201)["ids"]
        self.assertEqual(len(ids), 2)
        self.assertEqual({d["person"]: set(d["points"]) for d in Database(self.db.path).duties()},
                         {first: {arbat, shared}, second: {shared, single}})
        self.write("PUT", "/monitor", {"enabled": True})
        self.current = self.current.replace(minute=15)
        self.shifts["Сокол"] = [Shift(1, self.current.replace(minute=7))]
        for _ in range(2):
            asyncio.run(self.service.check())
            asyncio.run(self.service.deliver())
        self.assertCountEqual([(to, subject.split(" · ")[1]) for to, subject, *_ in self.smtp.messages], [
            ("ivan@example.org", "Арбат"), ("ivan@example.org", "Сокол"),
            ("olga@example.org", "Сокол"), ("olga@example.org", "Центр"), ("anna@example.org", "Парк")])
        self.assertEqual(self.db.links()[other], [regular])
        self.assertEqual({p["id"] for p in self.db.targets(shared)}, {regular})
        self.assertEqual({p["id"] for p in self.db.targets(shared, auto_day="2026-11-19")}, {regular})
        self.write("DELETE", f"/duties/{ids[0]}", {})
        self.assertEqual([p["id"] for p in self.db.targets(shared, auto_day="2026-11-18")], [second])
        self.assertEqual({p["id"] for p in self.db.targets(arbat, auto_day="2026-11-18")}, {regular, first})

    def test_duty_network_and_store_scope_changes_recheck_the_queue(self):
        server = self.configure()
        one = self.point(server, "Арбат", [], 1)
        first = self.add_person("Иван", "ivan@example.org")
        second = self.add_person("Ольга", "olga@example.org")
        value = {"person": first, "start": "2026-11-18", "points": None}
        duty = self.write("POST", "/duties", value, 201)["id"]
        two = self.point(server, "Сокол", [], 2)
        self.write("POST", "/duties", {**value, "person": second, "points": [two]}, 201)
        self.write("PUT", "/monitor", {"enabled": True})
        self.current = self.current.replace(minute=15)
        asyncio.run(self.service.check())
        self.assertEqual(len(self.db.history()), 3)
        self.write("PUT", f"/duties/{duty}", {**value, "points": [one]})
        asyncio.run(self.service.deliver())
        self.assertCountEqual([(to, subject.split(" · ")[1]) for to, subject, *_ in self.smtp.messages],
                              [("ivan@example.org", "Арбат"), ("olga@example.org", "Сокол")])
        self.assertEqual(sum(row["status"] == "cancelled" for row in self.db.history()), 1)
        self.write("DELETE", f"/points/{one}", {})
        self.assertEqual([p["id"] for p in self.db.targets(two, auto_day=value["start"])], [second])
        self.assertEqual(len(self.db.duties()), 1)

    def test_duty_batch_failure_rolls_back_and_unknown_stores_never_expand_scope(self):
        server = self.configure()
        point = self.point(server, "Арбат", [], 1)
        first = self.add_person("Иван", "ivan@example.org")
        second = self.add_person("Ольга", "olga@example.org")
        start = "2026-11-18"
        valid = {"person": first, "points": [point]}
        for bad in ({"person": second}, {"person": second, "points": []}, {"person": second, "points": ["gone"]},
                    {"person": second, "points": "all"}, {"person": first, "points": None}, valid):
            self.write("POST", "/duties", {"start": start, "assignments": [valid, bad]}, 400)
            self.assertEqual(self.db.duties(), [])
        duty = self.write("POST", "/duties", {**valid, "start": start}, 201)["id"]
        self.write("PUT", f"/duties/{duty}", {"start": start, "person": first}, 400)
        self.assertEqual(self.db.duties()[0]["points"], [point])
        self.write("PUT", f"/duties/{duty}", {"start": start, "assignments": [{"person": second, "points": None}]})
        self.assertIsNone(self.db.duties()[0]["points"])

    def test_legacy_network_duty_migration_is_repeatable(self):
        server = self.configure()
        person = self.add_person("Иван", "ivan@example.org")
        point = self.point(server, "Арбат", [], 1)
        with self.db.connection() as conn:
            conn.execute("DROP TABLE duty_points")
            conn.execute("ALTER TABLE duties DROP COLUMN all_points")
            conn.execute("INSERT INTO duties VALUES ('legacy', ?, '2026-11-18', '2026-11-19')", (person,))
        for _ in range(2):
            upgraded = Database(self.db.path)
            self.assertIsNone(upgraded.duties()[0]["points"])
            self.assertEqual(upgraded.targets(point, auto_day="2026-11-18")[0]["id"], person)

    def test_duty_validates_inclusive_dates_and_protects_active_recipients(self):
        server = self.configure()
        self.point(server, "Арбат", [], 1)
        first = self.add_person("Иван", "ivan@example.org")
        dates = {"person": first, "start": "2026-11-18", "end": "2026-11-21"}
        self.assertEqual(self.client.post("/api/duties", json=dates).status_code, 403)
        self.write("PUT", "/monitor", {"enabled": True}, 400)
        for change in ({"start": "2026-02-29"}, {"end": "2026-11-17"}, {"person": "gone"}, {"start": 42}):
            self.write("POST", "/duties", {**dates, **change}, 400)
        duty = self.write("POST", "/duties", dates, 201)["id"]
        self.write("PUT", "/monitor", {"enabled": True})
        self.write("POST", "/duties", {"person": first, "start": "2026-11-21"}, 400)
        self.write("POST", "/duties", {"person": first, "start": "2026-11-17", "end": "2026-11-22"}, 400)
        self.write("DELETE", f"/people/{first}", {}, 400)
        paused = {"email": "ivan@example.org", "active": False}
        self.write("PUT", f"/people/{first}", paused, 400)
        self.assertEqual(self.client.get("/api/dashboard").get_json()["duties"], [{**dates, "id": duty, "points": None}])
        self.assertEqual(Database(self.db.path).duties(), [{**dates, "id": duty, "points": None}])
        self.write("DELETE", f"/duties/{duty}", {})
        self.write("PUT", f"/people/{first}", paused)
        self.write("POST", "/duties", dates, 400)
        self.write("PUT", f"/duties/{duty}", {**dates, "person": first}, 400)
        self.assertFalse(self.db.duties())

    def test_auto_alert_only_goes_to_assigned_people_and_stops_after_opening(self):
        server = self.configure()
        first = self.add_person("Анна", "anna@example.org")
        self.add_person("Другой сотрудник", "other@example.org")
        arbat = self.point(server, "Арбат", [first], 1)
        self.point(server, "Сбой", [first], 2)
        self.write("PUT", "/monitor", {"enabled": True})
        self.current = self.current.replace(minute=15)
        for _ in range(2):
            asyncio.run(self.service.check())
            asyncio.run(self.service.deliver())
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertEqual(self.smtp.messages[0][0], "anna@example.org")
        self.assertIn("Смена не открыта", self.smtp.messages[0][1])
        self.assertEqual(self.db.checks("2026-11-18")[arbat]["status"], "not_open")
        self.current = self.current.replace(minute=19)
        self.shifts["Арбат"] = [Shift(1, self.current.replace(minute=18))]
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertEqual(self.db.checks("2026-11-18")[arbat]["status"], "late_open")
        self.assertEqual([item["kind"] for item in self.db.history()], ["auto"])

    def test_holiday_hours_override_the_week_per_point_and_resume_after_sunday(self):
        server = self.configure()
        target = self.point(server, "Арбат", [], 1)
        other = self.point(server, "Сокол", [], 2)
        point = self.db.get("points", target)
        point["week"]["sat"] = "off"
        period = {"start": "2026-12-31", "end": "2027-01-03", "weekdays": "10:30", "weekend": "12:00"}
        self.write("PUT", f"/points/{target}", {**point, "holidays": [period]})
        self.current = datetime(2026, 12, 30, 8, 0, tzinfo=MSK)
        for day, expected in enumerate(("09:00", "10:30", "10:30", "12:00", "12:00", "09:00")):
            views = {p["id"]: p["today"] for p in self.service.views()}
            self.assertEqual(views[target]["deadline"][11:16], expected)
            self.assertEqual(views[target]["holiday"], 1 <= day <= 4)
            self.assertEqual(views[other]["deadline"][11:16], "09:00")
            self.assertFalse(views[other]["holiday"])
            self.current += timedelta(days=1)
        self.assertEqual(self.db.get("points", target)["week"], point["week"])

    def test_holiday_check_delay_closed_days_duty_and_stale_mail(self):
        server = self.configure()
        assigned = self.add_person("Анна", "anna@example.org")
        duty = self.add_person("Иван", "ivan@example.org")
        target = self.point(server, "Арбат", [assigned], 1)
        self.write("PUT", "/monitor", {"enabled": True})
        self.current = datetime(2027, 1, 1, 9, 15, tzinfo=MSK)
        self.write("POST", "/duties", {"person": duty, "start": "2027-01-01", "end": "2027-01-03"}, 201)
        asyncio.run(self.service.check())
        self.assertEqual(self.db.history()[0]["status"], "queued")
        point = self.db.get("points", target)
        period = {"start": "2027-01-01", "end": "2027-01-03", "weekdays": "11:30", "weekend": "off"}
        self.write("PUT", f"/points/{target}", {**point, "people": [assigned], "holidays": [period]})
        asyncio.run(self.service.deliver())
        self.assertEqual(self.db.history()[0]["status"], "cancelled")
        self.current = self.current.replace(hour=11, minute=44, second=59)
        self.assertEqual(asyncio.run(self.service.check(force=True)), 0)
        self.current += timedelta(seconds=1)
        self.shifts["Арбат"] = [Shift(1, self.current.replace(minute=35))]
        self.assertEqual(asyncio.run(self.service.check()), 1)
        asyncio.run(self.service.deliver())
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertEqual(self.smtp.messages[0][0], "ivan@example.org")
        self.assertIn("11:30:00", self.smtp.messages[0][2])
        self.assertEqual(self.client.get("/api/statistics?days=1").json["totals"]["average_delay_seconds"], 300)
        for day in (2, 3):
            self.current = self.current.replace(day=day, hour=18)
            self.assertEqual(self.service.views()[0]["today"]["status"], "day_off")
            self.assertEqual(asyncio.run(self.service.check()), 0)
            self.assertEqual(asyncio.run(self.service.check(force=True)), 0)
        self.assertEqual(len(self.smtp.messages), 1)

    def test_legacy_dates_are_editable_single_day_periods_after_upgrade(self):
        server = self.configure()
        target = self.point(server, "Арбат", [], 1)
        legacy = self.db.get("points", target)
        legacy.pop("holidays")
        legacy["exceptions"] = {"2026-11-21": "off", "2026-11-18": "10:45"}
        self.db.save("points", legacy, target)
        point = self.client.get("/api/dashboard").json["points"][0]
        self.assertNotIn("exceptions", point)
        self.assertEqual(point["today"]["deadline"][11:16], "10:45")
        self.assertEqual(point["holidays"], [
            {"start": day, "end": day, "weekdays": value, "weekend": value}
            for day, value in sorted(legacy["exceptions"].items())])
        self.write("PUT", f"/points/{target}", point)
        saved = Database(self.db.path).get("points", target)
        self.assertEqual(saved["holidays"], point["holidays"])
        self.assertNotIn("exceptions", saved)
        self.current = self.current.replace(day=21)
        self.assertEqual(self.service.views()[0]["today"]["status"], "day_off")
        self.write("PUT", f"/points/{target}", {**point, "holidays": []})
        self.assertEqual(self.service.views()[0]["today"]["deadline"][11:16], "09:00")

    def test_holiday_validation_and_adjacent_periods(self):
        server = self.configure()
        target = self.point(server, "Арбат", [], 1)
        point = self.db.get("points", target)
        a = {"start": "2027-01-01", "end": "2027-01-07", "weekdays": "off", "weekend": "10:00"}
        b = {**a, "start": "2027-01-08", "end": "2027-01-09"}
        for bad in (None, {}, [None], [a, a], [a, {**b, "start": a["end"]}], [{**a, "end": "2026-12-31"}],
                    [{**a, "end": "2027-02-29"}], [{**a, "weekdays": "24:00"}], [{**a, "weekend": None}]):
            self.write("PUT", f"/points/{target}", {**point, "holidays": bad}, 400)
        self.assertEqual(self.db.get("points", target), point)
        self.write("PUT", f"/points/{target}", {**point, "holidays": [b, a]})
        self.assertEqual(self.db.get("points", target)["holidays"], [a, b])

    def test_date_changes_are_per_point_and_delay_checks_from_the_adjusted_schedule(self):
        server = self.configure()
        person = self.add_person("Анна", "anna@example.org")
        later = self.point(server, "Арбат", [person], 1)
        closed = self.point(server, "Сокол", [person], 2)
        today = self.current.date().isoformat()
        edited = self.db.get("points", later)
        edited["week"]["wed"] = "off"
        self.write("PUT", f"/points/{later}", {**edited, "people": [person], "exceptions": {today: "10:00"}})
        self.write("PUT", f"/points/{closed}", {
            **self.db.get("points", closed), "people": [person], "exceptions": {today: "off"},
        })
        self.write("PUT", "/monitor", {"enabled": True})

        self.current = self.current.replace(minute=59, second=59)
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        self.assertEqual(self.db.history(), [])
        self.assertEqual(self.smtp.messages, [])
        states = {point["id"]: point["today"]["status"] for point in self.service.views()}
        self.assertEqual(states, {later: "waiting", closed: "day_off"})

        self.current = self.current.replace(hour=10, minute=14, second=59)
        self.assertEqual(asyncio.run(self.service.check(force=True)), 0)
        self.assertEqual(self.shift_requests, [])
        self.current = self.current.replace(minute=15, second=0)
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        self.assertEqual(self.shift_requests, ["Арбат"])
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertIn("Арбат", self.smtp.messages[0][1])
        self.assertEqual(self.db.checks(today)[later]["status"], "not_open")

        self.current = self.current.replace(day=19, hour=8)
        for point in self.service.views():
            self.assertEqual(datetime.fromisoformat(point["today"]["deadline"]).hour, 9)
        self.current = self.current.replace(day=25)
        states = {point["id"]: point["today"]["status"] for point in self.service.views()}
        self.assertEqual(states, {later: "day_off", closed: "waiting"})

    def test_ui_config_and_manual_outbox_use_only_authorized_assignments(self):
        server = self.configure()
        person = self.add_person("Анна", "anna@example.org")
        outsider = self.add_person("Денис", "denis@example.org")
        point = self.point(server, "Арбат", [person], 1)
        api = self.client.get("/api/dashboard").get_data(as_text=True)
        self.assertNotIn("fixture-smtp-secret", api)
        self.assertNotIn("fixture-iiko-secret", api)
        self.assertNotIn('"secret"', api)
        self.assertNotIn(b"fixture-smtp-secret", self.db.path.read_bytes())
        self.assertEqual(self.client.post("/api/smtp/test", json={"email": "anna@example.org"}).status_code, 403)
        self.write("POST", "/smtp/test", {"email": "invalid@"}, 400)
        self.write("POST", f"/points/{point}/send", {"people": [outsider]}, 400)
        letter = self.write("POST", f"/points/{point}/preview", {"note": "Пилот"})
        self.assertIn("Пилот", letter["body"])
        self.write("POST", f"/points/{point}/send", {"people": [person], "note": "Пилот"}, 202)
        test = self.write("POST", "/smtp/test", {"email": "demo@example.org"}, 202)
        asyncio.run(self.service.deliver())
        self.assertEqual([message[0] for message in self.smtp.messages], ["anna@example.org", "demo@example.org"])
        self.assertEqual(self.db.delivery(test["id"])["status"], "sent")
        self.assertEqual(self.smtp.messages[0][3], "fixture-smtp-secret")
        queued = self.write("POST", f"/points/{point}/send", {"people": [person]}, 202)["ids"][0]
        self.write("PUT", f"/people/{person}", {"name": "Анна", "email": "anna@example.org", "points": []})
        asyncio.run(self.service.deliver())
        self.assertEqual(self.db.delivery(queued)["status"], "cancelled")
        self.assertEqual(len(self.smtp.messages), 2)

    def test_retry_keeps_sent_recipients_and_rechecks_changed_assignments(self):
        server = self.configure()
        good = self.add_person("Анна", "anna@example.org")
        bad = self.add_person("Ольга", "olga@example.org")
        point = self.point(server, "Арбат", [good, bad], 1)
        self.write("PUT", "/monitor", {"enabled": True})
        self.smtp.rejected.add("olga@example.org")
        self.current = self.current.replace(minute=15)
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        results = {record["recipient"]: record["status"] for record in self.db.history()}
        self.assertEqual(results, {"anna@example.org": "sent", "olga@example.org": "queued"})
        self.write("PUT", f"/people/{bad}", {"name": "Ольга", "email": "olga@example.org", "points": []})
        self.current = self.current.replace(minute=16)
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        results = {record["recipient"]: record["status"] for record in self.db.history()}
        self.assertEqual(results, {"anna@example.org": "sent", "olga@example.org": "cancelled"})
        self.assertEqual(len(self.smtp.messages), 1)

    def test_starttls_authenticates_after_tls_and_sends_standard_message(self):
        cfg = {"host": "smtp.example.org", "port": 587, "security": "starttls", "login": "alerts@example.org",
               "sender": "alerts@example.org", "sender_name": "Контроль открытия"}
        with patch("shiftbot.web.mail.smtplib.SMTP") as smtp:
            message_id = Mailer().send(cfg, "test-credential", "tom@example.org", "Проверка", "Тестовое письмо.", key=1)
            methods = [call[0] for call in smtp.return_value.method_calls]
            self.assertLess(methods.index("starttls"), methods.index("login"))
            message = smtp.return_value.send_message.call_args[0][0]
            self.assertEqual(str(message["To"]), "tom@example.org")
            self.assertIn("alerts@example.org", str(message["From"]))
            self.assertEqual(message_id, str(message["Message-ID"]))

    def test_imap_settings_and_receipt_of_specific_test_letter(self):
        self.configure()
        self.service.start()
        self.addCleanup(self.service.close)
        self.write("POST", "/imap/probe", {}, 400)
        config = {"host": "imap.example.org", "port": 993, "security": "ssl", "login": "alerts@example.org",
                  "email": "alerts@example.org", "password": "fixture-imap-secret"}
        self.assertEqual(self.client.put("/api/imap", json=config).status_code, 403)
        self.write("PUT", "/imap", config | {"security": "plain"}, 400)
        self.write("PUT", "/imap", config)
        self.write("PUT", "/imap", config | {"host": "other.example.org", "password": ""}, 400)
        self.imap.error = MailError("Папка «Входящие» недоступна по IMAP.")
        self.write("POST", "/imap/probe", {}, 502)
        self.assertFalse(self.service.snapshot()["imap"]["health"]["ok"])
        self.imap.error = None
        self.write("POST", "/imap/probe", {})
        overview = self.client.get("/api/dashboard")
        self.assertTrue(overview.get_json()["imap"]["health"]["ok"])
        self.assertNotIn(b"fixture-imap-secret", overview.data)
        self.assertNotIn(b"fixture-imap-secret", self.db.path.read_bytes())
        test = self.write("POST", "/smtp/test", {"email": config["email"]}, 202)["id"]
        other = self.write("POST", "/smtp/test", {"email": "other@example.org"}, 202)["id"]
        self.service.call(self.service.deliver)
        self.assertTrue(self.client.get(f"/api/history/{test}").get_json()["can_check_imap"])
        self.assertFalse(self.client.get(f"/api/history/{other}").get_json()["can_check_imap"])
        self.write("POST", f"/history/{other}/imap", {}, 400)
        self.imap.received.add(f"<test-{other}@example.org>")
        self.assertEqual(self.write("POST", f"/history/{test}/imap", {}), {"found": False})
        self.imap.received.add(f"<test-{test}@example.org>")
        self.assertEqual(self.write("POST", f"/history/{test}/imap", {}), {"found": True})
        self.assertEqual(self.db.delivery(test)["status"], "sent")

    def test_imap_starttls_search_opens_inbox_readonly(self):
        config = {"host": "imap.example.org", "port": 143, "security": "starttls", "login": "alerts@example.org"}
        imap_class = imaplib.IMAP4
        with patch("shiftbot.web.mail.imaplib.IMAP4", error=imap_class.error, abort=imap_class.abort) as imap:
            connection = imap.return_value
            connection.select.return_value = ("OK", [b"3"])
            connection.search.return_value = ("OK", [b"2"])
            self.assertTrue(Mailbox().contains(config, "app-password", "<test@example.org>"))
            self.assertEqual([call[0] for call in connection.method_calls], ["starttls", "login", "select", "search", "logout"])
            self.assertTrue(connection.starttls.call_args.kwargs["ssl_context"].check_hostname)
            connection.select.assert_called_once_with("INBOX", readonly=True)
            connection.search.assert_called_once_with(None, "HEADER", "Message-ID", '"<test@example.org>"')
            connection.reset_mock()
            connection.starttls.side_effect = imap_class.error("fixture server text")
            with self.assertRaisesRegex(MailError, "STARTTLS"):
                Mailbox().probe(config, "app-password")
            connection.login.assert_not_called()

    def test_upgrade_keeps_letters_without_message_id(self):
        self.configure()
        test = self.service.queue_test("alerts@example.org")
        self.db.finish(test, "sent", 1)
        with self.db.connection() as db:
            db.execute("ALTER TABLE deliveries DROP COLUMN message_id")
        upgraded = Database(self.db.path)
        self.assertEqual(upgraded.delivery(test)["status"], "sent")
        self.assertIsNone(upgraded.delivery(test)["message_id"])

    def test_statistics_uses_the_latest_saved_result_for_each_point_and_day(self):
        server = self.configure()
        arbat = self.point(server, "Арбат", [], 1)
        sokol = self.point(server, "Сокол", [], 2)

        def save(point, age, status, opened_minute=None):
            scheduled = self.current.replace(minute=0) - timedelta(days=age)
            self.db.save_check(point, scheduled.date().isoformat(), {
                "status": status, "deadline": scheduled.isoformat(),
                "opened_at": None if opened_minute is None else (scheduled + timedelta(minutes=opened_minute)).isoformat(),
            })

        save(arbat, 0, "not_open")
        save(arbat, 0, "late_open", 7)
        save(sokol, 0, "api_error")
        save(arbat, 1, "on_time", -5)
        save(sokol, 1, "waiting")
        save(arbat, 2, "late_open", 3)
        save(sokol, 2, "not_open")
        save(sokol, 3, "day_off")
        save(arbat, 7, "on_time", -10)
        response = self.client.get("/api/statistics?days=7")
        self.assertEqual(response.status_code, 200)
        report = response.get_json()
        self.assertEqual(len(report["days"]), 7)
        self.assertEqual(report["from_date"], "2026-11-12")
        self.assertEqual(report["totals"], {"on_time": 1, "late_open": 2, "not_open": 1, "api_error": 1,
            "confirmed": 4, "on_time_percent": 25.0, "average_delay_seconds": 300})
        self.assertEqual(report["days"][-1]["late_open"], 1)
        self.assertEqual(report["days"][-1]["api_error"], 1)
        filtered = self.client.get(f"/api/statistics?days=1&point={arbat}").get_json()
        self.assertEqual([point["name"] for point in filtered["points"]], ["Арбат"])
        self.assertEqual(filtered["totals"]["average_delay_seconds"], 420)
        details = self.client.get("/api/statistics/day/2026-11-18").get_json()
        self.assertEqual(details["points"][0]["opened_at"], "2026-11-18T09:07:00+03:00")
        self.assertEqual(details["points"][1]["status"], "api_error")
        self.assertEqual(self.client.get("/api/statistics?days=91").status_code, 400)
        self.assertEqual(self.client.get("/api/statistics/day/2026-11-19").status_code, 400)

    def test_check_waits_fifteen_minutes_and_sends_both_alerts_to_their_assignees(self):
        server = self.configure()
        person = self.add_person("Анна", "anna@example.org")
        other = self.add_person("Ольга", "olga@example.org")
        self.add_person("Без назначения", "unassigned@example.org")
        timely = self.point(server, "Вовремя", [person], 1)
        late = self.point(server, "Поздно", [other], 2)
        missing = self.point(server, "Закрыта", [person], 3)
        self.write("PUT", "/monitor", {"enabled": True, "inclusive": True})
        self.db.save_setting("monitor", {**self.db.preferences(), "delay_seconds": 3000})
        self.shifts["Вовремя"] = [Shift(1, self.current.replace(minute=1))]
        self.shifts["Поздно"] = [Shift(1, self.current.replace(minute=7))]
        self.current = self.current.replace(minute=14, second=59)
        self.assertEqual(asyncio.run(self.service.check()), 0)
        self.assertEqual(asyncio.run(self.service.check(force=True)), 0)
        self.assertEqual(self.shift_requests, [])
        asyncio.run(self.service.deliver())
        self.assertEqual(self.smtp.messages, [])
        self.current = self.current.replace(minute=15, second=0)
        self.assertEqual(asyncio.run(self.service.check()), 3)
        asyncio.run(self.service.deliver())
        checks = self.db.checks("2026-11-18")
        self.assertEqual(checks[timely]["status"], "on_time")
        self.assertEqual(checks[late]["status"], "late_open")
        self.assertEqual(checks[missing]["status"], "not_open")
        self.assertEqual(len(self.smtp.messages), 2)
        messages = {email: (subject, body) for email, subject, body, _ in self.smtp.messages}
        self.assertEqual(set(messages), {"anna@example.org", "olga@example.org"})
        self.assertIn("Смена не открыта · Закрыта", messages["anna@example.org"][0])
        self.assertIn("Смена открыта с опозданием · Поздно", messages["olga@example.org"][0])
        self.assertIn("09:07:00", messages["olga@example.org"][1])

    def test_manual_and_connection_checks_before_cutoff_do_not_read_shifts(self):
        server = self.configure()
        point = self.point(server, "Арбат", [], 1)
        self.service.start()
        self.addCleanup(self.service.close)
        self.assertEqual(self.write("POST", f"/servers/{server}/probe", {}), {"ok": True})
        self.assertEqual(self.write("POST", "/check", {"point": point})["checked"], 0)
        self.assertEqual(self.probes, 1)
        self.assertEqual(self.shift_requests, [])
        self.current = self.current.replace(minute=15)
        self.assertEqual(self.write("POST", "/check", {"point": point})["checked"], 1)
        self.assertEqual(self.shift_requests, ["Арбат"])

    def test_queued_letter_is_cancelled_if_timely_opening_is_confirmed_before_sending(self):
        server = self.configure()
        person = self.add_person("Анна", "anna@example.org")
        self.point(server, "Арбат", [person], 1)
        self.write("PUT", "/monitor", {"enabled": True})
        self.current = self.current.replace(minute=15)
        asyncio.run(self.service.check())
        job = self.db.queued(self.current.isoformat())[0]
        self.db.enqueue([
            {**job, "event_key": job["event_key"] + "/old", "outcome": "late_open", "revision": "old-policy"},
            {**job, "event_key": job["event_key"] + "/followup", "kind": "followup", "outcome": "late_open"},
        ])
        self.current = self.current.replace(minute=16)
        self.shifts["Арбат"] = [Shift(1, self.current.replace(hour=8, minute=59))]
        asyncio.run(self.service.check(force=True))
        asyncio.run(self.service.deliver())
        self.assertEqual(self.smtp.messages, [])
        self.assertEqual([item["status"] for item in self.db.history()], ["cancelled"] * 3)

    def test_queued_alert_uses_latest_opening_on_smtp_retry(self):
        server = self.configure()
        person = self.add_person("Анна", "anna@example.org")
        self.point(server, "Арбат", [person], 1)
        self.write("PUT", "/monitor", {"enabled": True})
        self.current = self.current.replace(minute=15)
        self.smtp.rejected.add("anna@example.org")
        asyncio.run(self.service.check())
        asyncio.run(self.service.deliver())
        job_id = self.db.history()[0]["id"]
        self.assertEqual(self.db.delivery(job_id)["outcome"], "not_open")
        self.assertEqual(self.db.delivery(job_id)["status"], "queued")

        self.current = self.current.replace(minute=16)
        self.shifts["Арбат"] = [Shift(1, self.current.replace(minute=15, second=30))]
        self.smtp.rejected.clear()
        for _ in range(2):
            asyncio.run(self.service.check())
            asyncio.run(self.service.deliver())
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertIn("Смена открыта с опозданием", self.smtp.messages[0][1])
        self.assertIn("09:15:30", self.smtp.messages[0][2])
        self.assertEqual(len(self.db.history()), 1)
        job = self.db.delivery(job_id)
        self.assertEqual((job["status"], job["outcome"], job["attempts"]), ("sent", "late_open", 2))

    def test_previously_confirmed_late_opening_can_alert_without_another_iiko_request(self):
        server = self.configure()
        person = self.add_person("Анна", "anna@example.org")
        self.point(server, "Арбат", [person], 1)
        self.current = self.current.replace(minute=15)
        self.shifts["Арбат"] = [Shift(1, self.current.replace(minute=7))]
        self.assertEqual(asyncio.run(self.service.check(force=True)), 1)
        self.assertEqual(self.db.history(), [])
        self.write("PUT", "/monitor", {"enabled": True})
        self.assertEqual(asyncio.run(self.service.check()), 0)
        asyncio.run(self.service.deliver())
        self.assertEqual(self.shift_requests, ["Арбат"])
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertIn("Смена открыта с опозданием", self.smtp.messages[0][1])
