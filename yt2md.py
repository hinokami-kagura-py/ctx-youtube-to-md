"""スキル5: YouTube の再生リストに入れた動画を文字起こしして OKF Markdown にする（取り込み済みは記録して新しい分だけ）。

流れ:
  1. config.yaml の youtube.playlists（限定公開の再生リスト）の動画一覧を yt-dlp で取る（ログイン不要）
  2. 未取り込みの動画だけ、youtube-transcript-api で字幕を取る（手動字幕 → 自動生成字幕。言語は ja → en の順）
  3. 字幕が無い動画は、音声だけ一時的に落として Whisper で文字起こしする
     （context-ecosystem の中に置いたときは raw2md と同じ GPU ロックを使う）
  4. md/youtube/YYYY-MM/<公開日>_<タイトル>_<動画ID>.md に書き、index.md と log.md を更新する
  要約（## 要約 と description）は Claude がスキルの手順で書き足す（x-ctx-summary: pending → done）。

使い方:
  python yt2md.py                         # 設定の再生リストを見て、未取り込みの動画を処理
  python yt2md.py --dry-run               # 取り込み予定の一覧だけ
  python yt2md.py --video <URL|ID> ...    # 再生リストに入れずに1本ずつ取り込む
  python yt2md.py --playlist <URL>        # 設定にない再生リストを一度だけ
  python yt2md.py --test-root <フォルダ>  # 本番の docs ではなく別フォルダに出す（動作確認用。状態も別）
  python yt2md.py pending-summaries       # 要約がまだの md の一覧（JSON）
  python yt2md.py set-summary <md> --description "1文" --summary-file <要約.md>
  python yt2md.py validate                # 出力先の OKF v0.3 適合チェック
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from ctxcommon import STATE_DIR, iso, load_config, load_state, root_path, run_log, safe_name, save_state, today  # noqa: E402
import okf  # noqa: E402

PRODUCER = "context-ecosystem-yt2md/0.1"
SUMMARY_PLACEHOLDER = "（未作成。ctx-youtube-to-md スキルが書き足す）"
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
CJK_LANGS = ("ja", "zh", "ko")


# ------------------------------------------------------------------ 設定・パス
def ycfg(cfg: dict) -> dict:
    return cfg.get("youtube") or {}


def out_top(cfg: dict) -> Path:
    return root_path(cfg, ycfg(cfg).get("out_subdir", "md/youtube"))


def video_id(s: str) -> str | None:
    s = s.strip()
    if ID_RE.match(s):
        return s
    u = urllib.parse.urlparse(s)
    if u.netloc.endswith("youtu.be"):
        cand = u.path.strip("/").split("/")[0]
        return cand if ID_RE.match(cand) else None
    q = urllib.parse.parse_qs(u.query)
    if "v" in q and ID_RE.match(q["v"][0]):
        return q["v"][0]
    m = re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})", u.path)
    return m.group(1) if m else None


def watch_url(vid: str) -> str:
    return f"https://www.youtube.com/watch?v={vid}"


def hms(sec: float) -> str:
    s = int(sec or 0)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


# ------------------------------------------------------------------ 一覧・メタデータ（yt-dlp）
def _ydl(extra: dict | None = None):
    import yt_dlp  # type: ignore

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noprogress": True,
            "ignore_no_formats_error": True}
    opts.update(extra or {})
    return yt_dlp.YoutubeDL(opts)


def list_playlist(url: str) -> tuple[str, list[dict]]:
    with _ydl({"extract_flat": "in_playlist"}) as y:
        info = y.extract_info(url, download=False)
    items = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        title = e.get("title") or ""
        if title in ("[Private video]", "[Deleted video]"):
            continue  # 非公開・削除済みは取れない
        items.append({"id": e["id"], "title": title})
    return info.get("title") or url, items


def video_meta(vid: str) -> dict:
    """タイトル・チャンネル・公開日・長さ・概要欄・チャプター。yt-dlp が失敗したら oEmbed（タイトルとチャンネルだけ）。"""
    try:
        with _ydl() as y:
            i = y.extract_info(watch_url(vid), download=False)
        d = i.get("upload_date") or ""
        return {
            "title": i.get("title") or vid,
            "channel": i.get("channel") or i.get("uploader") or "",
            "channel_url": i.get("channel_url") or i.get("uploader_url") or "",
            "published": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else "",
            "duration": int(i.get("duration") or 0),
            "description": i.get("description") or "",
            "chapters": [{"start": float(c.get("start_time") or 0), "title": c.get("title") or ""}
                         for c in (i.get("chapters") or [])],
            "language": i.get("language") or "",
            "live_status": i.get("live_status") or "",
            "meta_source": "yt-dlp",
        }
    except Exception as e:  # noqa: BLE001
        err = str(e)
        if "Private video" in err or "Video unavailable" in err or "removed" in err:
            raise
    q = urllib.parse.urlencode({"url": watch_url(vid), "format": "json"})
    with urllib.request.urlopen(f"https://www.youtube.com/oembed?{q}", timeout=20) as r:
        o = json.loads(r.read().decode("utf-8"))
    return {"title": o.get("title") or vid, "channel": o.get("author_name") or "",
            "channel_url": o.get("author_url") or "", "published": "", "duration": 0, "description": "",
            "chapters": [], "language": "", "live_status": "", "meta_source": "oembed"}


# ------------------------------------------------------------------ 字幕（youtube-transcript-api）
class Blocked(Exception):
    """YouTube にアクセスを止められた（短時間に取りすぎ）。この回は打ち切って次回に回す。"""


class NoCaption(Exception):
    pass


def fetch_captions(vid: str, langs: list[str]) -> dict:
    from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore

    api = YouTubeTranscriptApi()
    try:
        tl = api.list(vid)
        tr = None
        for finder in (tl.find_manually_created_transcript, tl.find_generated_transcript):
            try:
                tr = finder(langs)
                break
            except Exception:  # noqa: BLE001  NoTranscriptFound
                continue
        if tr is None:  # 指定言語が無い → 元の言語の字幕をそのまま使う
            tr = next(iter(tl), None)
        if tr is None:
            raise NoCaption("字幕が1つも無い")
        data = tr.fetch()
    except (NoCaption, Blocked):
        raise
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        if name in ("RequestBlocked", "IpBlocked", "TooManyRequests"):
            raise Blocked(name) from e
        if name in ("TranscriptsDisabled", "NoTranscriptFound", "NoTranscriptAvailable"):
            raise NoCaption(name) from e
        raise
    segs = [{"start": float(s.start), "text": s.text} for s in data]
    kind = "自動生成" if tr.is_generated else "手動"
    return {"segments": segs, "language": tr.language_code,
            "converter": f"YouTube 字幕（{tr.language_code}・{kind}）", "generated": tr.is_generated}


# ------------------------------------------------------------------ 字幕なし → Whisper
class SimpleWhisper:
    """単体で使うときの Whisper（GPU があれば使う。他の文字起こしとの GPU ロックはしない）。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._model = None

    def transcribe(self, p: Path) -> tuple[str, str]:
        import torch  # type: ignore
        import whisper  # type: ignore

        if self._model is None:
            dev = "cuda" if torch.cuda.is_available() else "cpu"
            self._model = whisper.load_model(self.cfg.get("whisper_model", "small"), device=dev)
        r = self._model.transcribe(str(p), language=self.cfg.get("whisper_language"))
        lines = [f"[{hms(seg.get('start', 0))}] {str(seg.get('text', '')).strip()}" for seg in r.get("segments") or []]
        text = "\n".join(lines) or (r.get("text") or "").strip() or "（音声が検出されなかった）"
        return text, f"whisper {self.cfg.get('whisper_model', 'small')}"

    def release_gpu(self) -> None:
        self._model = None


