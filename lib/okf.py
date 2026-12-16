"""OKF (Open Knowledge Format) v0.3 の読み書きヘルパー。

仕様の要点（references/OKF_v0.3_要点.md に詳しく書いた）:
- バンドル = Markdown ファイルのディレクトリツリー。index.md / log.md は予約名。
- コンセプト = 予約名以外の .md で、YAML frontmatter（先頭行が "---"）に空でない `type` を持つもの。
- frontmatter は YAML 1.2 のマッピング。重複キー禁止。数値・真偽値に見える文字列はクォートする。
- 時刻は RFC 3339（オフセット付き date-time か date）。
- パス・リンクは URI 参照（RFC 3986）。空白や非 ASCII はパーセントエンコード。"/" 始まりはバンドルルート基準。
- 独自キーは `x-<producer>-<name>`（ここでは x-ctx-*）。
- index.md: frontmatter なし（ルートだけ okf_version/title/description/license 可）。
  "# 見出し" と "* [Title](url) - 説明" の箇条書き。
- log.md: frontmatter なし。"## YYYY-MM-DD" の日付見出しを新しい順に、その下に箇条書き。
"""
from __future__ import annotations

import os
import re
import urllib.parse
from pathlib import Path
from typing import Any, Iterable

import yaml

from ctxcommon import atomic_write, today

OKF_VERSION = "0.3"
RESERVED = {"index.md", "log.md"}


# ------------------------------------------------------------------ YAML
class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader, node, deep=False):
    keys = set()
    for k_node, _ in node.value:
        k = loader.construct_object(k_node, deep=deep)
        if k in keys:
            raise yaml.constructor.ConstructorError(None, None, f"重複キー: {k}", k_node.start_mark)
        keys.add(k)
    return loader.construct_mapping(node, deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _clean(v: Any) -> Any:
    """null / 空文字 / 空リストは「無い」と同じなので書かない。"""
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            x = _clean(x)
            if x is None or x == "" or x == [] or x == {}:
                continue
            out[k] = x
        return out
    if isinstance(v, list):
        return [_clean(x) for x in v if x is not None and x != ""]
    return v


def dump_frontmatter(fm: dict[str, Any]) -> str:
    body = yaml.safe_dump(
        _clean(fm), allow_unicode=True, sort_keys=False, default_flow_style=False, width=100000
    )
    return f"---\n{body}---\n"


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, str | None]:
    """(frontmatter, body, error)。frontmatter が無ければ (None, text, None)。"""
    if text.startswith("﻿"):
        text = text[1:]
    lines = text.split("\n")
    if not lines or lines[0].rstrip("\r") != "---":
        return None, text, None
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r") == "---":
            raw = "\n".join(lines[1:i])
            body = "\n".join(lines[i + 1 :])
            try:
                data = yaml.load(raw, Loader=_UniqueKeyLoader)
            except yaml.YAMLError as e:
                return None, body, f"YAML エラー: {e}".replace("\n", " ")
            if data is None:
                data = {}
            if not isinstance(data, dict):
                return None, body, "frontmatter がマッピングではない"
            return data, body, None
    return None, text, "frontmatter の閉じ '---' が無い"


