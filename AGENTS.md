# 美股生物医药 24×7 云端情报与投研库自动翻译系统 (US Stock Catalyst Monitor)

本项目是全天候运行在 **GitHub Actions 云端服务器** 与 **Google Sheets / Google Drive / Firestore** 上的生物医药个股催化剂监控、行业全量速览、盘中异动哨兵、会议实录/Webcast 转译及 PDF 原位排版中英对照翻译系统。

---

## 1. 核心云端资源与固定 ID
- **本地项目工作区路径**：`C:\Users\gensci\.gemini\antigravity\scratch\us-stock-catalyst-monitor`
- **GitHub 远端仓库**：`https://github.com/liwenzhong3312-a11y/us-stock-catalyst-monitor.git` (`main` 分支)
- **Google Sheet 主控表 ID (`SPREADSHEET_ID`)**：`1pIKfEy9UNPs32W5gBFJu3N5doqU-SKCvIBDjX-TMwGQ`
  - `Portfolio` 标签页：管理持仓标的（A列股票代码、B列公司全称、C列交易所、D列专属匹配词[代码+公司名+核心管线药名]、E列持仓均价、F列仓位备注、G列启用状态、H列公司官网 IR 邮件订阅链接）。
  - `Config` 标签页：保存 `PUSHPLUS_TOKEN`、`GEMINI_API_KEY`（当前已配置 5 个独立密钥，以英文逗号分隔）、`IMPACT_THRESHOLD`、`GMAIL_APP_PASSWORD`、`GITHUB_PAT` 等。
  - `Logs` 标签页：永久归档所有已推送的个股催化剂、盘中哨兵、竞品雷达与行业速览记录（读取 `Logs!A2:I` 无行数截断）。
  - `Vault` 标签页：永久归档所有已翻译的 Google Drive 投研文献（读取 `Vault!A2:I` 无行数截断）。
- **Google Drive 投研资料库根目录 ID (`VAULT_ROOT_FOLDER_ID`)**：`182XirR1PicM8j0m1cvVAAWDNl0U_2HAg`（文件夹名称：`生物医药资料库 (Biotech Research Vault)`）

---

## 2. 核心架构与最新运行准则（严禁使用过时说法）

### (1) 谷歌云盘 (Google Drive) 投研库双向同步、2 子目录结构与学习库 (`vault_sync.py`)
- **个股标的目录仅设 2 个子文件夹**：
  - `01_公司内部官方口径 (Deck_Transcript_SEC)`（兼容自建的 `公司内部官方口径`）
  - `02_外部投行与独立研报 (SellSide_Consensus)`（兼容自建的 `外部投行与独立研报`）
  - 当云盘根目录下新建任何股票代码文件夹（如 `PBLS`、`MSLE`）时，`vault_sync.py` 自动创建上述 2 个子目录（**绝不创建第 3 个文件夹**），并自动联网补齐公司全称、交易所、核心管线词及 IR 链接写入 `Portfolio` 表。
- **根目录隔离学习库 `01_行业学习与方法论资料库 (Study_Library)`**：
  - 专用于长篇行业书籍与方法论资料翻译，支持跨轮次 Drive JSON Checkpoint 断点续传（含源修改时间与块数校验，且仅在上传与记表成功后清理），**绝不写入研究台**。
- **PDF / Word / PPT 原位双语对照翻译**：
  - 利用 PyMuPDF 生成 **2× 宽度左英右中同屏对照 PDF**（完整保留原版矢量图表与配色），生成的 **`原文件名[译].pdf` 直接原位保存在源文件所在的同一个文件夹内**。
  - 待处理文件按体积从小到大优先处理，动态分批（每批 `<= 110` 文本块或 `10,000` 字符），含 `MAX_TOKENS`/漏块自动二分补译与资源句柄 `close()` 保护。

