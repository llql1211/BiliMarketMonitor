"""独立的历史库：本机观测最低价、官方日线、本机整理的逐日成交。

跟 cache.db 分开存：清单同步、缓存自愈、删除缓存都不该带走长期历史；
反过来，用户删掉 history.db 也只是从下一次抓取重新开始攒，
监视清单、预期价、通知、当前价格一点不受影响。

库坏了就改名备份重建，写不了就退到内存库；所有异常只记 notes。
"""

import json
import os
import sqlite3
import time

import history
import parser

DB_FILENAME = "history.db"

# 记录只保留还在接口近期列表里的成交；离场的成交已经并入逐日聚合，随即删掉。
# 再留一道上限，防接口哪天返回几千条把库撑大。
MAX_RECORDS_PER_ITEM = 120
RECORD_KEEP_DAYS = 90


def _clean_id(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _clean_time(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return int(value) if value > 0 else None


def _backup_path(path):
    return f"{path}.bad-{int(time.time())}"


class HistoryStore:
    def __init__(self, path: str):
        self.path = path
        self.notes = []
        self.conn = self._open_or_recover(path)

    # ---------------- 打开与自愈 ----------------

    def _open_or_recover(self, path):
        try:
            return self._connect(path)
        except sqlite3.DatabaseError as err:
            return self._rebuild(path, f"历史库损坏（{err}）")
        except OSError as err:
            self._note(f"历史库不可用（{err}），本次运行不保存历史")
            return self._connect(":memory:")

    def _connect(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            conn.row_factory = sqlite3.Row
            self._init_db(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    def _rebuild(self, path, reason):
        backup = _backup_path(path)
        try:
            if os.path.exists(path):
                os.replace(path, backup)
            for suffix in ("-wal", "-shm", "-journal"):
                if os.path.exists(path + suffix):
                    os.replace(path + suffix, backup + suffix)
        except OSError as err:
            self._note(f"{reason}，且备份失败（{err}），本次运行不保存历史")
            return self._connect(":memory:")
        self._note(f"{reason}，已备份为 {os.path.basename(backup)} 并重建空历史库")
        try:
            return self._connect(path)
        except (sqlite3.DatabaseError, OSError) as err:
            self._note(f"重建历史库失败（{err}），本次运行不保存历史")
            return self._connect(":memory:")

    def _init_db(self, conn):
        with conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS observed_low (
                       cluster_id TEXT NOT NULL,
                       day        INTEGER NOT NULL,
                       low_fen    INTEGER,
                       observed_at INTEGER,
                       PRIMARY KEY (cluster_id, day)
                   )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS official_day (
                       cluster_id TEXT NOT NULL,
                       day        INTEGER NOT NULL,
                       avg_fen    INTEGER,
                       volume     INTEGER,
                       fetched_at INTEGER,
                       PRIMARY KEY (cluster_id, day)
                   )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS local_day (
                       cluster_id  TEXT NOT NULL,
                       day         INTEGER NOT NULL,
                       count       INTEGER NOT NULL,
                       sum_fen     INTEGER NOT NULL,
                       exact_count INTEGER NOT NULL DEFAULT 0,
                       complete    INTEGER NOT NULL DEFAULT 1,
                       PRIMARY KEY (cluster_id, day)
                   )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS deal_record (
                       id          INTEGER PRIMARY KEY AUTOINCREMENT,
                       cluster_id  TEXT NOT NULL,
                       u           TEXT NOT NULL,
                       p           INTEGER NOT NULL,
                       s           INTEGER NOT NULL,
                       e           INTEGER NOT NULL,
                       seq         INTEGER NOT NULL,
                       day         INTEGER,
                       exact       INTEGER NOT NULL DEFAULT 0,
                       last_seen   INTEGER NOT NULL
                   )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS deal_record_cluster "
                "ON deal_record (cluster_id)"
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS snapshot (
                       cluster_id  TEXT PRIMARY KEY,
                       ids_json    TEXT NOT NULL,
                       captured_at INTEGER NOT NULL
                   )"""
            )

    def _begin(self):
        self.notes = []
        if self.conn is None:
            raise RuntimeError("历史库已关闭，无法继续操作")

    def _note(self, message: str):
        self.notes.append(message)

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    # ---------------- 写入 ----------------

    def _adjust_day(self, cluster_id, day, count, sum_fen, exact_count, incomplete):
        """给某天的本机聚合加减成交；减到 0 就删掉这一行。"""
        if day is None:
            return
        row = self.conn.execute(
            "SELECT count, sum_fen, exact_count, complete FROM local_day "
            "WHERE cluster_id = ? AND day = ?",
            (cluster_id, day),
        ).fetchone()
        if row is None:
            if count <= 0:
                return
            self.conn.execute(
                "INSERT INTO local_day (cluster_id, day, count, sum_fen, "
                "exact_count, complete) VALUES (?, ?, ?, ?, ?, ?)",
                (cluster_id, day, count, sum_fen, exact_count,
                 0 if incomplete else 1),
            )
            return
        new_count = max(0, row["count"] + count)
        if new_count == 0:
            self.conn.execute(
                "DELETE FROM local_day WHERE cluster_id = ? AND day = ?",
                (cluster_id, day),
            )
            return
        self.conn.execute(
            "UPDATE local_day SET count = ?, sum_fen = ?, exact_count = ?, "
            "complete = ? WHERE cluster_id = ? AND day = ?",
            (
                new_count,
                max(0, row["sum_fen"] + sum_fen),
                max(0, row["exact_count"] + exact_count),
                0 if incomplete or row["complete"] == 0 else 1,
                cluster_id,
                day,
            ),
        )

    def record_fetch(self, cluster_id, result: dict, captured_at=None) -> bool:
        """把一次抓取的结果并入历史；返回是否真的写了库。

        同样的 50 条反复抓到时只更新快照时间，不重写成交记录，
        避免每轮都把 SQLite 文件改一遍（还有 WAL 文件跟着涨）。
        """
        self._begin()
        cluster_id = _clean_id(cluster_id)
        if cluster_id is None or not isinstance(result, dict) or not result.get("ok"):
            return False
        now = _clean_time(captured_at) or int(time.time())
        changed = False
        try:
            with self.conn:
                # 1) 每天看到的在售最低价：只降不升，售罄那次不算
                fen = parser.price_fen(result.get("price"))
                if fen is not None and not result.get("sold_out"):
                    day = history.beijing_day(now)
                    row = self.conn.execute(
                        "SELECT low_fen FROM observed_low "
                        "WHERE cluster_id = ? AND day = ?",
                        (cluster_id, day),
                    ).fetchone()
                    if row is None or fen < (row["low_fen"] if row["low_fen"] is not None else fen):
                        self.conn.execute(
                            """INSERT INTO observed_low (cluster_id, day, low_fen, observed_at)
                               VALUES (?, ?, ?, ?)
                               ON CONFLICT(cluster_id, day) DO UPDATE SET
                                 low_fen = excluded.low_fen,
                                 observed_at = excluded.observed_at""",
                            (cluster_id, day, fen, now),
                        )
                        changed = True

                # 2) 官方日线。接口只公布到昨天，已公布的数值偶尔会建议修订，
                #    所以后抓到的覆盖先抓到的（拿 fetched_at 当新旧凭据）
                for point in history.official_points(result.get("chart_points"), now):
                    self.conn.execute(
                        """INSERT INTO official_day (cluster_id, day, avg_fen, volume, fetched_at)
                           VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT(cluster_id, day) DO UPDATE SET
                             avg_fen = excluded.avg_fen, volume = excluded.volume,
                             fetched_at = excluded.fetched_at
                           WHERE excluded.fetched_at >= official_day.fetched_at""",
                        (cluster_id, point["day"], point["avg_fen"],
                         point["volume"], now),
                    )
                    changed = True

                # 3) 完整成交列表：认领老记录、登记新记录、给离场的记录收尾
                current = history.observations(result.get("recent_deals_full"), now)
                snap = self.conn.execute(
                    "SELECT ids_json, captured_at FROM snapshot WHERE cluster_id = ?",
                    (cluster_id,),
                ).fetchone()
                previous = []
                previous_at = None
                if snap is not None:
                    previous_at = _clean_time(snap["captured_at"])
                    try:
                        ids = json.loads(snap["ids_json"])
                    except (TypeError, ValueError):
                        ids = []
                    if isinstance(ids, list):
                        for record_id in ids:
                            if isinstance(record_id, bool) or not isinstance(record_id, int):
                                continue
                            row = self.conn.execute(
                                "SELECT * FROM deal_record WHERE id = ? AND cluster_id = ?",
                                (record_id, cluster_id),
                            ).fetchone()
                            if row is not None:
                                previous.append(dict(row))
                matched = history.match_deals(previous, current, now, previous_at)
                if not current and not previous:
                    return changed

                incomplete = matched["incomplete"]
                touched_days = set()

                def store_record(record, record_id=None):
                    """写入一条记录（新的 INSERT / 老的 UPDATE），并同步逐日聚合。"""
                    day = record.get("day")
                    exact = 1 if record.get("exact") else 0
                    if record_id is None:
                        cursor = self.conn.execute(
                            """INSERT INTO deal_record
                               (cluster_id, u, p, s, e, seq, day, exact, last_seen)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (cluster_id, record["u"], record["p"], record["s"],
                             record["e"], record["seq"], day, exact, now),
                        )
                        self._adjust_day(
                            cluster_id, day, 1, record["p"], 1 if exact else 0,
                            incomplete,
                        )
                        return cursor.lastrowid
                    old = next((r for r in previous if r["id"] == record_id), None)
                    old_day = old.get("day") if old else None
                    if old_day != day:
                        self._adjust_day(
                            cluster_id, old_day, -1, -record["p"],
                            -1 if (old and old["exact"]) else 0, incomplete,
                        )
                        self._adjust_day(
                            cluster_id, day, 1, record["p"],
                            1 if exact else 0, incomplete,
                        )
                    self.conn.execute(
                        "UPDATE deal_record SET s = ?, e = ?, seq = ?, day = ?, "
                        "exact = ?, last_seen = ? WHERE id = ?",
                        (record["s"], record["e"], record["seq"], day,
                         exact, now, record_id),
                    )
                    return record_id

                for old in matched["matched"]:
                    day, exact = history.estimate_day(old["s"], old["e"])
                    old["day"], old["exact"] = day, exact
                    store_record(old, old["id"])
                    touched_days.add(day)
                fresh_ids = []
                for new in matched["fresh"]:
                    new["day"], new["exact"] = history.estimate_day(new["s"], new["e"])
                    fresh_ids.append(store_record(new))
                    touched_days.add(new["day"])
                for old in matched["finalized"]:
                    # 离场的那几条已经计进 local_day，删记录不会让日数据变少
                    self.conn.execute(
                        "DELETE FROM deal_record WHERE id = ?", (old["id"],)
                    )
                    touched_days.add(old.get("day"))

                ids = []
                for kind, index in matched["order"]:
                    ids.append(
                        matched["matched"][index]["id"] if kind == "m"
                        else fresh_ids[index]
                    )
                if incomplete:
                    for day in touched_days:
                        self.conn.execute(
                            "UPDATE local_day SET complete = 0 "
                            "WHERE cluster_id = ? AND day = ?",
                            (cluster_id, day),
                        )
                self.conn.execute(
                    """INSERT INTO snapshot (cluster_id, ids_json, captured_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT(cluster_id) DO UPDATE SET
                         ids_json = excluded.ids_json,
                         captured_at = excluded.captured_at""",
                    (cluster_id, json.dumps(ids), now),
                )
                changed = True

                # 4) 上限清理：只删早已不在接口列表里的老记录
                self.conn.execute(
                    "DELETE FROM deal_record WHERE cluster_id = ? AND last_seen < ?",
                    (cluster_id, now - RECORD_KEEP_DAYS * 86400),
                )
                rows = self.conn.execute(
                    "SELECT id FROM deal_record WHERE cluster_id = ? "
                    "ORDER BY last_seen DESC LIMIT -1 OFFSET ?",
                    (cluster_id, MAX_RECORDS_PER_ITEM),
                ).fetchall()
                for row in rows:
                    self.conn.execute("DELETE FROM deal_record WHERE id = ?", (row["id"],))
        except Exception as err:  # 历史只是附加数据，写失败绝不能打断价格抓取
            self._note(f"历史写入失败（{err}），本轮历史数据未保存")
            return False
        return changed

    # ---------------- 读取与清除 ----------------

    def series(self, cluster_id: str, days: int | None = None) -> list:
        """按日期合并三类数据，返回可直接画图的 dict 列表。

        days 是最近 N 个自然日（含今天）；None 表示全部。只有某一类数据的日期
        照样出现，缺的那一类给 None——不补零、不编造。
        """
        self._begin()
        cluster_id = _clean_id(cluster_id)
        if cluster_id is None:
            return []
        if days is not None and (isinstance(days, bool) or not isinstance(days, int)
                                 or days <= 0):
            days = None
        cutoff = None
        if days is not None:
            cutoff = history.beijing_day(int(time.time())) - days + 1
        merged = {}
        try:
            for table, fields in (
                ("observed_low", ("low_fen", "observed_at")),
                ("official_day", ("avg_fen", "volume")),
                ("local_day", ("count", "sum_fen", "exact_count", "complete")),
            ):
                sql = f"SELECT day, {', '.join(fields)} FROM {table} WHERE cluster_id = ?"
                args = [cluster_id]
                if cutoff is not None:
                    sql += " AND day >= ?"
                    args.append(cutoff)
                for row in self.conn.execute(sql, args):
                    merged.setdefault(row["day"], {}).update(
                        {field: row[field] for field in fields}
                    )
        except sqlite3.Error as err:
            self._note(f"历史读取失败（{err}），走势图可能不完整")
            return []
        out = []
        for day in sorted(merged):
            item = dict(merged[day])
            item["day"] = day
            item["label"] = history.day_text(day)
            local = {
                "count": item.get("count"),
                "sum_fen": item.get("sum_fen"),
                "complete": item.get("complete"),
            }
            official = {
                "volume": item.get("volume"),
                "avg_fen": item.get("avg_fen"),
            }
            item["verified"] = history.verified(local, official)
            out.append(item)
        return out

    def size_bytes(self) -> int:
        """库文件大小；内存库返回 0。"""
        self._begin()
        try:
            return os.path.getsize(self.path) if self.path != ":memory:" else 0
        except OSError:
            return 0

    def clear_item(self, cluster_id: str) -> bool:
        """清除一件商品的全部历史；清单和缓存都不受影响。"""
        self._begin()
        cluster_id = _clean_id(cluster_id)
        if cluster_id is None:
            return False
        try:
            with self.conn:
                for table in ("observed_low", "official_day", "local_day",
                              "deal_record", "snapshot"):
                    self.conn.execute(
                        f"DELETE FROM {table} WHERE cluster_id = ?", (cluster_id,)
                    )
        except sqlite3.Error as err:
            self._note(f"清除历史失败（{err}）")
            return False
        return True

    def clear_all(self) -> bool:
        """清空整个历史库（保留表结构）。"""
        self._begin()
        try:
            with self.conn:
                for table in ("observed_low", "official_day", "local_day",
                              "deal_record", "snapshot"):
                    self.conn.execute(f"DELETE FROM {table}")
        except sqlite3.Error as err:
            self._note(f"清空历史失败（{err}）")
            return False
        return True


def default_history_db_path() -> str:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data_dir = os.path.join(root, "data")
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, DB_FILENAME)