def read_concept(path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, ""
    fm, body, _ = split_frontmatter(text)
    return fm, body


def write_concept(path: Path, fm: dict[str, Any], body: str) -> None:
    if not fm.get("type"):
        raise ValueError("OKF: type は必須")
    body = body.strip("\n") + "\n"
    atomic_write(Path(path), dump_frontmatter(fm) + "\n" + body)


def set_field(path: Path, key: str, value: Any) -> None:
    fm, body = read_concept(path)
    if fm is None:
        raise ValueError(f"{path} は OKF コンセプトではない")
    fm[key] = value
    write_concept(path, fm, body)


# ------------------------------------------------------------------ パス
def uri_path(rel_posix: str) -> str:
    """URI 参照としてエンコード（"/" はそのまま）。"""
    return urllib.parse.quote(rel_posix, safe="/#")


def bundle_ref(root: Path, target: Path) -> str:
    """バンドルルート基準の絶対パス（/md/...）。ルート外なら file:// URI。"""
    try:
        rel = Path(target).resolve().relative_to(Path(root).resolve())
        return "/" + uri_path(rel.as_posix())
    except ValueError:
        return Path(target).resolve().as_uri()


def rel_link(from_dir: Path, target: Path) -> str:
    rel = os.path.relpath(Path(target), Path(from_dir)).replace(os.sep, "/")
    return uri_path(rel)


def one_line(s: str, limit: int = 140) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ------------------------------------------------------------------ index.md
def _concepts_in(d: Path) -> list[tuple[Path, dict]]:
    out = []
    for p in d.iterdir():
        if p.is_file() and p.suffix.lower() == ".md" and p.name not in RESERVED and not p.name.startswith("."):
            fm, _ = read_concept(p)
            if fm and fm.get("type"):
                out.append((p, fm))
    return out


def write_index(d: Path, heading: str, subdir_desc: dict[str, str] | None = None,
                newest_first: bool = True, root_frontmatter: dict | None = None) -> None:
    """ディレクトリ d の index.md を作り直す（コンセプトとサブフォルダの一覧）。"""
    d = Path(d)
    if not d.is_dir():
        return
    subdir_desc = subdir_desc or {}
    lines: list[str] = []
    subs = sorted(
        [p for p in d.iterdir() if p.is_dir() and not p.name.startswith(".") and not p.name.endswith("_figures")],
        key=lambda p: p.name, reverse=newest_first,
    )
    if subs:
        lines += [f"# {heading}：フォルダ", ""]
        for s in subs:
            n_md = sum(1 for x in s.glob("*.md") if x.name not in RESERVED)
            desc = subdir_desc.get(s.name) or f"{n_md} 件"
            lines.append(f"* [{s.name}]({uri_path(s.name)}/) - {one_line(desc)}")
        lines.append("")
    concepts = sorted(_concepts_in(d), key=lambda t: t[0].name, reverse=newest_first)
    if concepts:
        lines += [f"# {heading}", ""]
        for p, fm in concepts:
            title = one_line(str(fm.get("title") or p.stem), 120).replace("[", "(").replace("]", ")")
            desc = one_line(str(fm.get("description") or fm.get("type")))
            lines.append(f"* [{title}]({uri_path(p.name)}) - {desc}")
        lines.append("")
    if not lines:
        lines = [f"# {heading}", ""]
    text = "\n".join(lines)
    if root_frontmatter:
        text = dump_frontmatter(root_frontmatter) + "\n" + text
    atomic_write(d / "index.md", text)


def write_root_index(root: Path, title: str, description: str, sections: dict[str, str]) -> None:
    """バンドルルートの index.md。既存の frontmatter は保持して okf_version だけ揃える。"""
    root = Path(root)
    idx = root / "index.md"
    fm: dict[str, Any] = {}
    if idx.exists():
        old, _ = read_concept(idx)
        fm = dict(old or {})
    fm["okf_version"] = OKF_VERSION
    fm.setdefault("title", title)
    fm.setdefault("description", description)
    lines = ["# フォルダ", ""]
    for name, desc in sections.items():
        if (root / name).exists():
            lines.append(f"* [{name}]({uri_path(name)}/) - {one_line(desc)}")
    concepts = sorted(_concepts_in(root), key=lambda t: t[0].name)
    if concepts:
        lines += ["", "# ドキュメント", ""]
        for p, cfm in concepts:
            lines.append(f"* [{one_line(str(cfm.get('title') or p.stem), 120)}]({uri_path(p.name)}) - "
                         f"{one_line(str(cfm.get('description') or cfm.get('type')))}")
    atomic_write(idx, dump_frontmatter(fm) + "\n" + "\n".join(lines) + "\n")


def reindex_tree(top: Path, heading_for, stop_at: Path | None = None, dirs: Iterable[Path] | None = None) -> None:
    """dirs（無ければ top 配下すべて）とその親（top まで）の index.md を作り直す。"""
    top = Path(top)
    targets: set[Path] = set()
    if dirs is None:
        targets.add(top)
        for p in top.rglob("*"):
            if p.is_dir() and not any(part.startswith(".") for part in p.relative_to(top).parts) \
                    and not p.name.endswith("_figures"):
                targets.add(p)
    else:
        for d in dirs:
            d = Path(d)
            while True:
                targets.add(d)
                if d == top or top not in d.parents:
                    break
                d = d.parent
    for d in sorted(targets, key=lambda p: len(p.parts), reverse=True):
        if d.exists():
            write_index(d, heading_for(d))


ROOT_SECTIONS = {
    "md": "AI が読みやすいよう Markdown 化したもの（会話ログ・変換済み資料・メール）。",
    "judgement": "判断基準（自動抽出した候補と、全 AI ツールに配る判断基準ダイジェスト）。",
    "raw": "ユーザー由来の元データ（録音・文書・メールの原本）。AI は書き込まない。",
}


def refresh_bundle(cfg: dict, dirs: Iterable[Path]) -> None:
    """触ったフォルダからルートまでの index.md と、ルート index.md を作り直す。raw/ には書かない。"""
    root = Path(cfg["_root"])
    targets: set[Path] = set()
    for d in dirs:
        d = Path(d)
        try:
            rel = d.resolve().relative_to(root.resolve())
        except ValueError:
            continue
        if rel.parts and rel.parts[0] == "raw":
            continue
        while d.resolve() != root.resolve():
            targets.add(d)
            d = d.parent
    for d in sorted(targets, key=lambda p: len(p.parts), reverse=True):
        if d.exists():
            rel = d.resolve().relative_to(root.resolve()).as_posix()
            write_index(d, rel)
    write_root_index(root, cfg.get("bundle_title", "Context"), cfg.get("bundle_description", ""), ROOT_SECTIONS)


# ------------------------------------------------------------------ log.md
_DATE_H = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*$")


def append_log(d: Path, entries: list[str], title: str = "更新ログ", max_entries: int = 25) -> None:
    """log.md の今日の見出しの先頭に箇条書きを足す（新しい順）。多すぎる時はまとめる。"""
    if not entries:
        return
    d = Path(d)
    p = d / "log.md"
    if len(entries) > max_entries:
        head = entries[: max_entries - 1]
        entries = head + [f"**Update** ほか {len(entries) - len(head)} 件"]
    bullets = [e if e.startswith("* ") else f"* {e}" for e in entries]
    day = today()
    if p.exists():
        lines = p.read_text(encoding="utf-8").split("\n")
    else:
        lines = [f"# {title}", ""]
    # 今日の見出しを探す
    for i, ln in enumerate(lines):
        m = _DATE_H.match(ln)
        if m and m.group(1) == day:
            j = i + 1
            while j < len(lines) and lines[j].strip() == "":
                j += 1
            lines[j:j] = bullets
            break
    else:
        # 最初の日付見出しの前（無ければ末尾）に今日の見出しを入れる
        pos = next((i for i, ln in enumerate(lines) if _DATE_H.match(ln)), len(lines))
        block = [f"## {day}", ""] + bullets + [""]
        lines[pos:pos] = block
    atomic_write(p, "\n".join(lines).rstrip("\n") + "\n")


# ------------------------------------------------------------------ 検証
_TS_KEYS = ("stale_after",)


def validate(root: Path, under: Path | None = None) -> dict[str, Any]:
    """OKF v0.3 適合チェック。errors が空なら適合。"""
    root = Path(root)
    scan = Path(under) if under else root
    res: dict[str, Any] = {"concepts": 0, "non_concepts": {}, "errors": [], "warnings": [], "reserved": 0}
    for dirpath, dirnames, filenames in os.walk(scan):
        dirnames[:] = [x for x in dirnames if not x.startswith(".")]
        for fn in filenames:
            if fn.startswith(".") or not fn.lower().endswith(".md"):
                continue
            p = Path(dirpath) / fn
            rel = p.relative_to(root).as_posix()
            try:
                text = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                res["errors"].append(f"{rel}: UTF-8 ではない")
                continue
            if fn in RESERVED:
                res["reserved"] += 1
                fm, body, err = split_frontmatter(text)
                is_root_index = fn == "index.md" and Path(dirpath).resolve() == root.resolve()
                if fm is not None and not is_root_index:
                    res["errors"].append(f"{rel}: index.md/log.md に frontmatter は書けない（ルート index.md を除く）")
                if fn == "log.md":
                    for ln in body.split("\n"):
                        if ln.startswith("## ") and not _DATE_H.match(ln):
                            res["errors"].append(f"{rel}: 日付見出しが YYYY-MM-DD でない: {ln[:40]}")
                continue
            fm, _, err = split_frontmatter(text)
            if err:
                res["errors"].append(f"{rel}: {err}")
                continue
            if fm is None or not str(fm.get("type") or "").strip():
                top = rel.split("/")[0] if "/" in rel else "(root)"
                res["non_concepts"][top] = res["non_concepts"].get(top, 0) + 1
                continue
            res["concepts"] += 1
            gen = fm.get("generated")
            if gen is not None and (not isinstance(gen, dict) or not gen.get("by")):
                res["errors"].append(f"{rel}: generated.by が無い")
            for s in fm.get("sources") or []:
                if not isinstance(s, dict) or not s.get("resource"):
                    res["errors"].append(f"{rel}: sources の各要素に resource が必要")
                elif " " in str(s.get("resource")) and "://" in str(s.get("resource")):
                    res["warnings"].append(f"{rel}: sources[].resource に未エンコードの空白")
            for k in list(fm.keys()):
                if k.startswith("x-") and not k.startswith("x-ctx-"):
                    res["warnings"].append(f"{rel}: 想定外の拡張キー {k}")
    return res
