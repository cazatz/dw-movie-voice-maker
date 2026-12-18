# -*- coding: utf-8 -*-
"""SQLite（WAL）访问层与表结构。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from . import config
from .util import ensure_dir, now_iso

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  last_seen_at TEXT
);
CREATE TABLE IF NOT EXISTS tokens (
  token TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS workspaces (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  owner_id TEXT NOT NULL REFERENCES users(id),
  visibility TEXT NOT NULL DEFAULT 'personal' CHECK (visibility IN ('personal','public')),
  rev INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'empty'
      CHECK (status IN ('empty','uploading','processing','ready','error','deleted')),
  media_meta TEXT,
  last_voice_entry_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  updated_at TEXT,
  updated_by TEXT
);
CREATE TABLE IF NOT EXISTS subtitles (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  start_ms INTEGER NOT NULL,
  end_ms INTEGER NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  words TEXT,
  sort_order INTEGER NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('asr','manual','split','merge')),
  asr_text TEXT,
  asr_start_ms INTEGER,
  asr_end_ms INTEGER,
  audio_status TEXT NOT NULL DEFAULT 'none'
      CHECK (audio_status IN ('none','pending','running','ready','stale','failed')),
  audio_error TEXT,
  audio_dur_ms INTEGER,
  audio_voice_id TEXT,
  audio_voice_kind TEXT CHECK (audio_voice_kind IN ('cloned','preset')),
  audio_voice TEXT,
  audio_voice_entry_id TEXT,
  audio_voice_name TEXT,
  audio_is_a23 INTEGER CHECK (audio_is_a23 IN (0,1)),
  audio_gen_at TEXT,
  cv_status TEXT NOT NULL DEFAULT 'none'
      CHECK (cv_status IN ('none','pending','running','ready','failed')),
  cv_error TEXT,
  cv_dur_ms INTEGER,
  cv_gen_at TEXT,
  cv_voice_entry_id TEXT,
  cv_voice_name TEXT,
  selected_source TEXT NOT NULL DEFAULT 'tts' CHECK (selected_source IN ('tts','cv'))
);
CREATE INDEX IF NOT EXISTS idx_subtitles_ws ON subtitles(workspace_id, sort_order);
CREATE TABLE IF NOT EXISTS styles (
  workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
  style TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS presence (
  workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  user_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  last_seen_at REAL NOT NULL,
  PRIMARY KEY (workspace_id, client_id)
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
  type TEXT NOT NULL CHECK (type IN ('media_process','asr','tts_vc','export')),
  status TEXT NOT NULL DEFAULT 'queued'
      CHECK (status IN ('queued','running','succeeded','failed','cancelled')),
  progress REAL NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0,
  phase TEXT,
  message TEXT,
  payload TEXT,
  result TEXT,
  error_code TEXT,
  error_message TEXT,
  created_by TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  lease_until REAL,
  attempts INTEGER NOT NULL DEFAULT 0,
  queue TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_ws ON jobs(workspace_id, created_at);
CREATE TABLE IF NOT EXISTS exports (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  job_id TEXT,
  filename TEXT NOT NULL,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  duration_ms INTEGER NOT NULL DEFAULT 0,
  params TEXT,
  warnings TEXT,
  created_at TEXT NOT NULL,
  deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS settings_kv (
  key TEXT PRIMARY KEY,
  value TEXT
);
-- 音色条目（v4；管理员增删改，普通用户只读）。本表【无任何密钥列】。
-- 定案②：cloned 专指云端复刻 voice_id；local_reference 的 voice_kind 只能空/preset，
--         is_a23 可为 1；能力按 source_type 派生（local_reference → 仅 CV）。
CREATE TABLE IF NOT EXISTS voices (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  source_type TEXT NOT NULL CHECK (source_type IN ('cloud_voice_id','local_reference')),
  voice_id TEXT,
  voice_kind TEXT CHECK (voice_kind IN ('cloned','preset')),
  target_model TEXT,
  is_a23 INTEGER NOT NULL DEFAULT 0
      CHECK (is_a23 IN (0,1) AND (is_a23 = 0 OR source_type = 'local_reference'
                                  OR voice_kind = 'cloned')),
  ref_audio_path TEXT,
  ref_audio_sha256 TEXT,
  ref_audio_bytes INTEGER,
  ref_audio_duration_ms INTEGER,
  ref_audio_sample_rate INTEGER,
  ref_audio_channels INTEGER,
  ref_audio_original_name TEXT,
  is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0,1)),
  enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  sort_order INTEGER NOT NULL DEFAULT 100,
  note TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_by TEXT,
  updated_at TEXT,
  deleted_at TEXT,
  CHECK (source_type = 'cloud_voice_id' OR voice_kind IS NULL OR voice_kind = 'preset')
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_voice_default ON voices(is_default) WHERE is_default = 1;
CREATE INDEX IF NOT EXISTS idx_voice_list
    ON voices(deleted_at, enabled, is_default DESC, sort_order, name);
-- 被替换掉的历史音频（v4；每 (subtitle_id, source) 最多保留 3 条）
CREATE TABLE IF NOT EXISTS audio_history (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  subtitle_id TEXT NOT NULL REFERENCES subtitles(id) ON DELETE CASCADE,
  source TEXT NOT NULL CHECK (source IN ('tts','cv')),
  voice_entry_id TEXT,
  voice_name TEXT NOT NULL,
  voice_id TEXT,
  voice_kind TEXT CHECK (voice_kind IN ('cloned','preset')),
  is_a23 INTEGER CHECK (is_a23 IN (0,1)),
  file_path TEXT NOT NULL,
  duration_ms INTEGER,
  generated_at TEXT NOT NULL,
  superseded_at TEXT NOT NULL,
  reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_ah_sub ON audio_history(subtitle_id, source, superseded_at DESC);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT,
  workspace_id TEXT,
  action TEXT NOT NULL,
  detail TEXT,
  created_at TEXT NOT NULL
);
"""


