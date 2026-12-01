"""SQLite persistence for search attempts, immutable pages, and PDF state."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from .settings import CNKI_INTERACTIONS


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


LIBRARY_FIELDS = "version_id,title,doi,provider,status,updated_at,filename,sha256,page_count"


class Store:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, config TEXT NOT NULL, created_at TEXT NOT NULL,
                    status TEXT NOT NULL, stop_reason TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS plans (
                    id TEXT PRIMARY KEY, request TEXT NOT NULL, brief TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workbench_settings (
                    id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, settings TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
                    provider TEXT NOT NULL, query TEXT NOT NULL, start_year INTEGER NOT NULL,
                    end_year INTEGER NOT NULL, cursor TEXT, reason TEXT NOT NULL,
                    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                    request_url TEXT NOT NULL DEFAULT '', next_cursor TEXT, raw BLOB,
                    added INTEGER NOT NULL DEFAULT 0, coverage_after TEXT
                );
                CREATE INDEX IF NOT EXISTS attempts_run ON attempts(run_id, id);
                CREATE TABLE IF NOT EXISTS sightings (
                    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
                    ordinal INTEGER NOT NULL, record TEXT NOT NULL,
                    PRIMARY KEY (attempt_id, ordinal)
                );
                CREATE TABLE IF NOT EXISTS pdfs (
                    run_id TEXT NOT NULL REFERENCES runs(id), version_id TEXT NOT NULL,
                    info TEXT NOT NULL, PRIMARY KEY(run_id, version_id)
                );
                CREATE TABLE IF NOT EXISTS bibliographic_verifications (
                    run_id TEXT NOT NULL REFERENCES runs(id), version_id TEXT NOT NULL,
                    receipt TEXT NOT NULL, PRIMARY KEY(run_id, version_id)
                );
                CREATE TABLE IF NOT EXISTS library_items (
                    run_id TEXT NOT NULL REFERENCES runs(id), version_id TEXT NOT NULL,
                    title TEXT NOT NULL, doi TEXT NOT NULL, provider TEXT NOT NULL,
                    status TEXT NOT NULL, updated_at TEXT NOT NULL,
                    filename TEXT, sha256 TEXT, page_count INTEGER, pdf BLOB,
                    PRIMARY KEY(run_id, version_id)
                );
                CREATE TABLE IF NOT EXISTS research_state (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id), phase TEXT NOT NULL DEFAULT 'understanding',
                    model TEXT, model_used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS research_plans (
                    run_id TEXT NOT NULL REFERENCES runs(id), revision INTEGER NOT NULL, plan TEXT NOT NULL,
                    PRIMARY KEY(run_id, revision)
                );
                CREATE TABLE IF NOT EXISTS research_references (
                    run_id TEXT NOT NULL REFERENCES runs(id), url TEXT NOT NULL, record TEXT NOT NULL,
                    PRIMARY KEY (run_id, url)
                );
                CREATE TABLE IF NOT EXISTS research_rounds (
                    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
                    number INTEGER NOT NULL, decision TEXT NOT NULL, result TEXT,
                    attempt_id INTEGER REFERENCES attempts(id), created_at TEXT NOT NULL,
                    UNIQUE(run_id, number)
                );
                CREATE TABLE IF NOT EXISTS research_source_tasks (
                    round_id INTEGER NOT NULL REFERENCES research_rounds(id),
                    ordinal INTEGER NOT NULL, task TEXT NOT NULL,
                    attempt_id INTEGER REFERENCES attempts(id), metadata TEXT, assessment TEXT,
                    PRIMARY KEY(round_id, ordinal)
                );
                CREATE TABLE IF NOT EXISTS research_pdf_tasks (
                    round_id INTEGER NOT NULL REFERENCES research_rounds(id),
                    ordinal INTEGER NOT NULL, task TEXT NOT NULL, result TEXT,
                    PRIMARY KEY(round_id, ordinal)
                );
            """)
        with self.connection(write=True) as db:
            attempt_columns = {row["name"] for row in db.execute("PRAGMA table_info(attempts)")}
            if "coverage_after" not in attempt_columns:
                db.execute("ALTER TABLE attempts ADD COLUMN coverage_after TEXT")

    @contextmanager
    def connection(self, *, write: bool = False):
        db = sqlite3.connect(self.directory / "harvest.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def recover(self):
        with self.connection(write=True) as db:
            db.execute("UPDATE attempts SET status='interrupted' WHERE status='running'")
            db.execute("""UPDATE runs SET status='interrupted', stop_reason='服务重启，可恢复'
                         WHERE status IN ('queued', 'running')""")

    def settings(self, defaults: dict) -> tuple[int, dict]:
        with self.connection() as db:
            row = db.execute("SELECT revision, settings FROM workbench_settings WHERE id=1").fetchone()
        return (row["revision"], {**defaults, **json.loads(row["settings"])}) if row else (0, defaults)

    def save_settings(self, expected_revision: int, values: dict) -> int | None:
        with self.connection(write=True) as db:
            row = db.execute("SELECT revision FROM workbench_settings WHERE id=1").fetchone()
            if expected_revision != (row["revision"] if row else 0):
                return None
            revision = expected_revision + 1
            db.execute("""INSERT INTO workbench_settings (id, revision, settings) VALUES (1, ?, ?)
                          ON CONFLICT(id) DO UPDATE SET revision=excluded.revision, settings=excluded.settings""",
                       (revision, json.dumps(values)))
        return revision

    def create(self, config: dict) -> str:
        run_id = uuid.uuid4().hex
        with self.connection(write=True) as db:
            db.execute("INSERT INTO runs (id, config, created_at, status) VALUES (?, ?, ?, 'queued')",
                       (run_id, json.dumps(config), now()))
            if config.get("workflow") == "research":
                db.execute("INSERT INTO research_state(run_id,model) VALUES (?,?)", (run_id, config["model"]))
        return run_id

    def create_plan(self, request: dict, brief: dict) -> dict:
        plan = {**brief, "id": uuid.uuid4().hex}
        with self.connection(write=True) as db:
            db.execute("INSERT INTO plans VALUES (?, ?, ?)",
                       (plan["id"], json.dumps(request), json.dumps(plan)))
        return plan

    def read_plan(self, plan_id: str) -> tuple[dict, dict] | None:
        with self.connection() as db:
            row = db.execute("SELECT request, brief FROM plans WHERE id=?", (plan_id,)).fetchone()
        return (json.loads(row["request"]), json.loads(row["brief"])) if row else None

    @staticmethod
    def _run(row) -> dict:
        run = dict(row)
        run.update(json.loads(run.pop("config")))
        return run

    def list_runs(self) -> list[dict]:
        with self.connection() as db:
            return [self._run(row) for row in
                    db.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT 50")]

    def inspect(self, run_id: str, *, include_research: bool = False) -> tuple:
        with self.connection() as db:
            original = self._inspect(db, run_id)
            if include_research and original[0].get("workflow") == "research":
                return self._inspect_research(db, run_id, original)
            return original

    def inspect_research(self, run_id: str) -> tuple:
        with self.connection() as db:
            return self._inspect_research(db, run_id, self._inspect(db, run_id))

    @staticmethod
    def _inspect_research(db: sqlite3.Connection, run_id: str, original: tuple) -> tuple:
        state = db.execute("SELECT phase,model,model_used FROM research_state WHERE run_id=?", (run_id,)).fetchone()
        if state is None:
            raise KeyError(run_id)
        plan = db.execute("""SELECT revision,plan FROM research_plans WHERE run_id=?
                           ORDER BY revision DESC LIMIT 1""", (run_id,)).fetchone()
        pdf_tasks = {}
        for child in db.execute("""SELECT t.round_id,t.ordinal,t.task,t.result FROM research_pdf_tasks t
                                   JOIN research_rounds r ON r.id=t.round_id
                                   WHERE r.run_id=? ORDER BY t.round_id,t.ordinal""", (run_id,)):
            pdf_tasks.setdefault(child["round_id"], []).append({
                "ordinal": child["ordinal"], "task": json.loads(child["task"]),
                "result": json.loads(child["result"]) if child["result"] is not None else None,
            })
        rounds = []
        for row in db.execute("""SELECT id,number,decision,result,attempt_id,created_at FROM research_rounds
                                 WHERE run_id=? ORDER BY number""", (run_id,)):
            item = dict(row)
            item.update(json.loads(item.pop("decision")))
            item["result"] = json.loads(item["result"]) if item["result"] is not None else None
            if item["id"] in pdf_tasks:
                item["pdf_tasks"] = pdf_tasks[item["id"]]
            if item["action"]["type"] == "search_batch":
                item["source_tasks"] = []
                for child in db.execute("""SELECT ordinal,task,attempt_id,metadata,assessment
                                           FROM research_source_tasks WHERE round_id=? ORDER BY ordinal""",
                                        (item["id"],)):
                    task = dict(child)
                    for key in ("task", "metadata", "assessment"):
                        if task[key] is not None:
                            task[key] = json.loads(task[key])
                    item["source_tasks"].append(task)
            rounds.append(item)
        runtime = {**dict(state), "bibliographic_verifications": Store._bibliographic_verifications(db, run_id)}
        return (*original, runtime, plan["revision"] if plan else 0,
                json.loads(plan["plan"]) if plan else None, rounds)

    @staticmethod
    def _bibliographic_verifications(db, run_id: str) -> dict:
        return {row["version_id"]: json.loads(row["receipt"]) for row in db.execute(
            "SELECT version_id,receipt FROM bibliographic_verifications WHERE run_id=?", (run_id,)
        )}

    def bibliographic_verifications(self, run_id: str) -> dict:
        with self.connection() as db:
            return self._bibliographic_verifications(db, run_id)

    def save_bibliographic_verification(self, run_id: str, version_id: str, receipt: dict, *,
                                        replace: dict | None = None) -> bool:
        with self.connection(write=True) as db:
            result = db.execute("""INSERT INTO bibliographic_verifications(run_id,version_id,receipt) VALUES (?,?,?)
                                   ON CONFLICT(run_id,version_id) DO UPDATE SET receipt=excluded.receipt
                                   WHERE bibliographic_verifications.receipt=?""",
                                (run_id, version_id, json.dumps(receipt),
                                 json.dumps(replace) if replace is not None else None))
            return result.rowcount == 1

    @staticmethod
    def _inspect(db: sqlite3.Connection, run_id: str) -> tuple:
        row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        attempts = [dict(row) for row in db.execute("""
            SELECT id, provider, query, start_year, end_year, cursor, reason, status,
                   detail, request_url, next_cursor, added, coverage_after
            FROM attempts WHERE run_id=? ORDER BY id
        """, (run_id,))]
        for attempt in attempts:
            if saved := attempt["coverage_after"]:
                attempt["coverage_after"] = json.loads(saved)
        records = [
            json.loads(row["record"]) for row in db.execute("""
                SELECT s.record FROM sightings s JOIN attempts a ON s.attempt_id=a.id
                WHERE a.run_id=? ORDER BY s.attempt_id,s.ordinal
            """, (run_id,))
        ]
        records.extend(json.loads(item[0]) for item in db.execute(
            "SELECT record FROM research_references WHERE run_id=? ORDER BY url", (run_id,)
        ))
        pdfs = {
            row["version_id"]: json.loads(row["info"]) for row in
            db.execute("SELECT version_id, info FROM pdfs WHERE run_id=?", (run_id,))
        }
        return Store._run(row), attempts, records, pdfs

    def transition(self, run_id: str, before: str, after: str) -> bool:
        with self.connection(write=True) as db:
            result = db.execute("UPDATE runs SET status=?, stop_reason='' WHERE id=? AND status=?",
                                (after, run_id, before))
            return result.rowcount == 1

    def continue_evidence(self, run_id: str, references: list[tuple[dict, str]], publisher_budget: int,
                          model_allowance: int, *, expected_round: int) -> bool:
        with self.connection(write=True) as db:
            row = db.execute("SELECT status,config FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row or row["status"] != "partial":
                return False
            latest = db.execute("SELECT max(id) FROM research_rounds WHERE run_id=?", (run_id,)).fetchone()[0]
            config = json.loads(row["config"])
            if latest != expected_round or config.get("workflow") != "research" or config.get("mode") != "live":
                return False
            imported = []
            for record, version_id in references:
                changed = db.execute("INSERT INTO research_references VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                                     (run_id, record["url"], json.dumps(record)))
                if changed.rowcount:
                    imported.append(version_id)
            if config.get("evidence_only") and not imported:
                return False
            model_used = db.execute("SELECT model_used FROM research_state WHERE run_id=?", (run_id,)).fetchone()[0]
            config.update(evidence_only=True, publisher_budget=publisher_budget,
                          model_budget=max(config["model_budget"], model_used + model_allowance))
            db.execute("UPDATE runs SET status='queued', stop_reason='', config=? WHERE id=?", (json.dumps(config), run_id))
            db.execute("UPDATE research_state SET phase='assessing' WHERE run_id=?", (run_id,))
            if imported:
                decision = {"action": {"type": "add_references"}, "origin": "system", "screenings": [],
                            "assessments": [], "reason": "根据已核对的期刊条目补充出处。",
                            "observation": {"summary": "沿用上次采集的题录和证据覆盖。",
                                            "candidate_count": len(imported)}}
                result = {"status": "succeeded", "summary": f"补录 {len(imported)} 条可定位的期刊题录",
                          "candidates": imported, "candidate_count": len(imported)}
                db.execute("""INSERT INTO research_rounds(run_id,number,decision,result,created_at)
                              SELECT ?,count(*)+1,?,?,? FROM research_rounds WHERE run_id=?""",
                           (run_id, json.dumps(decision), json.dumps(result), now(), run_id))
            return True

    def finish(self, run_id: str, status: str, reason: str):
        with self.connection(write=True) as db:
            db.execute("UPDATE attempts SET status='interrupted' WHERE run_id=? AND status='running'",
                       (run_id,))
            db.execute("UPDATE runs SET status=?, stop_reason=? WHERE id=?", (status, reason, run_id))

    def save_research_plan(self, run_id: str, revision: int, plan: dict, *, initial: bool = False,
                           needs_review: bool = False) -> bool:
        with self.connection(write=True) as db:
            status = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
            if status is None or status[0] != ("running" if initial else "awaiting_plan"):
                return False
            current = db.execute("SELECT coalesce(max(revision),0) FROM research_plans WHERE run_id=?",
                                 (run_id,)).fetchone()[0]
            if current != revision:
                return False
            db.execute("INSERT INTO research_plans VALUES (?,?,?)", (run_id, revision + 1, json.dumps(plan)))
            if needs_review:
                db.execute("UPDATE runs SET status='awaiting_plan' WHERE id=?", (run_id,))
                db.execute("UPDATE research_state SET phase='review' WHERE run_id=?", (run_id,))
            return True

    def confirm_research_plan(self, run_id: str, revision: int) -> bool:
        with self.connection(write=True) as db:
            current = db.execute("SELECT max(revision) FROM research_plans WHERE run_id=?", (run_id,)).fetchone()[0]
            if current != revision:
                return False
            changed = db.execute("UPDATE runs SET status='queued' WHERE id=? AND status='awaiting_plan'", (run_id,))
            return changed.rowcount == 1

    def begin_research_call(self, run_id: str, phase: str, budget: int, *, update_phase: bool = True) -> bool:
        with self.connection(write=True) as db:
            changed = db.execute("""UPDATE research_state SET phase=coalesce(?,phase), model_used=model_used+1
                                    WHERE run_id=? AND model_used < ?""",
                                 (phase if update_phase else None, run_id, budget))
            return changed.rowcount == 1

    def research_model_used(self, run_id: str) -> int:
        with self.connection() as db:
            return db.execute("SELECT model_used FROM research_state WHERE run_id=?", (run_id,)).fetchone()[0]

    def save_round(self, run_id: str, payload: dict, phase: str) -> int:
        decision = {key: value for key, value in payload.items() if key != "pdf_tasks"}
        with self.connection(write=True) as db:
            number = db.execute("SELECT count(*)+1 FROM research_rounds WHERE run_id=?", (run_id,)).fetchone()[0]
            result = db.execute("""INSERT INTO research_rounds(run_id,number,decision,created_at)
                                   VALUES (?,?,?,?)""", (run_id, number, json.dumps(decision), now()))
            if payload["action"]["type"] == "search_batch":
                db.executemany("""INSERT INTO research_source_tasks(round_id,ordinal,task) VALUES (?,?,?)""",
                               [(result.lastrowid, ordinal, json.dumps(task))
                                for ordinal, task in enumerate(payload["action"]["tasks"])])
            if tasks := payload.get("pdf_tasks"):
                db.executemany("""INSERT INTO research_pdf_tasks(round_id,ordinal,task) VALUES (?,?,?)""",
                               [(result.lastrowid, ordinal, json.dumps(task)) for ordinal, task in enumerate(tasks)])
            db.execute("UPDATE research_state SET phase=? WHERE run_id=?", (phase, run_id))
            return result.lastrowid

    def save_round_pdf(self, round_id: int, ordinal: int, result: dict) -> None:
        with self.connection(write=True) as db:
            db.execute("UPDATE research_pdf_tasks SET result=? WHERE round_id=? AND ordinal=? AND result IS NULL",
                       (json.dumps(result), round_id, ordinal))

    def settle_round(self, round_id: int, result: dict, *, run_end: tuple[str, str] | None = None):
        with self.connection(write=True) as db:
            self._settle_round(db, round_id, result)
            if run_end:
                db.execute("""UPDATE runs SET status=?,stop_reason=? WHERE id=
                              (SELECT run_id FROM research_rounds WHERE id=?)""", (*run_end, round_id))

    @staticmethod
    def _settle_round(db, round_id: int, result: dict):
        db.execute("UPDATE research_rounds SET result=? WHERE id=? AND result IS NULL",
                   (json.dumps(result), round_id))

    @staticmethod
    def _insert_attempt(db, run_id: str, task: dict, budget: int, source_budget: int | None) -> int | None:
        used, source_used = db.execute("""SELECT count(*), count(CASE WHEN provider=? THEN 1 END)
                                         FROM attempts WHERE run_id=?""", (task["provider"], run_id)).fetchone()
        if used >= budget or (source_budget is not None and source_used >= source_budget):
            return None
        result = db.execute("""
            INSERT INTO attempts (run_id, provider, query, start_year, end_year, cursor, reason, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'running')
        """, (run_id, task["provider"], task["query"], task["start_year"] or 0, task["end_year"] or 0,
              task["cursor"], task["reason"]))
        return result.lastrowid

    def reserve(self, run_id: str, task: dict, budget: int, *, round_id: int | None = None,
                source_budget: int | None = None) -> int | None:
        with self.connection(write=True) as db:
            if round_id is not None and task["provider"] == "cnki":
                previous = db.execute("""SELECT attempts.id, status FROM attempts JOIN research_rounds
                                         ON research_rounds.attempt_id=attempts.id
                                         WHERE research_rounds.id=? AND attempts.run_id=?""",
                                      (round_id, run_id)).fetchone()
                if previous is not None and previous["status"] in (*CNKI_INTERACTIONS, "interrupted"):
                    db.execute("UPDATE attempts SET status='running', detail='' WHERE id=?", (previous["id"],))
                    return previous["id"]
            attempt_id = self._insert_attempt(db, run_id, task, budget, source_budget)
            if round_id is not None and attempt_id is not None:
                db.execute("UPDATE research_rounds SET attempt_id=? WHERE id=?", (attempt_id, round_id))
            return attempt_id

    def reserve_source(self, run_id: str, round_id: int, ordinal: int, budget: int, reason: str, *,
                       source_budget: int | None = None) -> int | None:
        with self.connection(write=True) as db:
            child = db.execute("""
                SELECT s.task,s.attempt_id,s.metadata,r.result,a.status FROM research_source_tasks s
                JOIN research_rounds r ON r.id=s.round_id
                LEFT JOIN attempts a ON a.id=s.attempt_id
                WHERE r.run_id=? AND s.round_id=? AND s.ordinal=?
            """, (run_id, round_id, ordinal)).fetchone()
            if child is None:
                raise KeyError((round_id, ordinal))
            if child["metadata"] is not None or child["result"] is not None or child["status"] == "running":
                raise ValueError("Source task has already been reserved or completed")
            task = json.loads(child["task"])
            if task["provider"] == "cnki" and child["status"] in (*CNKI_INTERACTIONS, "interrupted"):
                db.execute("UPDATE attempts SET status='running', detail='' WHERE id=?", (child["attempt_id"],))
                return child["attempt_id"]
            attempt_id = self._insert_attempt(db, run_id, {**task, "reason": reason}, budget, source_budget)
            if attempt_id is not None:
                db.execute("UPDATE research_source_tasks SET attempt_id=? WHERE round_id=? AND ordinal=?",
                           (attempt_id, round_id, ordinal))
            return attempt_id

    @staticmethod
    def _settle_source(db, round_id: int, ordinal: int, metadata: dict, *, attempt: int | None = None):
        changed = db.execute("""UPDATE research_source_tasks SET metadata=?
                                WHERE round_id=? AND ordinal=? AND metadata IS NULL
                                AND (? IS NULL OR attempt_id=?)""",
                             (json.dumps(metadata), round_id, ordinal, attempt, attempt))
        if attempt is not None and not changed.rowcount:
            raise ValueError("Source task no longer owns this attempt")

    def save_source_metadata(self, round_id: int, ordinal: int, metadata: dict):
        with self.connection(write=True) as db:
            self._settle_source(db, round_id, ordinal, metadata)

    def save_source_assessment(self, round_id: int, ordinal: int, assessment: dict):
        with self.connection(write=True) as db:
            db.execute("""UPDATE research_source_tasks SET assessment=?
                          WHERE round_id=? AND ordinal=? AND metadata IS NOT NULL AND assessment IS NULL""",
                       (json.dumps(assessment), round_id, ordinal))

    def source_records(self, attempt_id: int) -> list[dict]:
        with self.connection() as db:
            return [json.loads(row["record"]) for row in db.execute(
                "SELECT record FROM sightings WHERE attempt_id=? ORDER BY ordinal", (attempt_id,)
            )]

    def commit(self, attempt: int, page, records: list[dict], added: int, detail: str = "",
               *, coverage_after: list[dict] | None = None,
               round_result: tuple[int, dict] | None = None,
               source_result: tuple[int, int, dict] | None = None):
        with self.connection(write=True) as db:
            db.executemany("INSERT INTO sightings VALUES (?, ?, ?)",
                           [(attempt, index, json.dumps(record))
                            for index, record in enumerate(records)])
            db.execute("""
                UPDATE attempts SET status='succeeded', request_url=?, next_cursor=?, raw=?, added=?, detail=?,
                                    coverage_after=?
                WHERE id=?
            """, (page.request_url, page.next_cursor, page.raw, added, detail,
                  json.dumps(coverage_after) if coverage_after is not None else None, attempt))
            if round_result is not None:
                self._settle_round(db, *round_result)
            if source_result is not None:
                self._settle_source(db, *source_result, attempt=attempt)

    def attempt_failed(self, attempt: int, detail: str, request_url: str, status: str,
                       *, round_result: tuple[int, dict] | None = None, pause_run: bool = False,
                       source_result: tuple[int, int, dict] | None = None):
        with self.connection(write=True) as db:
            db.execute("UPDATE attempts SET status=?, detail=?, request_url=? WHERE id=?",
                       (status, detail, request_url, attempt))
            if round_result is not None:
                self._settle_round(db, *round_result)
            if source_result is not None:
                self._settle_source(db, *source_result, attempt=attempt)
            if pause_run:
                db.execute("""UPDATE runs SET status='interrupted', stop_reason=?
                              WHERE id=(SELECT run_id FROM attempts WHERE id=?)""", (detail, attempt))

    def pdf_info(self, run_id: str, version_id: str) -> dict:
        with self.connection() as db:
            row = db.execute("""SELECT p.info FROM runs r LEFT JOIN pdfs p
                                ON p.run_id=r.id AND p.version_id=? WHERE r.id=?""", (version_id, run_id)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return json.loads(row["info"]) if row["info"] is not None else {}

    def save_pdf(self, run_id: str, version_id: str, info: dict):
        with self.connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO pdfs VALUES (?, ?, ?)",
                       (run_id, version_id, json.dumps(info)))

    def library_items(self, run_id: str) -> list[dict]:
        with self.connection() as db:
            if db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is None:
                raise KeyError(run_id)
            return [dict(row) for row in db.execute(
                f"""SELECT {LIBRARY_FIELDS} FROM library_items WHERE run_id=?
                    ORDER BY updated_at DESC, version_id""", (run_id,)
            )]

    def save_library_item(self, run_id: str, item: dict, pdf: bytes | None = None, *, replace: bool = True) -> dict | None:
        values = {**item, "run_id": run_id, "updated_at": now(), "pdf": pdf, "replace": replace}
        with self.connection(write=True) as db:
            result = db.execute("""
                INSERT INTO library_items
                    (run_id,version_id,title,doi,provider,status,updated_at,filename,sha256,page_count,pdf)
                VALUES (:run_id,:version_id,:title,:doi,:provider,:status,:updated_at,:filename,:sha256,:page_count,:pdf)
                ON CONFLICT(run_id,version_id) DO UPDATE SET
                    title=excluded.title, doi=excluded.doi, provider=excluded.provider,
                    status=excluded.status, updated_at=excluded.updated_at, filename=excluded.filename,
                    sha256=excluded.sha256, page_count=excluded.page_count, pdf=excluded.pdf
                WHERE library_items.status <> 'imported' OR (:replace AND excluded.status = 'imported')
                """, values)
            return {field: values[field] for field in LIBRARY_FIELDS.split(",")} if result.rowcount else None

    def library_pdf(self, run_id: str, version_id: str) -> tuple[str, bytes] | None:
        item = self.library_document(run_id, version_id)
        return (item["filename"], item["pdf"]) if item is not None else None

    def library_document(self, run_id: str, version_id: str) -> dict | None:
        with self.connection() as db:
            row = db.execute("""
                SELECT filename,pdf,sha256,provider FROM library_items
                WHERE run_id=? AND version_id=? AND status='imported'
                """, (run_id, version_id)).fetchone()
            return dict(row) if row is not None else None
