from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .settings import InputError, identifier


DEFAULTS = {"enabled": False, "poll_seconds": 30, "inclusive": False}
ENTITIES = {"servers", "points", "people"}


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS servers (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS points (
                    id TEXT PRIMARY KEY, server TEXT NOT NULL REFERENCES servers(id), data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS people (
                    id TEXT PRIMARY KEY, email TEXT NOT NULL COLLATE NOCASE UNIQUE, data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS point_people (
                    point TEXT REFERENCES points(id) ON DELETE CASCADE,
                    person TEXT REFERENCES people(id) ON DELETE CASCADE,
                    PRIMARY KEY (point,person)
                );
                CREATE TABLE IF NOT EXISTS duties (
                    id TEXT PRIMARY KEY, person TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                    start TEXT NOT NULL, end TEXT NOT NULL, CHECK (start <= end)
                );
                CREATE INDEX IF NOT EXISTS duties_period ON duties(end, start, person);
                CREATE TABLE IF NOT EXISTS duty_points (
                    duty TEXT NOT NULL REFERENCES duties(id) ON DELETE CASCADE,
                    point TEXT NOT NULL REFERENCES points(id) ON DELETE CASCADE,
                    PRIMARY KEY (duty,point)
                );
                CREATE INDEX IF NOT EXISTS duty_points_point ON duty_points(point);
                CREATE TABLE IF NOT EXISTS checks (
                    point TEXT REFERENCES points(id) ON DELETE CASCADE,
                    day TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (point,day)
                );
                CREATE INDEX IF NOT EXISTS checks_day ON checks(day);
                CREATE TABLE IF NOT EXISTS deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT UNIQUE, point TEXT,
                    point_name TEXT NOT NULL, day TEXT, kind TEXT NOT NULL, outcome TEXT,
                    recipient TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
                    created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT, delivered_at TEXT,
                    error TEXT, revision TEXT, message_id TEXT
                );
                CREATE INDEX IF NOT EXISTS deliveries_ready ON deliveries(status,retry_at,id);
            """)
            db.executescript(Path(__file__).with_name("workspace.sql").read_text(encoding="utf-8"))
            db.execute("BEGIN IMMEDIATE")
            migrations = {
                "duties": {"all_points": "INTEGER NOT NULL DEFAULT 1 CHECK(all_points IN (0,1))"},
                "deliveries": {"message_id": "TEXT"},
                "employees": {"login_enabled": "INTEGER NOT NULL DEFAULT 1 CHECK(login_enabled IN (0,1))"},
                "articles": {
                    "kind": "TEXT NOT NULL DEFAULT 'article' CHECK(kind IN ('section','article'))",
                    "html": "TEXT",
                    "archive_root": "TEXT REFERENCES articles(id)",
                },
                "assets": {
                    "service_months": "INTEGER CHECK(service_months BETWEEN 1 AND 600)",
                    "service_revision": "INTEGER NOT NULL DEFAULT 0",
                    "purchased_on": "TEXT",
                    "warranty_months": "INTEGER CHECK(warranty_months BETWEEN 0 AND 600)",
                    "edit_revision": "INTEGER NOT NULL DEFAULT 0",
                },
            }
            for table, columns in migrations.items():
                existing = {column["name"] for column in db.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            self._migrate_asset_events(db)
            db.execute("""
                CREATE TABLE IF NOT EXISTS asset_acts (
                    event INTEGER PRIMARY KEY REFERENCES asset_events(id) ON DELETE CASCADE,
                    content BLOB NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS asset_event_edits (
                    id INTEGER PRIMARY KEY,
                    event INTEGER NOT NULL REFERENCES asset_events(id),
                    previous TEXT NOT NULL,
                    edited_at TEXT NOT NULL,
                    editor TEXT NOT NULL,
                    editor_name TEXT NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS asset_event_edits_event ON asset_event_edits(event,id)")

    @staticmethod
    def _migrate_asset_events(db):
        schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='asset_events'").fetchone()
        previous_schema = schema and "'write_off'" not in schema["sql"]
        if previous_schema:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(asset_events)")}
            location = "location" if "location" in columns else "''"
            db.execute("ALTER TABLE asset_events RENAME TO asset_events_previous")
        db.execute(Path(__file__).with_name("asset_events.sql").read_text(encoding="utf-8"))
        if previous_schema:
            db.execute(f"""
                INSERT INTO asset_events(id,asset,action,state,employee,employee_name,day,recorded_at,actor,actor_name,note,location)
                SELECT id,asset,action,state,employee,employee_name,day,recorded_at,actor,actor_name,note,{location}
                FROM asset_events_previous
            """)
            db.execute("DROP TABLE asset_events_previous")
        db.execute("CREATE INDEX IF NOT EXISTS asset_events_asset ON asset_events(asset,id)")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _entry(row):
        return {**json.loads(row["data"]), "id": row["id"]} if row else None

    def get_setting(self, key: str, default=None):
        with self.connection() as db:
            row = db.execute("SELECT data FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def save_setting(self, key: str, value):
        with self.connection() as db:
            db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
                       (key, json.dumps(value)))

    def preferences(self):
        saved = self.get_setting("monitor", {})
        return {key: saved.get(key, default) for key, default in DEFAULTS.items()}

    def get(self, entity: str, item_id: str) -> dict | None:
        if entity not in ENTITIES:
            raise ValueError("Unexpected entity")
        with self.connection() as db:
            return self._entry(db.execute(f"SELECT id,data FROM {entity} WHERE id=?", (item_id,)).fetchone())

    def list(self, entity: str) -> list[dict]:
        if entity not in ENTITIES:
            raise ValueError("Unexpected entity")
        with self.connection() as db:
            values = [self._entry(row) for row in db.execute(f"SELECT id,data FROM {entity}")]
        return sorted(values, key=lambda value: (value["name"].casefold(), value["id"]))

    def links(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        with self.connection() as db:
            for row in db.execute("SELECT point, person FROM point_people ORDER BY point,person"):
                result.setdefault(row[0], []).append(row[1])
        return result

    @staticmethod
    def _duties(db, start=None, end=None) -> list[dict]:
        # None covers the whole network, including points created later.
        query = """SELECT d.*, dp.point FROM duties d LEFT JOIN duty_points dp ON dp.duty=d.id"""
        if start is not None:
            query += " WHERE d.end>=? AND d.start<=?"
        rows = db.execute(query + " ORDER BY d.start,d.end,d.id,dp.point", (start, end) if start else ())
        duties = {}
        for row in rows:
            if row["id"] not in duties:
                duties[row["id"]] = {"id": row["id"], "person": row["person"], "start": row["start"],
                                     "end": row["end"], "points": None if row["all_points"] else []}
            if row["point"] is not None and not row["all_points"]:
                duties[row["id"]]["points"].append(row["point"])
        return list(duties.values())

    def duties(self) -> list[dict]:
        with self.connection() as db:
            return self._duties(db)

    def save_duties(self, values: list[dict], item_id: str | None = None) -> list[str]:
        if not values or (item_id and len(values) != 1):
            raise InputError("Редактируйте одно назначение за раз.")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = self._duties(db, values[0]["start"], values[0]["end"])
            point_ids = {row[0] for row in db.execute("SELECT id FROM points")}
            ids = []
            for value in values:
                person = self._entry(db.execute("SELECT id,data FROM people WHERE id=?", (value["person"],)).fetchone())
                if not person or not person["active"]:
                    raise InputError("Выберите активного получателя.")
                if item_id and "points" not in value:
                    previous = db.execute("SELECT all_points FROM duties WHERE id=?", (item_id,)).fetchone()
                    if previous and not previous["all_points"]:
                        raise InputError("Обновите страницу и выберите магазины дежурного.")
                points = value.get("points")
                if points is not None and (not points or not point_ids.issuperset(points)):
                    raise InputError("Проверьте выбранные магазины. Возможно, точка была удалена.")
                for other in existing:
                    if other["id"] == item_id or other["person"] != person["id"]:
                        continue
                    if points is None or other["points"] is None or not set(points).isdisjoint(other["points"]):
                        raise InputError(f'{person["name"]} уже дежурит по этим магазинам в выбранные даты.')
                key = item_id or identifier()
                params = {**value, "id": key, "all_points": int(points is None)}
                if item_id:
                    if not db.execute("""UPDATE duties SET person=:person,start=:start,end=:end,all_points=:all_points
                                         WHERE id=:id""", params).rowcount:
                        raise InputError("Дежурство уже удалено. Обновите список.")
                    db.execute("DELETE FROM duty_points WHERE duty=?", (key,))
                else:
                    db.execute("""INSERT INTO duties (id,person,start,end,all_points)
                                  VALUES (:id,:person,:start,:end,:all_points)""", params)
                if points:
                    db.executemany("INSERT INTO duty_points (duty,point) VALUES (?,?)", ((key, p) for p in points))
                existing.append({**value, "id": key, "points": points})
                ids.append(key)
        return ids

    def delete_duty(self, item_id: str):
        with self.connection() as db:
            db.execute("DELETE FROM duties WHERE id=?", (item_id,))

    def targets(self, point: str, *, auto_day: str | None = None) -> list[dict]:
        with self.connection() as db:
            people = [self._entry(row) for row in db.execute("""
                WITH duty AS (
                    SELECT person FROM duties d WHERE ? BETWEEN start AND end AND
                        (d.all_points=1 OR EXISTS (SELECT 1 FROM duty_points WHERE duty=d.id AND point=?))
                )
                SELECT id,data FROM people WHERE id IN (
                    SELECT person FROM duty
                    UNION ALL
                    SELECT person FROM point_people WHERE point=? AND NOT EXISTS (SELECT 1 FROM duty)
                ) ORDER BY email""", (auto_day, point, point))]
        return [person for person in people if person["active"]]

    @staticmethod
    def _check_duties(db, person: str, today: str):
        if db.execute("SELECT 1 FROM duties WHERE person=? AND end>=?", (person, today)).fetchone():
            raise InputError("Сначала переназначьте или удалите текущие и будущие дежурства этого получателя.")

    def save(self, entity: str, value: dict, item_id: str | None = None, links: list[str] | None = None,
             *, today: str = "") -> str:
        if entity not in ENTITIES:
            raise ValueError("Unexpected entity")
        is_update = item_id is not None
        item_id = item_id or identifier()
        columns = {"servers": (), "points": ("server",), "people": ("email",)}[entity]
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if is_update and db.execute(f"SELECT 1 FROM {entity} WHERE id=?", (item_id,)).fetchone() is None:
                raise InputError("Запись была удалена. Обновите список.")
            if is_update and entity == "people" and not value["active"]:
                self._check_duties(db, item_id, today)
            if entity == "points":
                existing = db.execute("SELECT data FROM points WHERE server=? AND id<>?", (value["server"], item_id))
                scope = (value["department_id"], value["group_id"], set(value["registers"]))
                for row in existing:
                    point = json.loads(row[0])
                    if scope == (point["department_id"], point["group_id"], set(point["registers"])):
                        raise InputError("Точка с тем же предприятием и фильтром касс уже добавлена.")
            values = (item_id, json.dumps(value), *(value[column] for column in columns))
            if is_update:
                updates = ",".join(f"{column}=?" for column in ("data", *columns))
                db.execute(f"UPDATE {entity} SET {updates} WHERE id=?", (*values[1:], item_id))
            else:
                placeholders = ",".join("?" for _ in values)
                db.execute(f"INSERT INTO {entity} ({','.join(('id','data',*columns))}) VALUES ({placeholders})", values)
            if links is not None and entity == "points":
                db.execute("DELETE FROM point_people WHERE point=?", (item_id,))
                db.executemany("INSERT INTO point_people VALUES (?,?)", ((item_id, person) for person in links))
            if links is not None and entity == "people":
                db.execute("DELETE FROM point_people WHERE person=?", (item_id,))
                db.executemany("INSERT INTO point_people VALUES (?,?)", ((point, item_id) for point in links))
        return item_id

    def delete(self, entity: str, item_id: str, *, today: str = ""):
        if entity not in ENTITIES:
            raise ValueError("Unexpected entity")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if entity == "people":
                self._check_duties(db, item_id, today)
            if entity == "servers" and db.execute("SELECT 1 FROM points WHERE server=?", (item_id,)).fetchone():
                raise InputError("Сначала перенесите точки на другое подключение.")
            db.execute(f"DELETE FROM {entity} WHERE id=?", (item_id,))
            if entity == "points":
                db.execute("""DELETE FROM duties WHERE all_points=0 AND
                              NOT EXISTS (SELECT 1 FROM duty_points WHERE duty=duties.id)""")

    def checks(self, day: str) -> dict[str, dict]:
        with self.connection() as db:
            return {row[0]: json.loads(row[1]) for row in db.execute(
                "SELECT point,data FROM checks WHERE day=?", (day,))}

    def check_history(self, first: str, last: str, point: str | None = None):
        query = "SELECT point,day,data FROM checks WHERE day BETWEEN ? AND ?"
        params = (first, last)
        if point is not None:
            query += " AND point=?"
            params += (point,)
        with self.connection() as db:
            return [(row["point"], row["day"], json.loads(row["data"])) for row in db.execute(query, params)]

    def save_check(self, point: str, day: str, value: dict):
        with self.connection() as db:
            db.execute("INSERT INTO checks VALUES (?,?,?) ON CONFLICT(point,day) DO UPDATE SET data=excluded.data",
                       (point, day, json.dumps(value)))

    def enqueue(self, jobs: list[dict]) -> list[int]:
        ids = []
        with self.connection() as db:
            for job in jobs:
                result = db.execute("""
                    INSERT INTO deliveries
                        (event_key,point,point_name,day,kind,outcome,recipient,subject,body,created_at,revision)
                    VALUES (:event_key,:point,:point_name,:day,:kind,:outcome,:recipient,:subject,:body,:created_at,:revision)
                    ON CONFLICT(event_key) DO UPDATE SET
                        status='queued', outcome=excluded.outcome, subject=excluded.subject, body=excluded.body,
                        revision=excluded.revision, attempts=0, retry_at=NULL, error=NULL
                    WHERE deliveries.status='cancelled' OR (
                        deliveries.status IN ('queued','failed') AND deliveries.revision IS NOT excluded.revision
                    )
                    RETURNING id
                """, job).fetchone()
                if result:
                    ids.append(result[0])
        return ids

    def queued(self, when: str, limit: int = 20) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM deliveries WHERE status='queued' AND (retry_at IS NULL OR retry_at<=?) ORDER BY id LIMIT ?",
                (when, limit))]

    def finish(self, job_id: int, status: str, attempts: int, *, error=None, retry_at=None, delivered_at=None,
               message_id=None):
        with self.connection() as db:
            db.execute("UPDATE deliveries SET status=?,attempts=?,error=?,retry_at=?,delivered_at=?,message_id=? WHERE id=?",
                       (status, attempts, error, retry_at, delivered_at, message_id, job_id))

    def refresh_letter(self, job_id: int, outcome: str, subject: str, body: str):
        with self.connection() as db:
            db.execute("UPDATE deliveries SET outcome=?,subject=?,body=? WHERE id=? AND status='queued'",
                       (outcome, subject, body, job_id))

    def retry(self, job_id: int) -> bool:
        with self.connection() as db:
            return bool(db.execute("UPDATE deliveries SET status='queued',retry_at=NULL,error=NULL "
                                   "WHERE id=? AND status='failed'", (job_id,)).rowcount)

    def history(self, limit: int = 200) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,point_name,kind,recipient,subject,status,attempts,created_at,delivered_at,error FROM deliveries ORDER BY id DESC LIMIT ?",
                (limit,))]

    def delivery(self, job_id: int) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None
