# -*- coding: utf-8 -*-
"""配置中心。

优先级（写死，不得反转）：
  ① 管理页覆盖值  instance/conf/runtime_overrides.json
  ② 环境变量      DWMV_QWEN_API_KEY / DWMV_ALIYUN_BASE_URL ...
  ③ 密钥文件      instance/conf/secrets.env
  ④ 代码内置默认  本文件的 DEFAULTS

覆盖文件按 mtime 判断是否重载；保存即时生效，不重启。
任何位置都不打印、不返回 API Key 明文（管理页只给掩码，且仅 override 来源）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

try:
    import tomllib  # Python 3.11+
except Exception:  # pragma: no cover
    tomllib = None

from .util import mask_key, now_iso

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------

APP_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(APP_DIR)
SOURCE_DIR = os.path.dirname(BACKEND_DIR)          # sourseDim
PROJECT_DIR = os.path.dirname(SOURCE_DIR)          # dwMovieVoiceMaker

INSTANCE_DIR = os.environ.get("DWMV_INSTANCE_DIR") or os.path.join(PROJECT_DIR, "instance")
CONF_DIR = os.path.join(INSTANCE_DIR, "conf")
BACKUPS_DIR = os.path.join(CONF_DIR, "backups")
APP_TOML = os.path.join(CONF_DIR, "app.toml")
SECRETS_ENV = os.path.join(CONF_DIR, "secrets.env")
USER_KEYS_DIR = os.path.join(CONF_DIR, "user_keys")
OVERRIDES = os.path.join(CONF_DIR, "runtime_overrides.json")
DATA_DIR = os.path.join(INSTANCE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "db", "app.db")
WORKSPACES_DIR = os.path.join(DATA_DIR, "workspaces")
TRASH_DIR = os.path.join(DATA_DIR, "trash")
LOGS_DIR = os.path.join(INSTANCE_DIR, "logs")
RUNTIME_DIR = os.path.join(INSTANCE_DIR, "runtime")
MODELS_DIR = os.path.join(INSTANCE_DIR, "models")
VOICES_ASSETS_DIR = os.path.join(INSTANCE_DIR, "assets", "voices")
PREVIEW_DIR = os.path.join(DATA_DIR, "preview")

BASE_URL_WHITELIST = [
    "https://dashscope.aliyuncs.com",
    "https://dashscope-intl.aliyuncs.com",
]

# 云端复刻音色（voice-enrollment）实测 403、已决定不申请开通。
# 🔒 这**不是**启动阻塞项：启动自检遇到 403 只提示，绝不拒绝启动、绝不静默回退到其他音色。
A23_CLOUD_UNAVAILABLE_REASON = (
    "云端复刻音色（voice-enrollment）当前不可用：实测返回 403，"
    "已决定不修改 Key 权限、不申请开通。a23 仅能通过本地 Seed-VC 变声"
    "（mode=cv + a23 音色条目）获得；TTS 直出 a23 需先开通复刻。")

MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")
VOICE_RE = re.compile(r"^[A-Za-z0-9._-]{2,80}$")
KEY_RE = re.compile(r"^[\x21-\x7e]{8,256}$")
# 兼容两种命名：秒级（旧备份仍在用）与毫秒级（新写入，避免同秒覆盖）
BACKUP_RE = re.compile(
    r"^runtime_overrides\.json\.bak-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}(\.\d{3})?Z$")

# 可被管理页覆盖的键（点号路径）
OVERRIDABLE = {
    "aliyun.api_key": "str",
    "aliyun.base_url": "str",
    "asr.model_short": "str",
    "asr.model_long": "str",
    "asr.connect_timeout_s": "int",
    "asr.read_timeout_s": "int",
    "asr.max_retries": "int",
    "asr.concurrency": "int",
    "tts.model": "str",
    "tts.voice": "str",
    "tts.voice_kind": "str",
    "tts.timeout_s": "int",
    "tts.max_retries": "int",
    "tts.concurrency": "int",
    "cv.enabled": "bool",
    "cv.reference": "str",
    "cv.timeout_s": "int",
    "cv.max_retries": "int",
    "limits.user_max_active_jobs": "int",
}

INT_RANGES = {
    "asr.connect_timeout_s": (1, 60),
    "asr.read_timeout_s": (10, 1800),
    "asr.max_retries": (0, 5),
    "asr.concurrency": (1, 4),
    "tts.timeout_s": (5, 300),
    "tts.max_retries": (0, 5),
    "tts.concurrency": (1, 4),
    "cv.timeout_s": (10, 900),
    "cv.max_retries": (0, 3),
    "limits.user_max_active_jobs": (1, 10),
}

DEFAULTS = {
    "server": {"host": "0.0.0.0", "port": 47613, "fallback_port": 47614},
    "aliyun": {"region": "cn", "base_url": "https://dashscope.aliyuncs.com"},
    "limits": {
        "max_upload_bytes": 2147483648,
        "max_duration_ms": 10800000,
        "max_subtitles": 5000,
        "max_text_chars": 200,
        "user_max_active_jobs": 3,
    },
    "queue": {
        "worker_poll_interval_ms": 1000,
        "lease_seconds": 300,
        "max_retries": 2,
        "concurrency": {"media_process": 2, "asr": 2, "tts": 3, "cv": 4, "export": 1},
    },
    "presence": {"heartbeat_interval_s": 20, "ttl_s": 60, "list_poll_interval_s": 15},
    "asr": {
        "short_threshold_s": 300,
        "model_short": "qwen-audio-3.1-asr-flash",
        "model_long": "qwen-audio-3.1-asr-flash-filetrans",
        "poll_interval_s": 3,
        "poll_timeout_s": 3600,
        "chunk_target_s": 270,
        "chunk_min_s": 180,
        "silence_min_ms": 400,
        "hard_cut_overlap_ms": 500,
        "max_chars": 18,
        "hard_max_chars": 26,
        "max_duration_ms": 6000,
        "max_gap_ms": 600,
        "min_chars": 2,
        "min_duration_ms": 500,
        "connect_timeout_s": 10,
        "read_timeout_s": 300,
        "max_retries": 3,
        "concurrency": 2,
    },
    "tts": {
        "model": "qwen-audio-3.1-tts-plus",
        "voice": "xunanchuan_v3.1",
        "voice_kind": "preset",
        "format": "pcm",
        "sample_rate": 22050,
        "use_sse": True,
        "rate": 1.0,
        "volume": 50,
        "concurrency": 3,
        "min_interval_ms": 350,
        "max_retries": 3,
        "timeout_s": 30,
    },
    "cv": {
        "enabled": False,
        "reference": "instance/voice_ref/a23_ref.wav",
        "queue": "cv",
        "concurrency": 4,
        "timeout_s": 120,
        "max_retries": 2,
        "circuit_break_count": 3,
        "max_prompt_length_s": 3.0,
        "diffusion_steps": 10,
        "inference_cfg_rate": 0.7,
        "fp16": False,
        "threads": 4,
        "interop_threads": 1,
        "batch_chunk": 8,
    },
    "export": {
        "video_codec": "libx264",
        "crf": 18,
        "preset": "medium",
        "pix_fmt": "yuv420p",
        "audio_codec": "aac",
        "audio_bitrate": "192k",
        "audio_sample_rate": 48000,
        "audio_channels": 2,
        "overflow_policy": "keep",
        "fade_out_ms": 20,
    },
    "security": {"log_redact_patterns": [], "admin_usernames": []},
    # 音色管理的安全/计费边界（部署期专属，不可在管理页调）
    "voices": {
        "max_upload_bytes": 10485760,
        "min_duration_s": 5,
        "max_duration_s": 60,
        "min_sample_rate": 16000,
        "allowed_formats": ["wav", "mp3", "m4a"],
        "preview_text": "这是音色试听。",
        "preview_cache_hours": 24,
        "preview_rate_limit_per_min": 10,
        "history_keep": 3,
    },
    "paths": {
        "ffmpeg": "",
        "ffprobe": "",
        "vc_python": "",
        "seedvc_dir": "",
        "seedvc_script": "",
        "models_dir": "",
    },
}


def _deep_merge(base, over):
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _get_path(d, dotted):
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_path(d, dotted, value):
    parts = dotted.split(".")
    cur = d
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    cur[parts[-1]] = value


def _del_path(d, dotted):
    parts = dotted.split(".")
    cur = d
    for p in parts[:-1]:
        if not isinstance(cur, dict) or p not in cur:
            return
        cur = cur[p]
    cur.pop(parts[-1], None)


def parse_env_file(path):
    out = {}
    if not os.path.isfile(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k:
                out[k] = v
    return out


# ---------------------------------------------------------------------------
# 修订4：用户自有 Key（instance/conf/user_keys/<user_id>.json，600/目录 700）
# 优先级：用户 > override > env > secrets。明文绝不进日志/接口/审计。
# ---------------------------------------------------------------------------


def _user_key_file(uid):
    return os.path.join(USER_KEYS_DIR, "%s.json" % uid)


class UserKeyError(Exception):
    """用户 Key 文件存在但不可用（H-3：不得静默回落）。"""


def get_user_key(uid):
    """H-3：文件不存在=未设置（可回落系统）；存在但损坏/缺字段=错误（不得静默回落）。"""
    if not uid:
        return None
    p = _user_key_file(uid)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f) or {}
    except (OSError, ValueError):
        raise UserKeyError("用户 Key 文件损坏或不可读：%s" % uid)
    k = d.get("api_key")
    if not isinstance(k, str) or not k.strip():
        raise UserKeyError("用户 Key 文件缺少有效 api_key：%s" % uid)
    return k


def set_user_key(uid, key):
    """H-3：原子写（tmp+rename），目录 700 / 文件 600。"""
    os.makedirs(USER_KEYS_DIR, exist_ok=True)
    os.chmod(USER_KEYS_DIR, 0o700)
    p = _user_key_file(uid)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"api_key": key, "updated_at": now_iso()}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def del_user_key(uid):
    try:
        os.remove(_user_key_file(uid))
        return True
    except OSError:
        return False


def key_for_user(uid):
    """返回 (key, source)；用户 Key 优先；用户 Key 损坏 → 明确报错不静默回落。"""
    try:
        uk = get_user_key(uid)
    except UserKeyError as e:
        from .errors import ApiError
        raise ApiError(422, "USER_KEY_INVALID", str(e),
                       {"hint": "请到设置页重新保存或清除自有 Key"}) from None
    if uk:
        return uk, "user"
    cfg = CONFIG.get()
    return cfg.get("_api_key"), cfg.get("_api_key_source")


class ConfigStore(object):
    """线程安全的配置快照。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._cache = None
        self._ov_mtime = None
        self._ov = {}
        self._rev = 0
        self._updated_at = None
        self._updated_by = None
        self._warnings = []

    # -- 基础读取 ---------------------------------------------------------
    def _read_app_toml(self):
        if not os.path.isfile(APP_TOML):
            return {}
        with open(APP_TOML, "rb") as f:
            return tomllib.load(f)

    def _reload_overrides(self):
        try:
            st = os.stat(OVERRIDES)
        except OSError:
            self._ov = {}
            self._rev = 0
            self._updated_at = None
            self._updated_by = None
            self._ov_mtime = None
            return
        if self._ov_mtime == st.st_mtime:
            return
        try:
            with open(OVERRIDES, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            self._ov = {}
            return
        self._ov_mtime = st.st_mtime
        self._rev = int(raw.get("rev") or 0)
        self._updated_at = raw.get("updated_at")
        self._updated_by = raw.get("updated_by")
        ov = {}
        for sec in ("aliyun", "asr", "tts", "cv", "limits"):
            if isinstance(raw.get(sec), dict):
                ov[sec] = raw[sec]
        # 丢弃未知键（告警，不删除文件内容）
        for sec, kv in list(ov.items()):
            for k in list(kv.keys()):
                if "%s.%s" % (sec, k) not in OVERRIDABLE:
                    self._warnings.append("未识别的配置键 %s.%s，已忽略" % (sec, k))
                    kv.pop(k)
        self._ov = ov

    def _build(self):
        toml = self._read_app_toml()
        cfg = _deep_merge(DEFAULTS, toml)
        env = dict(os.environ)
        secrets = parse_env_file(SECRETS_ENV)

        # 环境变量覆盖（部署期）
        if env.get("DWMV_ALIYUN_REGION"):
            cfg["aliyun"]["region"] = env["DWMV_ALIYUN_REGION"]
        if env.get("DWMV_ALIYUN_BASE_URL"):
            cfg["aliyun"]["base_url"] = env["DWMV_ALIYUN_BASE_URL"]
        if env.get("DWMV_ALIYUN_COMPATIBLE_MODE_URL"):
            cfg["aliyun"]["compatible_mode_url"] = env["DWMV_ALIYUN_COMPATIBLE_MODE_URL"]

        # 管理页覆盖（最高）
        self._reload_overrides()
        cfg = _deep_merge(cfg, self._ov)

        # API Key 优先级链（L10：secrets DWMV 先于 env QWEN_API 别名，符合 06 §2.2）
        api_key = None
        api_key_source = "none"
        if _get_path(self._ov, "aliyun.api_key"):
            api_key = _get_path(self._ov, "aliyun.api_key")
            api_key_source = "override"
        elif env.get("DWMV_QWEN_API_KEY"):
            api_key = env["DWMV_QWEN_API_KEY"]
            api_key_source = "env"
        elif secrets.get("DWMV_QWEN_API_KEY"):
            api_key = secrets["DWMV_QWEN_API_KEY"]
            api_key_source = "secrets_env"
        elif env.get("QWEN_API"):
            api_key = env["QWEN_API"]
            api_key_source = "env"
        elif secrets.get("QWEN_API"):
            api_key = secrets["QWEN_API"]
            api_key_source = "secrets_env"

        cfg["_api_key"] = api_key
        cfg["_api_key_source"] = api_key_source
        cfg["_rev"] = self._rev
        cfg["_updated_at"] = self._updated_at
        cfg["_updated_by"] = self._updated_by

        # base_url 白名单：非白名单 → 启动失败（L11/E-17，不静默回落）
        if cfg["aliyun"].get("base_url") not in BASE_URL_WHITELIST:
            raise RuntimeError(
                "aliyun.base_url=%r 不在官方白名单内（仅允许 %s），拒绝启动"
                % (cfg["aliyun"].get("base_url"), " / ".join(BASE_URL_WHITELIST)))
        if cfg["tts"].get("voice_kind") not in ("cloned", "preset"):
            cfg["tts"]["voice_kind"] = "preset"
        # cloned 不无条件降级（评审定案）：保留管理员配置；
        # 云端复刻是否可用由启动期 query_voice 自检判定，失败只告警（见 main/doctor）。
        cfg["tts"]["_requested_voice_kind"] = cfg["tts"]["voice_kind"]
        return cfg

    def get(self):
        with self._lock:
            # H1：overrides 文件 mtime 变化 → 重建快照（worker 热重载）
            try:
                mt = os.stat(OVERRIDES).st_mtime
            except OSError:
                mt = None
            if self._cache is None or mt != self._ov_mtime:
                self._cache = self._build()
            return self._cache

    def invalidate(self):
        with self._lock:
            self._cache = None
            self._ov_mtime = None

    def warnings(self):
        with self._lock:
            return list(self._warnings)

    # -- 来源标签 ---------------------------------------------------------
    def source_of(self, dotted):
        sec, key = dotted.split(".", 1)
        with self._lock:
            self._reload_overrides()
            if isinstance(self._ov.get(sec), dict) and key in self._ov[sec]:
                return "override"
        env = os.environ
        if dotted == "aliyun.base_url" and env.get("DWMV_ALIYUN_BASE_URL"):
            return "env"
        return "app.toml"

    # -- 管理页视图 -------------------------------------------------------
    def admin_view(self):
        cfg = self.get()
        src = self.source_of
        key_source = cfg["_api_key_source"]
        display_map = {
            "env": "（来自环境变量 DWMV_QWEN_API_KEY，不显示）",
            "secrets_env": "（来自 instance/conf/secrets.env，不显示）",
            "builtin": "（代码内置默认值，不显示）",
            "none": "（未配置 API Key，语音识别与配音不可用）",
        }
        vk = cfg["tts"]["voice_kind"]
        return {
            "rev": cfg["_rev"],
            "updated_at": cfg["_updated_at"],
            "updated_by": cfg["_updated_by"],
            "aliyun": {
                "api_key_source": key_source,
                "api_key_masked": mask_key(cfg["_api_key"]) if key_source == "override" else None,
                "api_key_display": display_map.get(key_source),
                "api_key_set": bool(cfg["_api_key"]),
                "base_url": cfg["aliyun"]["base_url"],
                "base_url_source": src("aliyun.base_url"),
                "region": cfg["aliyun"]["region"],
            },
            "asr": {
                "model_short": cfg["asr"]["model_short"],
                "model_short_source": src("asr.model_short"),
                "model_long": cfg["asr"]["model_long"],
                "model_long_source": src("asr.model_long"),
                "connect_timeout_s": cfg["asr"]["connect_timeout_s"],
                "read_timeout_s": cfg["asr"]["read_timeout_s"],
                "max_retries": cfg["asr"]["max_retries"],
                "concurrency": cfg["asr"]["concurrency"],
            },
            "tts": {
                "model": cfg["tts"]["model"],
                "model_source": src("tts.model"),
                "voice": cfg["tts"]["voice"],
                "voice_source": src("tts.voice"),
                "voice_kind": vk,
                "voice_kind_requested": cfg["tts"].get("_requested_voice_kind", vk),
                "produces_a23": vk == "cloned",
                "voice_registered": None,
                "timeout_s": cfg["tts"]["timeout_s"],
                "max_retries": cfg["tts"]["max_retries"],
                "concurrency": cfg["tts"]["concurrency"],
            },
            "cv": {
                "enabled": bool(cfg["cv"]["enabled"]),
                "enabled_source": src("cv.enabled"),
                "reference": cfg["cv"]["reference"],
                "concurrency": cfg["cv"]["concurrency"],
                "queue": cfg["cv"]["queue"],
                "timeout_s": cfg["cv"]["timeout_s"],
                "max_retries": cfg["cv"]["max_retries"],
                "available": None,
                "unavailable_reason": None,
            },
            "limits": {"user_max_active_jobs": cfg["limits"]["user_max_active_jobs"]},
            "known_models_hint": {
                "asr_short": ["qwen-audio-3.1-asr-flash"],
                "asr_long": ["qwen-audio-3.1-asr-flash-filetrans"],
                "tts": ["qwen-audio-3.1-tts-plus"],
                "tts_preset_voices": [
                    "xunanchuan_v3.1", "longanfengyue_v3.1",
                    "longanhuan_v3.1", "longanlingxin_v3.1",
                ],
                "voice_enrollment_model": "voice-enrollment",
            },
            "base_url_allowed": list(BASE_URL_WHITELIST),
        }

    # -- 写入 -------------------------------------------------------------
    def _load_raw(self):
        if os.path.isfile(OVERRIDES):
            with open(OVERRIDES, "r", encoding="utf-8") as f:
                return json.load(f)
        return {"rev": 0}

    def _backup(self):
        # L6 定案：完整快照存 instance/conf/backups/，目录 700 / 文件 600，
        # 绝不经 API/导出/同步下发（不在 data/ 或 frontend/dist 下）。
        os.makedirs(BACKUPS_DIR, exist_ok=True)
        os.chmod(BACKUPS_DIR, 0o700)
        # B4：文件名带毫秒并保证唯一——apply 与 rollback 落在同一秒时，
        # 旧命名会互相覆盖，导致 rollback 读回的是「改动后」快照而静默失效。
        t = time.time()
        stem = "runtime_overrides.json.bak-" + time.strftime(
            "%Y-%m-%dT%H-%M-%S", time.gmtime(t))
        ms = int((t - int(t)) * 1000)
        dst = os.path.join(BACKUPS_DIR, "%s.%03dZ" % (stem, ms))
        for _ in range(1000):
            if not os.path.exists(dst):
                break
            ms = (ms + 1) % 1000
            dst = os.path.join(BACKUPS_DIR, "%s.%03dZ" % (stem, ms))
        if os.path.isfile(OVERRIDES):
            with open(OVERRIDES, "rb") as f:
                data = f.read()
        else:
            # B4：首次改动前还没有 overrides 文件，也要留一份「空快照」，
            # 否则第一次 apply 之后无法回滚到改动前（= 全部默认值）。
            data = b'{\n  "rev": 0\n}'
        with open(dst, "wb") as f:
            f.write(data)
        os.chmod(dst, 0o600)
        baks = sorted(
            [n for n in os.listdir(BACKUPS_DIR) if n.startswith("runtime_overrides.json.bak-")])
        for old in baks[:-10]:
            try:
                os.remove(os.path.join(BACKUPS_DIR, old))
            except OSError:
                pass

    def _atomic_write(self, raw):
        tmp = OVERRIDES + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, OVERRIDES)
        os.chmod(OVERRIDES, 0o600)

    def apply(self, changes, actor):
        """changes: {dotted_key: value}。返回新的 rev。"""
        with self._lock:
            raw = self._load_raw()
            self._backup()
            for dotted, value in changes.items():
                sec, key = dotted.split(".", 1)
                raw.setdefault(sec, {})
                if value is None:
                    raw[sec].pop(key, None)
                else:
                    raw[sec][key] = value
            raw["rev"] = int(raw.get("rev") or 0) + 1
            raw["updated_at"] = now_iso()
            raw["updated_by"] = actor
            self._atomic_write(raw)
            self._ov_mtime = None
            self._cache = None
            return raw["rev"]

    def rollback(self, backup_name, actor):
        with self._lock:
            src = os.path.join(BACKUPS_DIR, backup_name)
            if not os.path.isfile(src):
                raise FileNotFoundError(backup_name)
            raw = self._load_raw()
            self._backup()
            with open(src, "r", encoding="utf-8") as f:
                data = json.load(f)
            # B4：备份本身就是完整快照，直接写回（删除原 pop 循环，避免清空配置）
            data["rev"] = int(raw.get("rev") or 0) + 1
            data["updated_at"] = now_iso()
            data["updated_by"] = actor
            self._atomic_write(data)
            self._ov_mtime = None
            self._cache = None
            return data["rev"]

    def reset(self, actor):
        with self._lock:
            raw = self._load_raw()
            self._backup()
            # M2：持久化只含 rev 的最小 overrides，避免 rev 倒退
            new_rev = int(raw.get("rev") or 0) + 1
            self._atomic_write({"rev": new_rev, "updated_at": now_iso(),
                                "updated_by": actor})
            self._ov_mtime = None
            self._cache = None
            return new_rev

    def list_backups(self):
        if not os.path.isdir(BACKUPS_DIR):
            return []
        return sorted(
            [n for n in os.listdir(BACKUPS_DIR)
             if n.startswith("runtime_overrides.json.bak-") and BACKUP_RE.match(n)])