def make_transcriber(cfg: dict):
    """context-ecosystem の中に置いたときは raw2md の Converters（GPU ロック付き）、単体なら SimpleWhisper。"""
    rc = dict(cfg.get("raw2md") or {})
    rc["whisper_model"] = ycfg(cfg).get("whisper_model", rc.get("whisper_model", "small"))
    try:
        from raw2md import Converters  # type: ignore  # 遅延 import（重い）
    except ImportError:
        return SimpleWhisper(rc)
    return Converters(rc)


def whisper_transcribe(vid: str, cfg: dict, conv_holder: dict, lang_hint: str = "") -> dict:
    """lang_hint は yt-dlp が返す動画の言語。無ければ設定の whisper_language（auto なら Whisper の自動判定）。"""
    yc = ycfg(cfg)
    lang = (lang_hint or "").split("-")[0] or yc.get("whisper_language", "auto")
    lang_arg = None if lang in ("auto", "", None) else lang
    tmp = STATE_DIR / "yt_tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        with _ydl({"skip_download": False, "format": "bestaudio/best", "outtmpl": str(tmp / f"{vid}.%(ext)s"),
                   "ignore_no_formats_error": False}) as y:
            y.download([watch_url(vid)])
        files = [p for p in tmp.iterdir() if p.is_file() and p.name.startswith(vid)]
        if not files:
            raise RuntimeError("音声をダウンロードできなかった")
        if "conv" not in conv_holder:
            conv_holder["conv"] = make_transcriber(cfg)
        conv = conv_holder["conv"]
        conv.cfg["whisper_language"] = lang_arg  # None = 自動判定（transcribe が毎回読む）
        text, how = conv.transcribe(files[0])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)  # 音声は残さない
    segs = []
    for ln in text.split("\n"):
        m = re.match(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s*(.*)$", ln)
        if m:
            segs.append({"start": int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)),
                         "text": m.group(4)})
    if not segs:
        segs = [{"start": 0.0, "text": text}]
    return {"segments": segs, "language": lang_arg or "auto",
            "converter": f"{how}・{lang_arg or '言語自動判定'}（字幕が無いため音声から文字起こし）", "generated": True}


