![history-search — 搜尋過往的 AI 對話，精確找回出處。](assets/cover.png)

# history-search

[English](README.md) | 繁體中文

本機唯讀的 MCP server，讓 Claude Code、Codex 等 MCP 客戶端搜尋你過去的對話：Claude Code 與 Codex 的對話、Gemini CLI 的對話、ChatGPT 匯出檔，以及你自己的 markdown 筆記，全部放在同一個 SQLite 資料庫。每筆結果都指回原始出處：JSONL 是檔案和行號，ChatGPT 是 JSON pointer 和對話網址。

預設的本機模式不需要模型、embedding、API key，也不開網路 port。原始檔案不會被改動。

## 安裝

需要 Python 3.11 以上和 [uv](https://docs.astral.sh/uv/)。

```sh
git clone https://github.com/tenplus1000/history-search.git
cd history-search
uv sync
cp sources.example.json sources.json   # 再改成你的路徑
.venv/bin/python import_history.py     # 第一次匯入會比較久
```

## 接上

Claude Code：

```sh
claude mcp add --scope user history-search -- /path/to/history-search/.venv/bin/python /path/to/history-search/server.py
```

Codex（`~/.codex/config.toml`）：

```toml
[mcp_servers.history-search]
command = "/path/to/history-search/.venv/bin/python"
args = ["/path/to/history-search/server.py"]
```

接著在對話裡說，例如：「用 history-search 找我們決定快取格式的那次討論，讀前後文，附上出處。」

## 工具

| 工具 | 做什麼 |
|---|---|
| `search_history` | 字面關鍵字搜尋。空格分開的詞要同時出現在同一段約 6000 字的內容裡；詞組用雙引號。可篩 `provider`、`role`、`project`、`title`、`after`／`before`（ISO、UTC）、`include_tools`。 |
| `read_context` | 讀命中訊息的前後文。ChatGPT 沿著命中所在的分支走，遇到分岔就停。 |
| `read_message` | 分頁讀一則訊息的全文。 |
| `get_source` | 平台、標題、日期、原始 id、檔案與行號／JSON pointer，有網址時附網址。 |
| `archive_status` | 匯入了哪些、什麼時候匯入的。 |
| `refresh_history` | 匯入有變動的來源檔，只寫資料庫。 |

除非設了 `include_tools`，工具呼叫與推理內容不列入搜尋。

## 來源

`sources.json` 列出要讀哪裡，每一筆有 `provider`、`path`、`glob`：

| provider | 讀什麼 |
|---|---|
| `claude` | Claude Code 的 `~/.claude/projects/**/*.jsonl`；subagent 的紀錄另算一個對話 |
| `codex` | Codex 的 `rollout-*.jsonl` 與壓縮過的 `rollout-*.jsonl.zst`（行號是解壓後的行號） |
| `gemini` | Gemini CLI 的 `session-*.jsonl` |
| `chatgpt` | ChatGPT 資料匯出裡的 `conversations-*.json`，包含所有分支 |
| 其他名字 | Markdown 檔，依 `## ` 標題與 `**說話者**` 行切段 |

markdown 來源可另加：`exclude`（要略過的資料夾名稱）、`project`、`timezone`（從 `20260413_101500.md` 這類檔名取日期時用的時區，預設 UTC）、`speakers`（額外的 `**名字**` 標記與對應角色）、`provider_from_subfolder`（把 `<path>/claude/...` 當成 provider `claude`）。範例見 `sources.example.json`。

任何來源都可以加 `"provider_from": "folder"`：每個檔案的資料夾名稱就是它的 provider。適合「一個來源一個資料夾」的根目錄，例如 `"path": ".../turns-remote", "glob": "*/*.jsonl", "format": "turns"`，每個在別的平台上的助理各自同步到自己的資料夾：新接上的不用改設定就搜得到。

任何來源都可以加 `"watch_every"`（秒）：即時同步時不必每一輪都列這個來源，例如從 WSL 看 Windows 磁碟上的對話資料夾設 `300`，每次列檔都要跨到 Windows。一般匯入照樣每次都讀。

匯入以檔案為單位做增量。來源檔被刪掉時，已經匯入的內容會留在資料庫裡。資料庫隨時可以從來源重建。

## 搜尋說明

- 三個字以上的詞走 FTS5 trigram 索引。
- 兩個字的中文、日文、韓文詞走另一個兩字一組的索引，所以搜 `記憶` 跟搜 `記憶整理` 一樣快。其他一到兩個字的詞會逐筆掃描。
- 這是字面搜尋，不是語意搜尋：沒找到就換個說法。

## 選用的 tailnet 遠端唯讀查詢

資料庫留在筆電。匯入後在筆電的專案目錄執行以下指令，把 `archive@client` 換成雲端的 **MCP 專用系統帳號**。
鑰匙只在產生時輸出一次，直接透過 SSH 管線寫入雲端檔案。每台用戶端使用不同代號與檔案。

```sh
.venv/bin/python remote_server.py issue reader --rpm 10 --max-chars 8000 |
  ssh archive@client 'umask 077 && mkdir -p ~/.config/history-search && set -C && cat > ~/.config/history-search/reader.key'
.venv/bin/python remote_server.py list
.venv/bin/python remote_server.py serve
```

服務只聽 `127.0.0.1:8789`。另開終端機用 `tailscale serve status` 確認 HTTPS 埠未占用，再執行
`tailscale serve --bg --https=9443 http://127.0.0.1:8789`。用 tailnet 存取規則限定用戶端，勿開 Funnel 或公網轉送。
WSL 要在能連到該埠的一側執行 Serve，例如已開 localhost 轉送的 Windows 可用 `tailscale.exe`。

雲端用 `uv sync` 安裝專案，或只複製 `remote_mcp.py` 並在 Python 3.11 以上環境安裝 `mcp>=1.12,<2`。
在受信任的 MCP 設定裡指定以下兩個環境變數與 stdio 啟動指令。網址填 Serve 顯示的 HTTPS 網址。
SSH 通道可用本機回環位址的 HTTP。

```sh
export HISTORY_SEARCH_URL=https://laptop.example.ts.net:9443
export HISTORY_SEARCH_KEY_FILE="$HOME/.config/history-search/reader.key"
/path/to/.venv/bin/python /path/to/remote_mcp.py
```

- 鑰匙放在版本庫外的私人目錄，擁有者是 MCP 帳號，權限須為 `0600`。能上網的成員要用不同系統帳號或隔離容器，
  不給鑰匙檔、這份 MCP 設定或以 MCP 帳號執行指令的權限。同帳號下的程式無法靠檔案權限互相隔離。
- 只提供 `search_history`、`read_context`、`read_message`、`archive_status`。持鑰匙可讀原文與來源路徑。
  筆電離線時會明確回報「查不到原話；不要當成沒有紀錄」。
- 上面是每把鑰匙的預設上限。編輯 `~/.config/history-search/remote/reader.json`（0600，只存雜湊與上限）的
  `requests_per_minute`、`max_chars`，下次請求生效。次數計算最近 60 秒，重啟歸零。
  字數計入整份 JSON 的 Unicode 字元。截短時可用 `next_offset` 或 `next_start` 續查，連出處都放不下時回 HTTP 413。
- 同目錄的 `audit.jsonl`（0600）每次 POST 記錄 UTC 時間、驗證通過的鑰匙代號、工具、數值選項、字串長度、
  狀態碼與回傳字數。紀錄寫入失敗就不回傳資料。執行 `.venv/bin/python remote_server.py revoke reader` 即可撤銷，
  傳送鑰匙失敗時也要撤銷。
- 要自動啟動，先修改範例路徑。Linux 或啟用 systemd 的 WSL 把 [systemd user 服務](contrib/history-remote.service)
  放進 `~/.config/systemd/user/`，執行 `systemctl --user daemon-reload && systemctl --user enable --now history-remote`。
  macOS 把 [launchd 設定](contrib/local.history-search.remote.plist) 放進 `~/Library/LaunchAgents/`，執行
  `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.history-search.remote.plist`。

## 測試

```sh
.venv/bin/python -m unittest -v test_history test_remote
.venv/bin/python smoke_mcp.py --query <你紀錄裡有的詞>
```

## 授權

MIT
