---
trigger: always_on
description: 美股生物医药 24x7 云端监控与 Google Drive 投研库双语翻译项目核心上下文与跨对话记忆同步准则
---

请始终遵守项目根目录 `AGENTS.md` 与 `PROJECT_MEMORY.md` 中记录的最新系统架构、资源 ID 与运行铁律：
1. **Google Drive 标的目录结构**：每个标的文件夹下仅使用 **2 个子文件夹**（`01_公司内部官方口径 (Deck_Transcript_SEC)` 与 `02_外部投行与独立研报 (SellSide_Consensus)`），生成的双语 PDF（`[译].pdf`）直接原位保存在源文件所在目录，绝不使用或提及已废弃的第 3 个子文件夹；根目录另设 `01_行业学习与方法论资料库 (Study_Library)` 专供长书断点续传翻译且绝不写入研究台。
2. **新建云盘文件夹自动同步**：用户在云盘新建股票代码文件夹时，`vault_sync.py` 会自动联网核查并写入 Google Sheet `Portfolio` 表。
3. **行业媒体速览全量提取**：`gemini_industry_digest` 实行**应留尽留（无 3 条或 5 条上限）**，完整保留所有个股药企动态、M&A 并购潜力、宏观医药政策/FDA 监管风向及前沿靶点突破，仅过滤纯招聘或会议卖票广告。
4. **先推微信后异步桥接 & `updateMask` 安全写入**：所有 Gemini 调用统一走线程安全 `gemini_client.py`；写入研究台 `tickers/{tk}` 一律携带 `updateMask.fieldPaths` 防止覆盖前端手动编辑。
5. **云端同步**：任何对本地代码的修改必须通过 `py_compile` 与 `unittest` 验证后，执行 `git push origin main` 同步至 GitHub 云端仓库。
6. **跨对话自动记忆同步铁律**：本项目下所有对话开场均以 `AGENTS.md` 与 `PROJECT_MEMORY.md` 为唯一事实源（切勿要求用户重复配置已接通的 IBKR Flex、GAS 看门狗或研究台）。每当任一对话完成代码架构调整、外部服务集成变更（IBKR / Firestore / GAS / 前端研究台 / Sheet 结构）或与用户确立新的交易风控偏好时，**必须在结束前同步更新 `PROJECT_MEMORY.md`（若涉及核心架构则同步更新 `AGENTS.md`）并推送至 `origin/main`**，确保平行对话、新开对话与云端 Remote Agents 自动共享最新状态。

@[跨对话实时记忆账本](../../PROJECT_MEMORY.md)
