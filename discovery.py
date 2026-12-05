"""Persistent second pass over catalog records missing an article file."""

import logging
import threading
import time

from catalog import now
from sources import resolved_pdf


MISSING = """a.body = '' AND NOT EXISTS (SELECT 1 FROM attachments f
    WHERE f.article_id=a.id AND f.format IN ('pdf','djvu'))"""


class Discovery:
    def __init__(self, indexer):
        self.indexer = indexer
        self.catalog = indexer.catalog
        self.wake = threading.Event()
        with self.catalog.connection(write=True) as db:
            db.execute("UPDATE discovery SET status='queued' WHERE status='checking'")

    def queue(self, library_id, article_id=None, *, if_missing=False):
        with self.catalog.connection(write=True) as db:
            items = db.execute(f"""SELECT a.id FROM articles a JOIN visible_memberships m ON m.article_id=a.id
                WHERE m.library_id=? AND {MISSING} AND (? IS NULL OR a.id=?)""",
                (library_id, article_id, article_id)).fetchall()
            if article_id and not items and not if_missing:
                raise ValueError("Запись уже содержит файл или недоступна в этой библиотеке.")
            db.executemany("""INSERT INTO discovery(article_id,status,requested_by,next_try) VALUES (?,'queued',?,?)
                ON CONFLICT(article_id) DO UPDATE SET status='queued',requested_by=excluded.requested_by,
                next_try=excluded.next_try WHERE discovery.status <> 'checking'""",
                [(r[0], library_id, -1 if article_id else 0) for r in items])
        self.wake.set()
        return {"queued": len(items)}

    def queue_unchecked(self, library_id):
        """Allow an on-demand run to check open copies even with its schedule disabled."""
        with self.catalog.connection(write=True) as db:
            db.execute(f"""INSERT INTO discovery(article_id,status,requested_by)
                SELECT a.id,'queued',m.library_id FROM visible_memberships m JOIN articles a ON a.id=m.article_id
                WHERE m.library_id=? AND {MISSING} AND a.download_status IN ('pending','unavailable','failed')
                ON CONFLICT(article_id) DO UPDATE SET requested_by=excluded.requested_by
                WHERE discovery.status<>'checking' AND EXISTS (
                    SELECT 1 FROM articles WHERE id=excluded.article_id AND download_status='pending')""",
                (library_id,))
        self.wake.set()

    def status(self, library_id):
        with self.catalog.connection() as db:
            counts = dict(db.execute(f"""SELECT COALESCE(d.status,'unchecked'),COUNT(*) FROM articles a
                JOIN visible_memberships m ON m.article_id=a.id LEFT JOIN discovery d ON d.article_id=a.id
                WHERE m.library_id=? AND {MISSING} GROUP BY COALESCE(d.status,'unchecked')""", (library_id,)))
            counts["recovered"] = db.execute("""SELECT COUNT(*) FROM discovery d JOIN visible_memberships m
                ON m.article_id=d.article_id WHERE d.status='found' AND m.library_id=?""", (library_id,)).fetchone()[0]
            return counts

    def annotate(self, items):
        if not items:
            return
        by_id = {item["id"]: item for item in items}
        slots = ",".join("?" for _ in by_id)
        with self.catalog.connection() as db:
            for row in db.execute(f"SELECT article_id,status,detail,next_try,attempts,last_attempt FROM discovery WHERE article_id IN ({slots})", tuple(by_id)):
                by_id[row[0]].update(discovery_status=row[1], discovery_detail=row[2], discovery_next_try=row[3],
                                     discovery_attempts=row[4], discovery_last_attempt=row[5])

    def _claim(self):
        with self.catalog.connection(write=True) as db:
            item = db.execute(f"""SELECT a.id,a.doi,a.title,a.pdf_url,a.license,a.download_status,
                    COALESCE(d.attempts,0) AS attempts
                FROM articles a LEFT JOIN discovery d ON d.article_id=a.id
                WHERE {MISSING} AND COALESCE(d.status,'') <> 'checking'
                AND CASE WHEN a.download_status='pending' THEN a.retry_at<=?
                         ELSE COALESCE(d.next_try,0)<=? END
                AND EXISTS (SELECT 1 FROM visible_memberships m JOIN libraries l ON l.id=m.library_id
                    WHERE m.article_id=a.id AND (d.requested_by=m.library_id OR
                    ((l.enabled OR EXISTS (SELECT 1 FROM runs r
                        WHERE r.library_id=l.id AND r.status='running'))
                     AND json_extract(l.config,'$.download_open_access') AND
                     a.download_status IN ('pending','unavailable','failed'))))
                ORDER BY (d.requested_by IS NULL), (a.download_status<>'pending'),
                    COALESCE(d.next_try,0), a.id LIMIT 1""", (now(), int(time.time()))).fetchone()
            if item:
                db.execute("""INSERT INTO discovery(article_id,status) VALUES (?,'checking')
                    ON CONFLICT(article_id) DO UPDATE SET status='checking'""", (item["id"],))
            return item

    def _lookup(self, item, *, direct):
        errors = []
        if direct:
            try:
                found = self.indexer.fetch_pdf(item)
            except ValueError as error:
                return "failed", str(error)[:500]
        else:
            fallback = (item["pdf_url"], item["license"], item["pdf_url"]) if item["pdf_url"] else None
            found = resolved_pdf(item["doi"], lambda kind: self.catalog.source_ids(item["id"], kind),
                                 self.indexer.download, self.indexer.read_pdf, errors, fallback=fallback,
                                 title=item["title"])
        if found and self.indexer.store_pdf(item["id"], found[0], provenance=found[1]):
            return "found", ""
        return ("failed", " · ".join(errors)[:500]) if errors else ("no_copy", "")

    def _process(self, item, *, direct=False):
        direct = direct or item["download_status"] == "pending"
        try:
            state, detail = self._lookup(item, direct=direct)
        except Exception:
            logging.exception("Ошибка обработки PDF статьи %s", item["id"])
            state, detail = "failed", "Ошибка обработки файла. Подробности в журнале."
        detail = detail[:1000]
        if direct and state == "failed":
            self.catalog.download_failed(item["id"], detail)
        if state == "found":
            delay = 30 * 86400
        elif state == "no_copy":
            delay = 7 * 86400  # sources change: look again next week
        else:
            delay = 3600 * min(24, 2 ** min(item["attempts"], 5))  # an error is retried within a day
        now = int(time.time())
        with self.catalog.connection(write=True) as db:
            db.execute("""UPDATE discovery SET status=?,detail=?,next_try=?,requested_by=NULL,attempts=attempts+1,
                last_attempt=? WHERE article_id=?""", (state, detail, now + delay, now, item["id"]))
        return state, detail

    def run_direct(self, library_id):
        """Process one due direct link and report its result to a search run."""
        items = self.catalog.pending(library_id, 1, reserve=True)
        if items:
            item = items[0]
            state, detail = self._process(item, direct=True)
            return item["id"], state, detail
        return None

    def run_once(self):
        item = self._claim()
        if not item:
            return False
        self._process(item)
        return True

    def run(self):
        while not self.indexer.stop.is_set():
            self.wake.clear()
            try:
                active = self.run_once()
            except Exception:
                logging.exception("Ошибка очереди поиска PDF")
                active = False
            self.wake.wait(1 if active else 30)
