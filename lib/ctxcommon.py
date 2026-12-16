"""Context Ecosystem の共通ヘルパー（設定・状態ファイル・時刻・パス・ハブ連携）。"""
from __future__ import annotations

import datetime as _dt
import fnmatch
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.yaml"
STATE_DIR = BASE_DIR / "state"
HOME = Path.home()

# Windows のコンソール（cp932）で日本語が化けないように
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ------------------------------------------------------------------ 設定
def expand(p: str | os.PathLike, base: Path | None = None) -> Path:
    s = os.path.expandvars(str(p))
    if s.startswith("~"):
        s = str(HOME) + s[1:]
    path = Path(s)
    if not path.is_absolute() and base is not None:
        path = base / path
    return path


def load_config() -> dict[str, Any]:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg["_root"] = expand(cfg.get("context_root", "~/.claude/docs"))
    return cfg


def root_path(cfg: dict, rel: str) -> Path:
    return expand(rel, cfg["_root"])


# ------------------------------------------------------------------ 状態ファイル
def load_state(name: str) -> dict[str, Any]:
    p = STATE_DIR / f"{name}.json"
    if not p.exists():
        return {}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_state(name: str, data: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write(STATE_DIR / f"{name}.json", json.dumps(data, ensure_ascii=False, indent=1))


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------------------ 時刻
def now_local() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def iso(t: _dt.datetime | float | None = None) -> str:
    """RFC 3339 の date-time（UTC オフセット付き、秒まで）。"""
    if t is None:
        t = now_local()
    elif isinstance(t, (int, float)):
        t = _dt.datetime.fromtimestamp(t).astimezone()
    elif t.tzinfo is None:
        t = t.astimezone()
    return t.isoformat(timespec="seconds")


def parse_iso(s: str) -> _dt.datetime | None:
    if not s:
        return None
    try:
        s2 = s.replace("Z", "+00:00")
        d = _dt.datetime.fromisoformat(s2)
        return d if d.tzinfo else d.astimezone()
    except ValueError:
        return None


def today() -> str:
    return now_local().strftime("%Y-%m-%d")


# ------------------------------------------------------------------ パス・名前
_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def safe_name(s: str, limit: int = 40) -> str:
    s = _BAD.sub("_", s).strip(" ._")
    s = re.sub(r"\s+", " ", s)
    return (s[:limit].rstrip(" ._")) or "untitled"


def file_uri(p: Path) -> str:
    return Path(p).resolve().as_uri()


def match_any(rel_posix: str, patterns: list[str]) -> bool:
    for pat in patterns or []:
        if fnmatch.fnmatch(rel_posix, pat):
            return True
        # "dir/**" は dir 配下すべて
        if pat.endswith("/**") and (rel_posix + "/").startswith(pat[:-2]):
            return True
    return False


# ------------------------------------------------------------------ ハブ（pc-automation/hub）連携
def run_log(tool_id: str):
    """ハブがあれば実行記録を残す。無くても動く。"""
    try:
        sys.path.insert(0, str(HOME / "pc-automation" / "hub"))
        from autolib import RunLog  # type: ignore

        return RunLog(tool_id)
    except Exception:
        class _Dummy:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __getattr__(self, name):
                return lambda *a, **k: None

        return _Dummy()