### (2) 个股催化剂、盘中哨兵、竞品雷达与行业媒体监控 (`monitor.py`, `intraday_sentinel.py`)
- **个股催化剂主动检索 + 邮箱联动**：
  1. **SEC EDGAR 官方监管库 (`fetch_sec_edgar_events`)**：按 `Ticker -> CIK` 直连美国证监会抓 `8-K`、`10-K`、`10-Q`、`S-3/424B5`、`Form 4` 等申报文件。
  2. **Yahoo Finance 个股聚合新闻流 (`fetch_yahoo_direct_news`)**：抓取各大公关通讯社一手官方新闻稿（`【官方】`）及外媒个股分析（`【第三方】`），结合 `is_strict_match_for_stock` 做防噪校验。
  3. **三档推送解读分流**：
     - **Tier ① 第三方媒体报道 / 评论**：跳过二次解读，极速推送中文标题与精译正文；
     - **Tier ② 官方常规公告**：输出 `💡 要点速判`（≤120 字）；
     - **Tier ③ 官方核心临床读出 / 监管决定**：拉取 `ClinicalTrials.gov` + 研究台预设 `Beat/Meet/Miss` 标尺与共享基准库，输出 `📊 标尺对照与排雷`（≤180 字）。
- **盘中突发技术异动 & 期权大单哨兵 (`intraday_sentinel.py`)**：
  - 仅在美东常规交易时段（`09:40–15:55 ET`）运行，并发巡检无官方公告背景的盘中急涨/急跌（`>=8%` 或 `>=2.5× ATR14` 且 `>=5%`）与单合约大额期权异动（`vol >= 800` 且估算权利金 `>= $80k`）；
  - **宏观 Beta vs Alpha 归因降噪**：同步拉取 `XBI` 与 `^TNX` 盘中涨跌，当 `|XBI| >= 3%` 且同向共振时自动过滤纯板块 Beta 波动（需超额 `>= 5.5%` 或绝对 `>= 12%` 才报警），推送中直接附带相对 XBI 超额与 10Y 美债对照。
- **宏观利率总开关 (`macro_sentinel.py`)**：
  - 实时监测 `XBI` / `^TNX` (10Y美债) / `^VIX` / `SPY` 水位并写入 `Config!D8:E9` 供看门狗早安简报展示；
  - 盯死 FOMC / Powell / CPI / Core PCE / 非农 (NFP) / 失业率 / PPI / GDP：提前 4–28 小时发送合并预告（含预期与前值），落地后直连美联储 / BLS / BEA 官方发布源生成 ≤220 字高久期生科快评，并在盘中 `|10Y| >= 12bp` 或 `|XBI| >= 3.5%` 时发系统风向提示。
- **确定性交易风控与做 T 纪律引擎 (`trade_advisor.py`)**：
  - 直接读取 IBKR 已同步至 `Portfolio!E:F` 的实盘均价、股数与仓位权重，纯 Python 硬规则计算 MA20/MA50 趋势闸门、下跌通道禁左侧补仓、单票仓位上限（默认 `25%`，可在 `Config!TRADE_MAX_SINGLE_WEIGHT_PCT` 覆盖）与 14 日内二元催化剂禁加仓护栏；
  - 在 NYSE 交易日美东盘前（`08:40–09:28 ET`）推送当日实盘行动卡（按风险优先级排序并附隔夜做 T 铁律），盘中（`09:35–15:55 ET`）实时盯防 `BREAK_20D_LOW`、`T_SELL_ZONE`、`T_BUY_ZONE`、`TREND_RECLAIM` 4 类纪律信号。
- **ClinicalTrials.gov 静默变更抢跑雷达 (`ctgov_watcher.py`)**：
  - 每 12 小时自动抓取持仓 + 竞品雷达对应的 `NCT` 试验快照存至 Firestore `macro/ctgov_snapshots`，对招募状态（如 `RECRUITING -> ACTIVE_NOT_RECRUITING`）、预计完成日（≥30 天）、样本量（≥15%）、主要终点与剂量队列 5 个硬字段做低噪 Diff（首次建档不报警），一旦发生实质变更立刻推送微信并写入研究台 `alerts`。