# ------------------------------------------------------------------ Markdown
def build_blocks(segs: list[dict], chapters: list[dict], lang: str, window: int) -> list[tuple]:
    """字幕の細切れを、チャプターと約 window 秒ごとの段落にまとめる。"""
    sep = "" if lang.startswith(CJK_LANGS) else " "
    chs = sorted(chapters or [], key=lambda c: c["start"])
    out: list[tuple] = []
    ci = 0
    cur: list[str] = []
    cur_start: float | None = None

    def flush():
        nonlocal cur, cur_start
        if cur:
            out.append(("p", cur_start or 0.0, sep.join(cur)))
        cur, cur_start = [], None

    for s in segs:
        t = float(s.get("start") or 0)
        txt = re.sub(r"\s+", " ", str(s.get("text") or "")).strip()
        if not txt:
            continue
        while ci < len(chs) and t >= chs[ci]["start"] - 0.5:
            flush()
            out.append(("h", chs[ci]["start"], chs[ci]["title"]))
            ci += 1
        if cur_start is None:
            cur_start = t
        cur.append(txt)
        long_enough = t - cur_start >= window
        sentence_end = txt.endswith(("。", ".", "?", "!", "？", "！"))
        if long_enough and (sentence_end or t - cur_start >= window * 1.5 or sep == ""):
            flush()
    flush()
    return out


