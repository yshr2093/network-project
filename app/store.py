"""SQLite 저장소.

- 쓰기는 전용 스레드 하나가 큐에서 모아 0.1초마다 한 번에 커밋한다 (SQLite 는 쓰기 잠금이 하나뿐).
  MQTT 수신 스레드는 큐에 넣기만 하므로 DB 가 느려져도 메시지 수신이 막히지 않는다.
- 읽기는 요청마다 새 연결. WAL 모드라 쓰는 중에도 읽을 수 있다.
- 중복 제거의 마지막 방어선: readings 의 PRIMARY KEY (device_id, seq) + INSERT OR IGNORE.
"""
import json
import logging
import os
import queue
import sqlite3
import threading
import time

log = logging.getLogger("app.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    device_id   TEXT    NOT NULL,
    seq         INTEGER NOT NULL,
    ts          INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    data        TEXT    NOT NULL,
    PRIMARY KEY (device_id, seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS readings_recv ON readings (device_id, received_at);

CREATE TABLE IF NOT EXISTS alerts (
    n           INTEGER PRIMARY KEY,
    alert_id    TEXT    NOT NULL UNIQUE,
    type        TEXT    NOT NULL,
    device_id   TEXT    NOT NULL,
    room        TEXT,
    started_at  INTEGER NOT NULL,
    created_at  INTEGER NOT NULL,
    message     TEXT
);

CREATE TABLE IF NOT EXISTS commands (
    cmd_id      TEXT PRIMARY KEY,
    device_id   TEXT    NOT NULL,
    action      TEXT    NOT NULL,
    username    TEXT,
    idem_key    TEXT,
    created_at  INTEGER NOT NULL,
    result      TEXT,
    state       TEXT,
    answered_at INTEGER,
    ack_at      INTEGER
);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
        self.q: queue.Queue = queue.Queue()
        self.written = 0
        self.ignored = 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name="db-writer", daemon=True)

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA busy_timeout=30000")
        return c

    def start(self):
        self._t.start()

    def stop(self):
        self._stop.set()
        self._t.join(timeout=5)

    # ── 쓰기 (어느 스레드에서든 호출 가능: 큐에 넣기만 한다) ──
    def add_reading(self, device_id, seq, ts, received_at, data: dict):
        self.q.put(("r", (device_id, int(seq), int(ts), int(received_at),
                          json.dumps(data, ensure_ascii=False, separators=(",", ":")))))

    def add_alert(self, a: dict, n: int):
        self.q.put(("a", (n, a["alert_id"], a["type"], a["device_id"], a.get("room"),
                          a["started_at"], a["created_at"], a.get("message"))))

    def put_command(self, row: dict):
        self.q.put(("c", row))

    def mark_late_ack(self, cmd_id: str, ack_at: int):
        """응답을 이미 보낸 뒤에 온 ack: 결과는 건드리지 않고 ack 시각만 남긴다."""
        self.q.put(("k", (ack_at, cmd_id)))

    def _run(self):
        conn = self._conn()
        while not self._stop.is_set():
            try:
                first = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            batch = [first]
            deadline = time.monotonic() + 0.1
            while time.monotonic() < deadline and len(batch) < 5000:
                try:
                    batch.append(self.q.get(timeout=max(0.0, deadline - time.monotonic())))
                except queue.Empty:
                    break
            try:
                self._write(conn, batch)
            except sqlite3.Error:
                log.exception("DB 쓰기 실패 (%d건) — 다시 시도", len(batch))
                time.sleep(0.5)
                try:
                    self._write(conn, batch)
                except sqlite3.Error:
                    log.exception("DB 쓰기 재시도 실패 — %d건 버림", len(batch))
        conn.close()

    def _write(self, conn, batch):
        readings = [x for k, x in batch if k == "r"]
        alerts = [x for k, x in batch if k == "a"]
        cmds = [x for k, x in batch if k == "c"]
        late = [x for k, x in batch if k == "k"]
        with conn:
            if readings:
                before = conn.total_changes
                conn.executemany("INSERT OR IGNORE INTO readings VALUES (?,?,?,?,?)", readings)
                n = conn.total_changes - before
                self.written += n
                self.ignored += len(readings) - n
            if alerts:
                conn.executemany("INSERT OR IGNORE INTO alerts VALUES (?,?,?,?,?,?,?,?)", alerts)
            for row in cmds:
                conn.execute(
                    "INSERT INTO commands (cmd_id, device_id, action, username, idem_key, created_at,"
                    " result, state, answered_at, ack_at) VALUES (:cmd_id, :device_id, :action, :username,"
                    " :idem_key, :created_at, :result, :state, :answered_at, :ack_at)"
                    " ON CONFLICT(cmd_id) DO UPDATE SET result=excluded.result, state=excluded.state,"
                    " answered_at=excluded.answered_at, ack_at=COALESCE(excluded.ack_at, commands.ack_at)",
                    {k: row.get(k) for k in ("cmd_id", "device_id", "action", "username", "idem_key",
                                             "created_at", "result", "state", "answered_at", "ack_at")})
            if late:
                conn.executemany("UPDATE commands SET ack_at = ? WHERE cmd_id = ?", late)

    # ── 읽기 ──
    def readings(self, device_id: str, frm, to, limit: int, after_seq):
        sql = "SELECT seq, ts, received_at, data FROM readings WHERE device_id = ?"
        args: list = [device_id]
        if frm is not None:
            sql += " AND received_at >= ?"
            args.append(frm)
        if to is not None:
            sql += " AND received_at <= ?"
            args.append(to)
        if after_seq is not None:
            sql += " AND seq > ?"
            args.append(after_seq)
        sql += " ORDER BY seq LIMIT ?"
        args.append(limit + 1)
        with self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        items = [{"device_id": device_id, "seq": s, "ts": ts, "received_at": ra, "data": json.loads(d)}
                 for s, ts, ra, d in rows]
        return items, (str(rows[-1][0]) if more and rows else None)

    def has_device(self, device_id: str) -> bool:
        with self._conn() as c:
            return c.execute("SELECT 1 FROM readings WHERE device_id = ? LIMIT 1", (device_id,)).fetchone() is not None

    def load_alerts(self):
        with self._conn() as c:
            rows = c.execute("SELECT n, alert_id, type, device_id, room, started_at, created_at, message"
                             " FROM alerts ORDER BY n").fetchall()
        return [(n, {"alert_id": a, "type": t, "device_id": d, "room": r, "started_at": s,
                     "created_at": cr, "message": m}) for n, a, t, d, r, s, cr, m in rows]

    def counts(self):
        with self._conn() as c:
            return {"readings": c.execute("SELECT COUNT(*) FROM readings").fetchone()[0],
                    "alerts": c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0],
                    "commands": c.execute("SELECT COUNT(*) FROM commands").fetchone()[0]}
