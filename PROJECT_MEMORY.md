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

## 四、待推进下一阶段（等待用户确认后开工）
- **`trade_advisor.py`（100% 云端 GitHub Actions 运行，无需电脑开机）**：直接读取已同步的 IBKR `Portfolio!E:F` 实盘持仓与成本，基于确定性 Python 硬规则每日美东 `08:45 ET` 推送盘前行动卡，并在盘中触及趋势破坏、下跌补仓红线或做 T 上下沿时发送微信纪律提醒。

---
*最后同步时间：2026-12-11 ｜ 维护规则：所有跨仓库配置、持仓同步方案、新增模块或策略红线变更后，均须更新本账本并推送至 `main`。*