def get_conn():
    conn = getattr(_local, "conn", None)
    if conn is None:
        ensure_dir(os.path.dirname(config.DB_PATH))
        conn = sqlite3.connect(config.DB_PATH, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


def close_conn():
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


def _rebuild_voices(conn):
    """定案②迁移：旧 CHECK（is_a23 绑定 cloned）→ 新约束；幂等。

    SQLite 不支持 ALTER CHECK，只能重建表。同时把存量
    local_reference + voice_kind='cloned' 条目改为 NULL（cloned 专指云端复刻）。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='voices'").fetchone()
    if row is None:
        return
    sql = row["sql"] or ""
    if "source_type = 'cloud_voice_id' OR voice_kind IS NULL" in sql:
        return  # 已是新约束
    conn.executescript("""
CREATE TABLE voices_new (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  source_type TEXT NOT NULL CHECK (source_type IN ('cloud_voice_id','local_reference')),
  voice_id TEXT,
  voice_kind TEXT CHECK (voice_kind IN ('cloned','preset')),
  target_model TEXT,
  is_a23 INTEGER NOT NULL DEFAULT 0
      CHECK (is_a23 IN (0,1) AND (is_a23 = 0 OR source_type = 'local_reference'
                                  OR voice_kind = 'cloned')),
  ref_audio_path TEXT,
  ref_audio_sha256 TEXT,
  ref_audio_bytes INTEGER,
  ref_audio_duration_ms INTEGER,
  ref_audio_sample_rate INTEGER,
  ref_audio_channels INTEGER,
  ref_audio_original_name TEXT,
  is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0,1)),
  enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  sort_order INTEGER NOT NULL DEFAULT 100,
  note TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_by TEXT,
  updated_at TEXT,
  deleted_at TEXT,
  CHECK (source_type = 'cloud_voice_id' OR voice_kind IS NULL OR voice_kind = 'preset')
);
INSERT INTO voices_new(id, name, source_type, voice_id, voice_kind, target_model,
  is_a23, ref_audio_path, ref_audio_sha256, ref_audio_bytes, ref_audio_duration_ms,
  ref_audio_sample_rate, ref_audio_channels, ref_audio_original_name, is_default,
  enabled, sort_order, note, created_by, created_at, updated_by, updated_at, deleted_at)