def render(vid: str, meta: dict, cap: dict, playlist_title: str, window: int, desc_max: int) -> tuple[dict, str]:
    url = watch_url(vid)
    title = meta["title"]
    channel = meta["channel"] or "（チャンネル不明）"
    minutes = round(meta["duration"] / 60) if meta["duration"] else None
    length = f"約{minutes}分" if minutes else "長さ不明"
    fm = {
        "type": "Transcript",
        "title": title,
        "description": f"「{channel}」の YouTube 動画（{length}）の文字起こし。",
        "resource": url,
        "tags": ["youtube"],
        "sources": [{"id": "video", "resource": url, "title": title, "author": channel,
                     "last_modified": meta["published"] or None}],
        "generated": {"by": PRODUCER, "at": iso()},
        "x-ctx-converter": cap["converter"],
        "x-ctx-youtube-id": vid,
        "x-ctx-channel": channel,
        "x-ctx-published": meta["published"] or None,
        "x-ctx-duration-sec": meta["duration"] or None,
        "x-ctx-playlist": playlist_title or None,
        "x-ctx-summary": "pending",
    }
    ch_link = f"[{channel}]({meta['channel_url']})" if meta.get("channel_url") else channel
    lines = [
        f"# {title}",
        "",
        f"- チャンネル: {ch_link}",
        f"- 公開日: {meta['published'] or '不明'} ／ 長さ: {hms(meta['duration']) if meta['duration'] else '不明'}",
        f"- 動画: <{url}>",
        f"- 取り込み: {today()}" + (f"（再生リスト「{playlist_title}」から）" if playlist_title else ""),
        f"- 文字起こし: {cap['converter']}。"
        + ("自動の文字起こしなので、固有名詞や数字の誤りを含むことがある。" if cap.get("generated") else ""),
        "",
        "## 要約",
        "",
        SUMMARY_PLACEHOLDER,
        "",
    ]
    desc = (meta.get("description") or "").strip()
    if desc:
        if len(desc) > desc_max:
            desc = desc[:desc_max].rstrip() + "…（以下略）"
        lines += ["## 概要欄", ""] + [f"> {ln}" if ln.strip() else ">" for ln in desc.split("\n")] + [""]
    lines += ["## 文字起こし", ""]
    for b in build_blocks(cap["segments"], meta.get("chapters") or [], cap["language"], window):
        if b[0] == "h":
            lines += [f"### {b[2]}", ""]
        else:
            lines += [f"[{hms(b[1])}]({url}&t={int(b[1])}s) {b[2]}", ""]
    return fm, "\n".join(lines)


def out_path(cfg: dict, vid: str, meta: dict) -> Path:
    day = meta["published"] or today()
    return out_top(cfg) / day[:7] / f"{day}_{safe_name(meta['title'], 40)}_{vid}.md"


