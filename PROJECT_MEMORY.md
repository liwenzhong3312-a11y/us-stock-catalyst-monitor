# 跨对话实时记忆与跨仓库总账本 (Project Memory)

> 本文件由 `.agents/rules/project-context.md` 自动注入本项目下的每一次对话（包括并行历史对话、新开对话及云端 Remote Agents）。任何对话在完成架构变动、外部接入或策略约定后，必须同步更新本文件并推送至 `origin/main`。

## 一、已接通的外部系统与跨仓库关联清单（切勿要求用户重复配置）
- **IBKR Flex Web Service（已配置完成）**：运行于关联仓库 `liwenzhong3312-a11y/biotech-research-desk` 的 `daily_sync.yml`（由 GAS 看门狗每日北京时间 `05:20` 触发），以只读方式自动拉取盈透实盘持仓均价、股数与组合权重，写入主控表 `1pIKfEy9UNPs32W5gBFJu3N5doqU-SKCvIBDjX-TMwGQ` 的 `Portfolio!E:F`（表内已同步 `ARWR` / `ABSI` / `KRYS` / `MSLE` / `ABCL` 等实盘数据）。
- **《生科标的研究台》前端与后端**：线上地址 `https://biotech-desk-neo664.web.app`，独立代码仓库 `liwenzhong3312-a11y/biotech-research-desk`。
- **Google Apps Script 独立看门狗 (`gas_watchdog_scheduler.gs`)**：用户已替换更新为最新版本（含 `Config!D8:E9` 宏观脉搏与预告读取），负责每 15 分钟接力 `monitor.yml`、每日 `05:20 BJ` 触发 `daily_sync.yml`、每日 `07:50 BJ` 核查行情新鲜度、每日 `08:30 BJ` 发送微信早安体检简报。
- **Gmail IMAP 行业媒体监控**：已绑定 `neo664939@gmail.com` 自动接收并全量提炼 STAT News / Endpoints News / Fierce Biotech / BioSpace 等邮件，同时云端代码直连 BioCentury / BioPharma Dive / MedCity News 官方 RSS。
- **Google Drive 投研资料库 (`182XirR1PicM8j0m1cvVAAWDNl0U_2HAg`)**：个股仅设 2 个子目录（`01_公司内部官方口径` 与 `02_外部投行与独立研报`），根目录另设隔离学习库 `01_行业学习与方法论资料库 (Study_Library)`；StockAnalysis 仅扫描最近 60 天且优先查云盘去重。

## 二、已对齐的投资痛点与交易风控原则
- **核心使用诉求**：用户不希望日常手动细读庞大研究台，希望系统全自动运转并通过微信主动推送高可信度交易纪律与风控提醒。
- **历史教训与分工边界**：鉴于 `ARWR` 在 2026 年自 `$95.49` 回撤至 `$41.17` 过程中不断加仓最终割肉的教训，所有价位边界与风控逻辑（趋势闸门、禁止下跌通道盲目补仓、单票仓位上限、日内/隔夜做 T 区间）必须由 **确定性 Python 硬规则** 严格计算执行；绝不让轻量 Flash/Lite 模型凭空拍脑袋给出买卖建议，关键买方定性决策交由旗舰模型（如 Antigravity Pro/Neon）研判。
- **做 T 交易习惯**：以日内做 T 为主，偶发接不回或卖不出时会转为多日做 T。

## 三、近期已完成里程碑（Git `main`）
- `87170c8`：全仓体检与核心加固（统一线程安全 `gemini_client.py`、接入 `import_worker.py`、清理废弃脚本、加固看门狗与核心回归测试）。
- `57aadd0`：StockAnalysis 实录 60 天回溯上限与云盘先查去重；Webcast 优先走云盘已有文件与 StockAnalysis 免费实录。
- `f0a99c8`：Phase 3 落地（`macro_sentinel.py` 宏观利率总开关 + `intraday_sentinel.py` XBI/10Y Beta/Alpha 归因降噪 + `ctgov_watcher.py` CT.gov 5 字段静默变更抢跑雷达 + 看门狗早安简报宏观字段）。
- `9ac4aa6`：跨对话 `.md` 自动同步机制上线（修复 `.agents/rules/project-context.md` `trigger: always_on` 并内联 `PROJECT_MEMORY.md`，更新 `AGENTS.md` 跨仓库总账本）。
- **交易纪律引擎落地（`trade_advisor.py`）**：100% 云端 GitHub Actions 运行的确定性风控与做 T 引擎上线并接入 `monitor.py`，覆盖 NYSE 休市日历、盘前 `08:40–09:28 ET` 行动卡与盘中 `09:35–15:55 ET` 4 类纪律哨兵（`BREAK_20D_LOW` / `T_SELL_ZONE` / `T_BUY_ZONE` / `TREND_RECLAIM`），21 项单元测试与 5 只实盘 `--dry-run` 验证通过。
- **云端体检与 3 项隐患修复（2026-12-28）**：已更新 `biotech-research-desk` 的 `IBKR_FLEX_TOKEN` 恢复盈透实盘同步（`daily_sync.yml #30`）；修复 `stockanalysis_transcripts.py` 兼容新版 `speakers` + `compactTurns` 逐字稿结构；升级 `monitor.py` Gmail IMAP 轻量头信息/大小预过滤与运行期无关邮件去重缓存（`monitor.yml` 步骤超时扩至 18m）；修复 `macro_sentinel.py` BLS CPI/NFP 403 降级通道、`nextweek` 404 静默与休市日涨跌显示 `+0.0%` 问题。
- **档位 A 客观事实全自动落库上线（2026-12-29）**：新增 `desk_bridge.apply_tier_a_objective_items` 与 `sync_official_catalyst_timelines_from_text`，官方来源催化剂时间表更新（如 `ABSI` 26 周 PoC 从 `early '27` 更新至 `2027 Q2`，无损追加 `timeNote`）、`sources`、`expect.views` 与 SEC 新增 `finance.quarters` 自动直接写入研究台并 `alerts` 留痕（严格保护 `by='本人'`/`★`）；主观模块仍留待审核；内置一次性云端回补 `tierA_backfill_v1`。

## 四、后续可选演进方向
- 若手机端尚未开通 Antigravity Remote Agents（无 `Remote` 云端入口），可在《生科标的研究台》网页端补充轻量移动问答入口（Python 硬规则计算数值 + 云端大模型做定性解读），无需电脑常驻开机。
- 如需接入 IBKR 官方 MCP（`https://api.ibkr.com/v1/api/mcp-public`）实现云端/对话中直接查询或草拟预备单（人工 Review & Approve），可按需接入。

---
*最后同步时间：2026-12-29 ｜ 维护规则：所有跨仓库配置、持仓同步方案、新增模块或策略红线变更后，均须更新本账本并推送至 `main`。*
