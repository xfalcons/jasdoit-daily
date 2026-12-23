# 每日發布方式（2026-12-24 起）

## 現況

- Day 1–4 已於 2026-12-07 至 2026-12-10 發布，音檔在 R2，文章的 `audio_url` 維持外部網址不變。
- `.github/workflows/daily-loop.yml` 已於 2026-12-24 刪除（commit `90f15c8`）：舊 engine 連續失敗（Day 5 讀音誤判、Day 6–7 生成失敗）後進入 degraded，不再用它排程發布。
- Day 5 自 **2026-12-25** 起接續，每天一篇、日期順延、不補舊日期；若不中斷，Day 100 於 2027-03-30 發布。全程 100 天皆 JLPT N3，字數仍依階段漸進（見主題表）。
- 主題與日期的單一資料源是 `aidd-docs/references/japanese-theme-rotation.md`，表頭的兩個 schedule anchor（Day 1、Day 5）由 `tools/loop_support.py` 的 `theme_anchors`／`date_of_day` 解析。

## 每日流程

1. Muse 的排程工作（scheduled job）每天產生**一篇**文字文章，依主題表當天 row 撰寫，front-matter 的 `date` 用該 Day 的預定日期，`level: N3`，`audio_url: /jasdoit-daily/audio/day-NNN.mp3`（本機路徑，不上傳 R2、不 commit mp3 binary）。
2. 文章 push 到 `main` 後，`.github/workflows/pages.yml` 建置 Hexo 網站，並在上傳前執行 `tools/build-audio.py`：挑出 `audio_url` 為本機路徑的文章，用 reading-locked 朗讀文字（ruby 換成 `<rt>` 讀音）以 `ja-JP-NanamiNeural`（edge-tts）產生 mp3 到 `public/audio/`，隨網站一起部署。外部 R2 網址的舊文章會被跳過。
3. 已產生的 mp3 存在 `.audio-cache/`（GitHub Actions cache，key 依文章檔案 hash），朗讀文字沒變就不重產；文字改了會依 sidecar hash 自動重產。任一篇音檔產生失敗，build 直接失敗，不會部署出播放器壞掉的頁面。PR build 也會跑同一段，先擋下問題再 merge。

## 舊 engine 工具的定位

`tools/daily-loop.py`、`generate-post.py`、`verify-post.py`、`tts-upload.py` 等保留在本機檢查與手動 dry-run 用途，不再是發布路徑；`engine-runbook.md` 與 `engine-loop-architecture.md` 描述的是舊流程，操作前先看本文件。`tools/annotate-post.py` 與 `tools/gate-post.py` 仍是發布前的讀音與格式檢查工具。