# ------------------------------------------------------------------ 取り込み
def cmd_run(args, cfg: dict) -> int:
    yc = ycfg(cfg)
    state_name = "youtube_test" if args.test_root else "youtube"
    state = load_state(state_name)
    videos = state.setdefault("videos", {})
    pls = state.setdefault("playlists", {})
    langs = yc.get("languages", ["ja", "en"])
    max_n = args.limit or yc.get("max_videos_per_run", 20)
    interval = float(yc.get("request_interval_sec", 3))
    max_attempts = int(yc.get("max_attempts", 2))

    # 対象の動画（再生リストの新しい順 = 一覧の並び順のまま）
    queue: list[tuple[str, str]] = []  # (video_id, playlist_title)
    errors: list[str] = []
    if args.video:
        for v in args.video:
            vid = video_id(v)
            if vid:
                queue.append((vid, ""))
            else:
                errors.append(f"動画 ID が読めない: {v}")
    else:
        targets = [{"url": args.playlist}] if args.playlist else (yc.get("playlists") or [])
        if not targets:
            errors.append("config.yaml の youtube.playlists に再生リストが無い")
        for pl in targets:
            try:
                ptitle, items = list_playlist(pl["url"])
                pls[pl["url"]] = {"title": ptitle, "count": len(items), "checked_at": iso()}
                queue += [(it["id"], pl.get("name") or ptitle) for it in items]
            except Exception as e:  # noqa: BLE001
                errors.append(f"再生リストを読めない {pl['url']}: {str(e)[:200]}")

    todo, seen = [], set()
    for vid, ptitle in queue:
        if vid in seen:
            continue
        seen.add(vid)
        rec = videos.get(vid) or {}
        if rec.get("status") == "done" and Path(rec.get("path", "")).exists() and not args.force:
            continue
        if rec.get("status") in ("no_caption", "unavailable") and not args.force:
            continue
        if rec.get("status") == "failed" and rec.get("count", 0) >= max_attempts and not args.force:
            continue
        todo.append((vid, ptitle))
    remaining = max(0, len(todo) - max_n)
    todo = todo[:max_n]

    done, skipped, blocked = [], [], False
    touched: set[Path] = set()
    entries: list[str] = []
    conv_holder: dict = {}

    with run_log("ctx-yt2md") as log:
        for n, (vid, ptitle) in enumerate(todo):
            if args.dry_run:
                print(f"[取り込み予定] {vid} {ptitle}")
                done.append(vid)
                continue
            if n:
                time.sleep(interval)
            rec = videos.get(vid) or {}
            try:
                meta = video_meta(vid)
                if meta.get("live_status") in ("is_live", "is_upcoming"):
                    skipped.append(f"{vid}: 配信中・配信予定なので次回に回す")
                    continue
                try:
                    cap = fetch_captions(vid, langs)
                except NoCaption as e:
                    max_min = yc.get("whisper_max_minutes", 90)
                    if not yc.get("whisper_fallback", True):
                        videos[vid] = {"status": "no_caption", "error": str(e), "at": iso()}
                        skipped.append(f"{vid}: 字幕なし（Whisper は無効）")
                        continue
                    if meta["duration"] and meta["duration"] > max_min * 60:
                        videos[vid] = {"status": "no_caption", "error": f"字幕なし・{meta['duration'] // 60}分で長すぎる",
                                       "at": iso()}
                        skipped.append(f"{vid}: 字幕なし・{meta['duration'] // 60}分（上限 {max_min} 分）")
                        continue
                    print(f"[Whisper] {vid} 字幕が無いので音声から文字起こし")
                    cap = whisper_transcribe(vid, cfg, conv_holder, meta.get("language", ""))
                fm, body = render(vid, meta, cap, ptitle, int(yc.get("paragraph_seconds", 60)),
                                  int(yc.get("description_max_chars", 1500)))
                old = Path(rec.get("path", "")) if rec.get("path") else None
                path = old if old and old.exists() else out_path(cfg, vid, meta)
                okf.write_concept(path, fm, body)
                videos[vid] = {"status": "done", "path": str(path), "title": meta["title"],
                               "playlist": ptitle, "at": iso(), "converter": cap["converter"]}
                done.append(str(path))
                touched.add(path.parent)
                entries.append(f"**Creation** [{okf.one_line(meta['title'], 60)}]({okf.rel_link(out_top(cfg), path)})"
                               f" - {okf.one_line(meta['channel'], 30)}、{cap['converter']}")
                chars = sum(len(s["text"]) for s in cap["segments"])
                print(f"[取り込み] {vid} {meta['title'][:50]} ({cap['converter']}, {chars} 文字)")
            except Blocked as e:
                blocked = True
                errors.append(f"YouTube に一時的に止められた（{e}）。残りは次回に回す")
                remaining += len(todo) - n
                break
            except Exception as e:  # noqa: BLE001  1本の失敗で全体を止めない
                msg = str(e)[:300]
                if any(k in msg for k in ("Private video", "Video unavailable", "removed", "members-only")):
                    videos[vid] = {"status": "unavailable", "error": msg, "at": iso()}
                    skipped.append(f"{vid}: 見られない動画（{msg[:60]}）")
                    continue
                cnt = rec.get("count", 0) + 1 if rec.get("status") == "failed" else 1
                videos[vid] = {"status": "failed", "count": cnt, "error": msg, "at": iso()}
                errors.append(f"{vid}: {msg}")
                print(f"[失敗] {vid}: {msg}")
        if conv_holder.get("conv"):
            conv_holder["conv"].release_gpu()
        if not args.dry_run:
            save_state(state_name, state)
            if touched:
                okf.append_log(out_top(cfg), entries, title="YouTube 取り込みログ")
                okf.refresh_bundle(cfg, touched)
        log.metric("ingested", len(done))
        log.metric("errors", len(errors))
        if errors:
            log.warn(f"{len(errors)} 件失敗")
        log.set_summary(f"{len(done)} 本取り込み、残り {remaining} 本")

    print("\n=== 結果 ===")
    print(json.dumps({"new_files": done, "skipped": skipped, "errors": errors, "remaining": remaining,
                      "blocked": blocked, "playlists": pls if not args.video else {},
                      "out": str(out_top(cfg))}, ensure_ascii=False, indent=1))
    return 0