- **同靶点动态竞品雷达 (`macro/catalyst_radars`)**：
  - 监控未上市/非美股竞品官网 Newsroom、Google News RSS 及行业媒体，命中后交叉比对生成 `RADAR` 微信告警并回写研究台 `compLog` / `alerts` / `catalyst_radars`。
- **生科行业媒体监控（直连官方 RSS + Gmail 邮箱订阅双轨制）**：
  - **云端代码直接接管官方 RSS (`fetch_biocentury_rss_events`)**：`BioCentury`、`BioPharma Dive`、`MedCity News`。
  - **通过 Gmail (`neo664939@gmail.com`) IMAP 订阅接收**：`STAT News`、`Endpoints News`、`Fierce Biotech`、`Fierce Pharma`、`GEN`、`BioSpace`、`Nature Briefing`、`BioWorld` 等。
  - **行业媒体提炼铁律（`gemini_industry_digest`）**：实行**应留尽留、全量提取（无 3 条或 5 条上限）**，完整保留所有个股与药企动态、M&A/BD/融资、宏观医药政策/FDA监管、前沿靶点突破，仅剔除纯招聘与会议买票促销。

### (3) 统一线程安全 Gemini 密钥池 (`gemini_client.py`) 与分时变频调度
- **统一线程池与模型梯队 (`gemini_client.py`)**：
  - 集中管理 `FAST_MODELS`、`DEEP_MODELS`、`ANALYST_MODELS`（`gemini-3-flash-preview`、`gemini-3.5-flash-lite`、`gemini-3.1-flash-lite`、`gemini-flash-lite-latest`、`gemini-3.5-flash`、`gemini-4-hydrogen`）与 `Config!B3` 多密钥轮询；
  - 线程安全锁保护轮询指针与冷却表，永久拉黑 404 下线模型、快速跳过 400 不兼容模型、按 `deadline` 动态裁剪单次直连超时。
- **GitHub Actions 分时变频架构 (`.github/workflows/monitor.yml` + `get_us_market_schedule_state`)**：
  - 自动按美东纽约时间（`America/New_York`）分档：盘前黄金窗口（`03:30–10:00 ET`）与盘后黄金窗口（`15:55–19:30 ET`）**45 秒**极速轮询；盘中（`10:00–15:55 ET`）**60 秒**轮询；夜间/周末 **150 秒**低频巡检；每 14 分钟自动 `workflow_dispatch` 接力（仅在确认派发或已有新鲜排队后写入 `/tmp/relay_handled`）。
- **独立外部看门狗 (`gas_watchdog_scheduler.gs`)**：
  - 部署于 Google Apps Script：每 15 分钟巡检 `monitor.yml`（清理 >25m 僵尸排队、失联/连续失败发红警）、每日 `05:20 BJ` 触发 `daily_sync.yml`、每日 `07:50 BJ` 核查行情新鲜度（内置 NYSE 休市日防误报）、每日 `08:30 BJ` 发送早安体检简报。
- **代码修改同步规范**：每次修改代码后，必须运行 `py_compile` 与离线单元测试并通过 `git commit` 与 `git push origin main` 同步至 GitHub 云端。

### (4) 与《生科标的研究台》的云端桥接 (`desk_state_agent.py`, `desk_bridge.py`, `import_worker.py`, `stockanalysis_transcripts.py`, `webcast_pipeline.py`)
- **统一智能自动状态管家 (`desk_state_agent.py`)**：
  - 彻底替代零散临时补丁，在后台线程对研究台全部已建档标的平等执行 0-Token 确定性体检（`missing_next_catalyst` / 过期未收口 / `pending` 客观待审 / 12h 周期复检或 `retry_needed`），并聚合 4 路一手官方证据（StockAnalysis 近 90 天实录、ClinicalTrials.gov v2 活跃试验、Vault 官方摘要、研究台已归档公告），单次强结构化对账自动**补空白、改滞后、关过期**；
  - 失败诚实记录 `retry_needed`（保留旧 `lastSuccessAt` 绝不假完成，下轮自动续跑），健康且证据指纹未变时 0-Token 短路跳过，严格保护 `by='本人'`/`★`。
