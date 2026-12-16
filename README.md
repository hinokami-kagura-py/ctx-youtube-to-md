# ctx-youtube-to-md

YouTube の再生リスト（限定公開）に入れた「気になる動画」を、未取り込み分だけ文字起こしして
要約つきの OKF 準拠 Markdown（1動画1ファイル）にするツール。NotebookLM は使わない。YouTube 側は読むだけ。

- `yt2md.py` … run（取り込み）/ pending-summaries / set-summary / validate
- `lib/` … 共通ヘルパー（設定・状態ファイル・OKF の読み書き）
- `skill/SKILL.md` … Claude Code スキル（`~/.claude/skills/ctx-youtube-to-md/` に置き、`CE` をこのリポジトリのパスにする）
- `config.example.yaml` を `config.yaml` にコピーして編集（`config.yaml`・`state/` はコミットしない）

## 必要なもの

- Python 3.10 以上
- `pip install yt-dlp youtube-transcript-api PyYAML`
- 字幕の無い動画も文字起こしするなら `pip install openai-whisper`（GPU があれば torch の CUDA 版）と ffmpeg

## しくみ

1. 再生リストの動画一覧を yt-dlp で取る（限定公開ならログイン不要）
2. 未取り込みの動画の字幕を youtube-transcript-api で取る（手動字幕 → 自動生成字幕、ja → en → 元の言語）
3. 字幕が無い動画は音声を一時的に落として Whisper（`whisper_max_minutes` まで。音声は残さない）
4. `<context_root>/md/youtube/YYYY-MM/<公開日>_<タイトル>_<動画ID>.md` に書き、`index.md`・`log.md` を更新する
5. 要約は Claude がスキルの手順で書き足す（`pending-summaries` → `set-summary`）

`raw2md.py`（Context Ecosystem）と同じフォルダに置いた場合、Whisper はその GPU ロックを使う。単体では Whisper を直接使う。

## 使い方

```
python yt2md.py --dry-run                     # 取り込み予定の一覧
python yt2md.py                               # 取り込み
python yt2md.py --video https://youtu.be/xxxxxxxxxxx   # 1本だけ
python yt2md.py --test-root <一時フォルダ> --video <ID>  # 本番を汚さずに試す
python yt2md.py pending-summaries             # 要約がまだの動画
python yt2md.py validate                      # OKF 適合チェック
```

## 注意

- youtube-transcript-api は非公式のライブラリで、短時間に大量に取ると YouTube に一時的に止められる。
  1回20本・3秒間隔にしてあり、止められたらその回は打ち切って次回に回す。
- YouTube 側の仕様変更で動かなくなったら `pip install -U yt-dlp youtube-transcript-api`。
- 取り込んだ文字起こしは個人のコンテキスト用。公開・配布はしない。