SELECT id, name, source_type, voice_id,
  CASE WHEN source_type='local_reference' AND voice_kind='cloned' THEN NULL
       ELSE voice_kind END,
  target_model, is_a23, ref_audio_path, ref_audio_sha256, ref_audio_bytes,
  ref_audio_duration_ms, ref_audio_sample_rate, ref_audio_channels,
  ref_audio_original_name, is_default, enabled, sort_order, note, created_by,
  created_at, updated_by, updated_at, deleted_at
FROM voices;
DROP TABLE voices;
ALTER TABLE voices_new RENAME TO voices;
CREATE UNIQUE INDEX IF NOT EXISTS idx_voice_default ON voices(is_default) WHERE is_default = 1;
CREATE INDEX IF NOT EXISTS idx_voice_list
    ON voices(deleted_at, enabled, is_default DESC, sort_order, name);
""")


def _migrate(conn):
    """给已存在的库补 v4 列（幂等；SQLite 不支持 IF NOT EXISTS 的 ADD COLUMN）。"""
    adds = {
        "workspaces": [("last_voice_entry_id", "TEXT")],
        "subtitles": [
            ("audio_voice_entry_id", "TEXT"),
            ("audio_voice_name", "TEXT"),
            ("audio_is_a23", "INTEGER"),
            ("cv_voice_entry_id", "TEXT"),
            ("cv_voice_name", "TEXT"),
        ],
        "audio_history": [("reason", "TEXT")],
    }
    for table, cols in adds.items():
        try:
            have = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
        except sqlite3.OperationalError:
            continue
        for name, typ in cols:
            if name not in have:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, typ))
    _rebuild_voices(conn)


def init_db():
    conn = get_conn()
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.execute(
        "INSERT OR IGNORE INTO settings(id, updated_at, updated_by) VALUES (1, ?, NULL)",
        (now_iso(),))


def q(sql, args=()):
    return get_conn().execute(sql, args).fetchall()


def q1(sql, args=()):
    return get_conn().execute(sql, args).fetchone()


def ex(sql, args=()):
    return get_conn().execute(sql, args)


def jdump(v):
    return None if v is None else json.dumps(v, ensure_ascii=False)


def jload(v, default=None):
    if v is None:
        return default
    try:
        return json.loads(v)
    except Exception:
        return default


class Txn(object):
    """BEGIN IMMEDIATE 事务，用于 rev 乐观锁。"""

    def __init__(self):
        self.conn = get_conn()

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            try:
                self.conn.execute("ROLLBACK")
            except Exception:
                pass
        return False


def check_rev(conn, workspace_id, base_rev):
    row = conn.execute(
        "SELECT rev, status FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
    if row is None or row["status"] == "deleted":
        return None
    if base_rev is not None and int(base_rev) != int(row["rev"]):
        return int(row["rev"])
    return None


def bump_rev(conn, workspace_id):
    conn.execute(
        "UPDATE workspaces SET rev = rev + 1, updated_at=? WHERE id=?",
        (now_iso(), workspace_id))
    row = conn.execute("SELECT rev FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
    return int(row["rev"]) if row else 0


def cleanup_presence(ttl_s):
    cutoff = time.time() - float(ttl_s)
    ex("DELETE FROM presence WHERE last_seen_at < ?", (cutoff,))


def kv_get(key, default=None):
    try:
        row = q1("SELECT value FROM settings_kv WHERE key=?", (key,))
    except sqlite3.OperationalError:
        return default
    return row["value"] if row else default


def kv_set(key, value):
    ex("INSERT INTO settings_kv(key, value) VALUES(?, ?) "
       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