- **先推微信、后异步桥接**：
  1. 微信深度解读前按单标的读取预设 `Beat/Meet/Miss` 标尺与共享基准库（不阻塞首推）；
  2. 微信推送与 Sheet 归档完成后，通过后台异步队列写入研究台 `alerts` / `events` / `media`，**所有对 `tickers/{tk}` 的写入一律携带 `updateMask.fieldPaths` 并配合重读合并/乐观锁**，绝不覆盖用户手动编辑字段；
  3. 官方重大读出自动触发催化剂收口（`_auto_close_catalyst_on_official_readout`）；云盘/官方事件/文字实录通过 **3-Pass 买方流水线 (`extract_desk_proposal_items`)** 提取，并按 **档位 A 自动落库引擎 (`apply_tier_a_objective_items` + `sync_official_catalyst_timelines_from_text`)** 分流：
     - **自动直接写入研究台（严格保护 `by='本人'`/`★`，`alerts` 留痕）**：官方来源对既有 `catalysts` 的时间表/状态更新（无损追加 `timeNote`）、`sources` 归档、`expect.views` 时间轴新增、SEC 官方来源（`10-Q/10-K/8-K/SEC`）的新增 `finance.quarters`；
     - **仍进 `proposals` 待审核**：`banks`、`expect.reads`、`expect.insights`、新增 `catalysts`、`pipeline`、`competitors`、`compLog`、`market.*`、`warn`、`mna.*`、`patent.*` 等主观或高风险模块。
- **会议文字实录与 Webcast 转译双通道**：
  - **主源 (`stockanalysis_transcripts.py`)**：直连 StockAnalysis SvelteKit 接口秒级拉取财报会与投行大会官方英文逐字稿，生成英文原稿 PDF + 左英右中 `[译].pdf` 并提炼提案；**仅扫描最近 60 天（2 个月）实录**，且若 Google Drive 云盘中已存在同场会议实录/纪要文件则自动跳过不重复爬取；
  - **音频嗅探转译 (`webcast_pipeline.py`)**：自动预约会议（无论是否已有音频链接 `wurl`）一律先查云盘是否已有、再优先查 StockAnalysis 免费实录，仅在未收录时才降级触发 Playwright 嗅探抓流 + `ffmpeg` **10 分钟（600s）** 切片 + Gemini 听音生成完整英文逐字稿与双语 PDF（同样支持云盘直接拖入音频文件）。
- **网页端文本导入队列 (`import_worker.py`)**：
  - 在后台线程消费 Firestore `proposals` 中 `status="queued_import"` 的粘贴文本解析任务，采用乐观锁抢占与僵尸 `parsing` 回收，完成后转为 `pending` 待审核。

---

## 3. 跨仓库关联系统与跨对话记忆同步
- **关联前端与实盘同步仓库 (`liwenzhong3312-a11y/biotech-research-desk`)**：
  - 部署于 `https://biotech-desk-neo664.web.app`；其中 `daily_sync.yml`（由 GAS 看门狗每日 `05:20 BJ` 触发）**已接通 IBKR Flex Web Service（只读）**，自动将实盘持仓均价、股数与仓位占比写入主控表 `Portfolio!E:F`。
- **全对话共享动态记忆账本 (`PROJECT_MEMORY.md`)**：
  - 本项目所有对话（含本地平行对话、新开对话及云端 Remote Agents）均以 `AGENTS.md` 与根目录 `PROJECT_MEMORY.md` 为唯一事实源；任何对话在完成外部接入配置、里程碑落地或交易规则约定后，须同步更新 `PROJECT_MEMORY.md`（架构变动同步更新本文件）并推送至 `origin/main`。
