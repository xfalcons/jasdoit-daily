# 每日發布方式（2026-12-24 起）

## 現況

- Day 1–4 已於 2026-12-07 至 2026-12-10 發布，音檔在 R2，文章的 `audio_url` 維持外部網址不變。
- `.github/workflows/daily-loop.yml` 已於 2026-12-24 刪除（commit `90f15c8`）：舊 engine 連續失敗（Day 5 讀音誤判、Day 6–7 生成失敗）後進入 degraded，不再用它排程發布。
- Day 5 自 **2026-12-25** 起接續，每天一篇、日期順延、不補舊日期；若不中斷，Day 100 於 2027-03-30 發布。全程 100 天皆 JLPT N3，字數仍依階段漸進（見主題表）。
- 主題與日期的單一資料源是 `aidd-docs/references/japanese-theme-rotation.md`，表頭的兩個 schedule anchor（Day 1、Day 5）由 `tools/loop_support.py` 的 `theme_anchors`／`date_of_day` 解析。

## 每日流程

1. Muse 的排程工作（scheduled job）每天產生**一篇**文字文章，依主題表當天 row 撰寫，front-matter 的 `date` 用該 Day 的預定日期，`level: N3`，`audio_url: /jasdoit-daily/audio/day-NNN.mp3`（本機路徑，不上傳 R2、不 commit mp3 binary）。
2. 文章 push 到 `main` 後，既有的 `.github/workflows/pages.yml` 照舊執行 `npm ci`、`npm run build` 並部署 `public/`。`pages.yml` 本身不改：GitHub App integration 沒有 workflow 權限，改它會被 GitHub 回 403。音檔產生改掛在 `package.json` 的 build script：`hexo generate && python3 tools/build-audio.py`。`build-audio.py` 挑出 `audio_url` 為本機路徑的文章，用 reading-locked 朗讀文字（ruby 換成 `<rt>` 讀音）以 `ja-JP-NanamiNeural`（edge-tts）產生 mp3 到 `public/audio/`，隨網站一起部署。外部 R2 網址的舊文章會被跳過。
3. edge-tts 只在真的需要渲染、且環境裡還沒裝時，才由 `build-audio.py` 用 pip 裝進 repo 本機的 `.audio-deps/`（已 gitignore）；沒有文章要渲染、或全部命中快取時，完全不安裝。
4. 已產生的 mp3 存在 `.audio-cache/`，並附朗讀文字的 sha256 sidecar；sidecar 會跟 mp3 一起部署到網站的 `audio/` 目錄。CI 每次 build 的 cache 都是空的，所以 cache miss 時會先看線上網站：若 `audio/day-NNN.mp3.sha256` 與目前朗讀文字的 hash 相同，就直接下載線上既有的 mp3 重用，不必每次部署重產全部舊文章；hash 不同、抓不到或檔案不像 mp3 時，自動改為重新渲染（可用 `BUILD_AUDIO_LIVE_BASE` 改來源網址、`BUILD_AUDIO_NO_LIVE_CACHE=1` 停用）。任一篇音檔產生失敗，build 直接失敗，不會部署出播放器壞掉的頁面。

## 舊 engine 工具的定位

`tools/daily-loop.py`、`generate-post.py`、`verify-post.py`、`tts-upload.py` 等保留在本機檢查與手動 dry-run 用途，不再是發布路徑；`engine-runbook.md` 與 `engine-loop-architecture.md` 描述的是舊流程，操作前先看本文件。`tools/annotate-post.py` 與 `tools/gate-post.py` 仍是發布前的讀音與格式檢查工具。

## 每日主題插圖（2026-12-29 起，Day 8 補圖、Day 9 起每天一張）

Kevin 選定的風格：手繪水彩速寫（鋼筆速寫線條、淡水彩上色、留白、日常街景感），參考圖為 Kevin 提供的速寫作品照片（存於 Muse workspace 的 user media library，不進 repo）。規則：

- 寬幅 16:9、無文字／字母／數字／簽名／標誌；不複製參考圖的建築、構圖或文字，只借畫風。
- 配色沉穩（藍灰、墨色、土黃、橄欖綠，少量磚紅點綴），避免粉色、粉嫩感。
- 一張圖最多一個主角（同一個人不可重複出現）；不適合有人時可以純場景。主角不需每篇都是男生，依主題決定。
- 插圖放在文章 `<!-- more -->` 之後、日文文章標題之前，alt 文字用文章標題。
- 檔案放 `source/images/day-NNN.svg`，文章以 `/images/day-NNN.svg` 引用（Hexo 會自動加上 root `/jasdoit-daily/`，寫全路徑會變成重複的 `/jasdoit-daily/jasdoit-daily/...` 而破圖）。GitHub connector 的 snapshot push 只收 UTF-8 文字檔，所以產生的圖先縮到 1280×720、轉 JPEG（quality 約 80）後 base64 內嵌成 SVG 文字檔再推送（不要用 webp 內嵌，Safari 會破圖）；目標 SVG 約 350 KB 以內。
- 插圖與文章同一次 push、Kevin 同樣只核准一次。插圖產生失敗時不要卡住文章：先發布文章並在回報中說明，之後補圖。