# ------------------------------------------------------------------ 要約
def cmd_pending(args, cfg: dict) -> int:
    top = out_top(cfg)
    items = []
    for p in sorted(top.rglob("*.md"), reverse=True) if top.exists() else []:
        if p.name in okf.RESERVED:
            continue
        fm, body = okf.read_concept(p)
        if fm and fm.get("x-ctx-summary") == "pending":
            items.append({"path": str(p), "title": fm.get("title"), "chars": len(body)})
    print(json.dumps({"pending": items[: args.max], "total": len(items)}, ensure_ascii=False, indent=1))
    return 0


def cmd_set_summary(args, cfg: dict) -> int:
    p = Path(args.md)
    fm, body = okf.read_concept(p)
    if not fm:
        print(f"OKF の md ではない: {p}")
        return 1
    summary = Path(args.summary_file).read_text(encoding="utf-8").strip()
    if "## 要約" not in body:
        print("「## 要約」の見出しが無い")
        return 1
    head, rest = body.split("## 要約", 1)
    nxt = re.search(r"\n## ", rest)
    tail = rest[nxt.start():] if nxt else ""
    body = f"{head}## 要約\n\n{summary}\n{tail}"
    if args.description:
        fm["description"] = args.description
    fm["x-ctx-summary"] = "done"
    okf.write_concept(p, fm, body)
    okf.refresh_bundle(cfg, {p.parent})
    print(f"要約を書いた: {p}")
    return 0


def cmd_validate(args, cfg: dict) -> int:
    """出力先（md/youtube）の OKF v0.3 適合チェック。"""
    res = okf.validate(Path(cfg["_root"]), out_top(cfg) if out_top(cfg).exists() else None)
    res["conformant"] = not res["errors"]
    res["errors"] = res["errors"][:50]
    res["warnings"] = res["warnings"][:30]
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res["conformant"] else 2


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "pending-summaries", "set-summary", "validate"])
    ap.add_argument("md", nargs="?")
    ap.add_argument("--video", nargs="+")
    ap.add_argument("--playlist")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="取り込み済み・字幕なしの記録を無視して取り直す")
    ap.add_argument("--test-root", help="本番の docs の代わりに使うフォルダ（状態ファイルも youtube_test を使う）")
    ap.add_argument("--max", type=int, default=10)
    ap.add_argument("--description")
    ap.add_argument("--summary-file")
    args = ap.parse_args()
    cfg = load_config()
    if args.test_root:
        cfg["_root"] = Path(args.test_root)
    if args.cmd == "pending-summaries":
        return cmd_pending(args, cfg)
    if args.cmd == "validate":
        return cmd_validate(args, cfg)
    if args.cmd == "set-summary":
        if not args.md or not args.summary_file:
            ap.error("set-summary には <md> と --summary-file が必要")
        return cmd_set_summary(args, cfg)
    return cmd_run(args, cfg)


if __name__ == "__main__":
    sys.exit(main())