CONFIG = ConfigStore()


def validate_override(dotted, value):
    """返回 None 表示合法；否则返回中文原因。"""
    typ = OVERRIDABLE.get(dotted)
    if typ is None:
        return "该字段不支持在管理页修改"
    if dotted == "aliyun.api_key":
        if value is None:
            return None
        if not isinstance(value, str) or not KEY_RE.match(value):
            return "格式非法：仅允许可见 ASCII，长度 8–256"
        return None
    if dotted == "aliyun.base_url":
        if value not in BASE_URL_WHITELIST:
            return "基址不在白名单内（仅允许 %s）" % " / ".join(BASE_URL_WHITELIST)
        return None
    if typ == "bool":
        return None if isinstance(value, bool) else "必须是布尔值"
    if typ == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            return "必须是整数"
        lo, hi = INT_RANGES.get(dotted, (None, None))
        if lo is not None and not (lo <= value <= hi):
            return "取值必须在 %d–%d 之间" % (lo, hi)
        return None
    # str
    if not isinstance(value, str) or not value.strip():
        return "不能为空"
    if dotted in ("asr.model_short", "asr.model_long", "tts.model"):
        if not MODEL_RE.match(value):
            return "格式非法：仅允许字母/数字/点/下划线/连字符，长度 3–80"
    if dotted == "tts.voice":
        if not VOICE_RE.match(value):
            return "格式非法：仅允许字母/数字/点/下划线/连字符，长度 2–80"
    if dotted == "tts.voice_kind":
        if value not in ("cloned", "preset"):
            return "只能取 cloned 或 preset"
        if value == "cloned":
            return ("云端复刻音色（voice-enrollment）当前不可用（实测 403），"
                    "不能设为内置音色类型；需要 a23 请用 a23 音色条目 + mode=cv")
        return None
    if dotted == "cv.reference":
        if ".." in value or value.startswith("/") or "\\" in value:
            return "必须是相对路径且不得包含 .."
    return None
