/**
 * ==============================================================================
 * 美股生科监控 · 独立外部调度与失联红警看门狗 (Google Apps Script)
 *
 * 部署位置：与您的主控 Google Sheet 绑定的 Apps Script 项目中新建一个脚本文件
 *          （所有常量/函数均以 WD_/wd_ 命名，绝不与现有脚本冲突，零硬编码密钥）
 * 核心作用：
 * 1. [治 GitHub 延迟与僵尸排队] 美东盘前/盘中/盘后每 15 分钟准点直连 workflow_dispatch 唤醒 monitor.yml，
 *    自动清理超过 25 分钟卡死的僵尸 queued 任务；每日北京时间 05:20 准点触发盘后同步 daily_sync.yml。
 * 2. [治失联与数据停更] 活跃窗内断棒超 45 分钟或日线落后超 2 个自然日时，自动重启自愈并直接向微信发红警 🚨。
 * 3. [治蒙在鼓里] 每天北京时间 08:30 固定发 3 行极简早安体检简报 🟢（若没收到即一眼察觉）。
 * ==============================================================================
 */

const WD_SHEET_ID = "1pIKfEy9UNPs32W5gBFJu3N5doqU-SKCvIBDjX-TMwGQ";
const WD_MONITOR_REPO = "liwenzhong3312-a11y/us-stock-catalyst-monitor";
const WD_MONITOR_WF = "monitor.yml";
const WD_DESK_REPO = "liwenzhong3312-a11y/biotech-research-desk";
const WD_DESK_WF = "daily_sync.yml";
const WD_DESK_URL = "https://biotech-desk-neo664.web.app";

/**
 * 【首次部署只需手动点运行这一函数】
 * 1. 自动清理旧的 wd_* 触发器（不动您原有其它触发器）
 * 2. 安装 4 大精准定时触发器
 * 3. 立刻读取 Sheet 配置并向微信发送一条激活确认简报
 */
function wd_setupTriggers() {
  const existing = ScriptApp.getProjectTriggers();
  for (let i = 0; i < existing.length; i++) {
    const fn = existing[i].getHandlerFunction();
    if (fn && fn.indexOf("wd_") === 0) {
      ScriptApp.deleteTrigger(existing[i]);
    }
  }

  // 1) 每 15 分钟巡检并精准接力实时监控
  ScriptApp.newTrigger("wd_dispatchMonitor")
    .timeBased()
    .everyMinutes(15)
    .create();

  // 2) 每天北京时间 05:00-05:30 准点触发研究台盘后同步（周二至周六在函数内放行）
  let tSync = ScriptApp.newTrigger("wd_triggerDailySync")
    .timeBased()
    .everyDays(1)
    .atHour(5)
    .nearMinute(20);
  if (typeof tSync.inTimezone === "function") tSync = tSync.inTimezone("Asia/Shanghai");
  tSync.create();

  // 3) 每天北京时间 07:45-08:00 核查前日收盘日线与 sync 结果，停更自动补跑并红警
  let tFresh = ScriptApp.newTrigger("wd_checkDataFreshness")
    .timeBased()
    .everyDays(1)
    .atHour(7)
    .nearMinute(50);
  if (typeof tFresh.inTimezone === "function") tFresh = tFresh.inTimezone("Asia/Shanghai");
  tFresh.create();

  // 4) 每天北京时间 08:30 固定发 3 行早安体检简报
  let tBrief = ScriptApp.newTrigger("wd_sendMorningHealthBrief")
    .timeBased()
    .everyDays(1)
    .atHour(8)
    .nearMinute(30);
  if (typeof tBrief.inTimezone === "function") tBrief = tBrief.inTimezone("Asia/Shanghai");
  tBrief.create();

  const cfg = wd_readConfig_();
  const monOk = cfg.GITHUB_PAT ? wd_listRuns_(cfg.GITHUB_PAT, WD_MONITOR_REPO, WD_MONITOR_WF, 1).ok : false;
  if (cfg.PUSHPLUS_TOKEN) {
    const html = [
      "<div style='font-family:sans-serif;line-height:1.65;font-size:14px;'>",
      "<p><b>🟢【生科独立看门狗已激活】4 大定时器上线运行</b></p>",
      "<ul style='padding-left:18px;margin:6px 0;'>",
      "<li>GitHub API 连通：" + (monOk ? "正常 ✓" : "待核查 PAT ✗") + "</li>",
      "<li>最近研究台日线：" + (cfg.DESK_LAST_PX_DATE || "待同步") + "（探针 " + (cfg.DESK_RADAR_HEALTH || "—") + "）</li>",
      "<li>每日 05:20 准点触发盘后同步 · 07:50 查停更 · 08:30 早安体检 · 15分钟巡检哨兵</li>",
      "</ul>",
      "<p style='font-size:12.5px;opacity:0.8;'><a href='" + WD_DESK_URL + "'>🔗 打开生科标的研究台</a></p>",
      "</div>"
    ].join("");
    wd_sendPush_(cfg.PUSHPLUS_TOKEN, "🟢【独立看门狗已激活】调度与红警上线", html);
  }
  Logger.log("wd_setupTriggers completed. monOk=" + monOk + ", pxDate=" + cfg.DESK_LAST_PX_DATE);
}

/**
 * 从主控 Google Sheet 动态读取秘钥与研究台健康心跳（绝不在代码硬编码秘钥）
 */
function wd_readConfig_() {
  const ss = SpreadsheetApp.openById(WD_SHEET_ID);
  const sh = ss.getSheetByName("Config");
  const out = {};
  if (!sh) return out;

  const ab = sh.getRange("A2:B25").getValues();
  for (let i = 0; i < ab.length; i++) {
    const k = String(ab[i][0] || "").trim();
    const v = String(ab[i][1] || "").trim();
    if (k) out[k] = v;
  }
  const de = sh.getRange("D2:E14").getDisplayValues();
  for (let i = 0; i < de.length; i++) {
    const k = String(de[i][0] || "").trim();
    const v = String(de[i][1] || "").trim();
    if (k) {
      out[k] = v;
    }
  }
  return out;
}

// 美股 NYSE 休市日表（2026-2027），避免法定假日误报停更
const WD_NYSE_HOLIDAYS = {
  "2026-01-01": true, "2026-01-19": true, "2026-02-16": true, "2026-04-03": true,
  "2026-05-25": true, "2026-06-19": true, "2026-07-03": true, "2026-09-07": true,
  "2026-11-26": true, "2026-12-25": true,
  "2027-01-01": true, "2027-01-18": true, "2027-02-15": true, "2027-03-26": true,
  "2027-05-31": true, "2027-06-18": true, "2027-07-05": true, "2027-09-06": true,
  "2027-11-25": true, "2027-12-24": true
};

function wd_etNowInfo_() {
  const now = new Date();
  const dayIso = Number(Utilities.formatDate(now, "America/New_York", "u")); // 1=Mon ... 7=Sun
  const hh = Number(Utilities.formatDate(now, "America/New_York", "H"));
  const mm = Number(Utilities.formatDate(now, "America/New_York", "m"));
  const hm = hh * 60 + mm;
  const isWeekday = dayIso >= 1 && dayIso <= 5;
  // 活跃窗：美东工作日 03:30 - 20:00（覆盖盘前、盘中与盘后财报/8-K/Form 4 高峰）
  const isActive = isWeekday && hm >= (3 * 60 + 30) && hm <= (20 * 60);
  const etDateStr = Utilities.formatDate(now, "America/New_York", "yyyy-MM-dd");
  const etStr = Utilities.formatDate(now, "America/New_York", "yyyy-MM-dd HH:mm z");
  const bjDay = Number(Utilities.formatDate(now, "Asia/Shanghai", "u")); // 1=Mon ... 7=Sun
  const bjStr = Utilities.formatDate(now, "Asia/Shanghai", "yyyy-MM-dd HH:mm");
  return { now: now, hm: hm, isWeekday: isWeekday, isActive: isActive, etDateStr: etDateStr, etStr: etStr, bjDay: bjDay, bjStr: bjStr };
}

function wd_ghFetch_(pat, apiPath, method, payloadObj) {
  const opts = {
    method: method || "get",
    muteHttpExceptions: true,
    headers: {
      "Authorization": "Bearer " + pat,
      "Accept": "application/vnd.github+json",
      "User-Agent": "Antigravity-GAS-Watchdog/1.0"
    }
  };
  if (payloadObj !== undefined && payloadObj !== null) {
    opts.contentType = "application/json";
    opts.payload = JSON.stringify(payloadObj);
  }
  const resp = UrlFetchApp.fetch("https://api.github.com" + apiPath, opts);
  const code = resp.getResponseCode();
  const text = resp.getContentText() || "";
  let data = null;
  try {
    data = text ? JSON.parse(text) : {};
  } catch (e) {
    data = { raw: text };
  }
  return { ok: code >= 200 && code < 300, status: code, data: data };
}

function wd_listRuns_(pat, repo, wfFile, perPage) {
  return wd_ghFetch_(pat, "/repos/" + repo + "/actions/workflows/" + wfFile + "/runs?per_page=" + (perPage || 10), "get");
}

function wd_cancelStaleQueued_(pat, repo, wfFile, maxWaitMins) {
  const res = wd_ghFetch_(pat, "/repos/" + repo + "/actions/workflows/" + wfFile + "/runs?status=queued&per_page=8", "get");
  if (!res.ok || !res.data || !res.data.workflow_runs) return 0;
  const nowMs = Date.now();
  let freshCount = 0;
  for (let i = 0; i < res.data.workflow_runs.length; i++) {
    const r = res.data.workflow_runs[i];
    const createdMs = Date.parse(r.created_at || "");
    const ageMins = isFinite(createdMs) ? (nowMs - createdMs) / 60000 : 0;
    if (ageMins > 24 * 60) {
      continue;
    }
    if (ageMins > (maxWaitMins || 25)) {
      try {
        wd_ghFetch_(pat, "/repos/" + repo + "/actions/runs/" + r.id + "/cancel", "post", null);
      } catch (e) {}
    } else {
      freshCount++;
    }
  }
  return freshCount;
}

function wd_dispatchWorkflow_(pat, repo, wfFile) {
  return wd_ghFetch_(pat, "/repos/" + repo + "/actions/workflows/" + wfFile + "/dispatches", "post", { ref: "main" });
}

function wd_sendPush_(token, title, htmlBody) {
  if (!token || !htmlBody) return false;
  try {
    const resp = UrlFetchApp.fetch("https://www.pushplus.plus/send", {
      method: "post",
      contentType: "application/json",
      muteHttpExceptions: true,
      payload: JSON.stringify({
        token: token,
        title: String(title || "").slice(0, 95),
        content: htmlBody,
        template: "html"
      })
    });
    return resp.getResponseCode() >= 200 && resp.getResponseCode() < 300;
  } catch (e) {
    return false;
  }
}

/**
 * 任务 1：每 15 分钟运行一次 — 主动派发 monitor.yml，并在活跃窗失联 >45 分钟时发红警与自愈
 */
function wd_dispatchMonitor() {
  const cfg = wd_readConfig_();
  const pat = cfg.GITHUB_PAT;
  const pushTok = cfg.PUSHPLUS_TOKEN;
  const info = wd_etNowInfo_();
  if (!pat) {
    wd_maybeRedAlert_(pushTok, "missing_pat", "🚨【哨兵看门狗配置缺失】未读取到 GITHUB_PAT",
      "检测时间：" + info.bjStr + " 北京时间<br>Google Sheet Config 表中 GITHUB_PAT 为空，看门狗无法巡检或派发云端监控任务，请立即核查！");
    return;
  }

  const props = PropertiesService.getScriptProperties();
  const nowMs = Date.now();

  // 非活跃窗（周末与美东夜间）每 60 分钟派发巡检一次即可
  if (!info.isActive) {
    const lastIdleMs = Number(props.getProperty("WD_LAST_IDLE_DISPATCH_MS") || "0");
    if (nowMs - lastIdleMs < 55 * 60 * 1000) {
      return;
    }
  }

  wd_cancelStaleQueued_(pat, WD_MONITOR_REPO, WD_MONITOR_WF, 25);
  const res = wd_listRuns_(pat, WD_MONITOR_REPO, WD_MONITOR_WF, 20);
  if (!res.ok || !res.data) {
    wd_maybeRedAlert_(pushTok, "monitor_api_err", "🚨【哨兵监控异常】无法访问 GitHub Actions API",
      "检测时间：" + info.bjStr + " 北京时间<br>HTTP 状态：" + res.status + "，请检查 GITHUB_PAT 权限或有效期。");
    return;
  }

  const runs = res.data.workflow_runs || [];
  let hasInProgress = false;
  let hasFreshQueued = false;
  let lastSuccessMs = 0;
  let recentFailures = 0;
  let countedStreak = false;

  for (let i = 0; i < runs.length; i++) {
    const r = runs[i];
    const cMs = Date.parse(r.created_at || "");
    const uMs = Date.parse(r.updated_at || r.created_at || "");
    if (r.status === "in_progress") hasInProgress = true;
    if (r.status === "queued" && isFinite(cMs) && (nowMs - cMs) <= 25 * 60000) hasFreshQueued = true;
    if (r.status === "completed") {
      if (r.conclusion === "success" && !lastSuccessMs && isFinite(uMs)) {
        lastSuccessMs = uMs;
      }
      if (!countedStreak) {
        if (r.conclusion === "cancelled" || r.conclusion === "skipped") {
          continue;
        }
        if (r.conclusion === "failure" || r.conclusion === "timed_out" || r.conclusion === "startup_failure") {
          recentFailures++;
        } else if (r.conclusion === "success") {
          countedStreak = true;
        }
      }
    }
  }

  // 若未运行且无新鲜排队，立即直接派发绕开 GitHub cron 延迟
  if (!hasInProgress && !hasFreshQueued) {
    const dRes = wd_dispatchWorkflow_(pat, WD_MONITOR_REPO, WD_MONITOR_WF);
    if (!info.isActive && dRes.ok) {
      props.setProperty("WD_LAST_IDLE_DISPATCH_MS", String(nowMs));
    }
  }

  // 活跃窗（03:30–20:00 ET）严格监控是否断棒或连续失败 >=2 次（03:30-04:15 ET 启动缓冲期阈值放宽至 75 分钟）
  if (info.isActive) {
    const gapMins = lastSuccessMs ? Math.round((nowMs - lastSuccessMs) / 60000) : 999;
    const maxGapMins = (info.hm < 4 * 60 + 15) ? 75 : 45;
    const isBroken = gapMins > maxGapMins || recentFailures >= 2;
    if (isBroken) {
      props.setProperty("WD_MONITOR_BROKEN", "1");
      const reason = recentFailures >= 2
        ? "云端监控连续失败 " + recentFailures + " 次"
        : "距离上次成功运行已间隔 " + gapMins + " 分钟（超过 45 分钟阈值）";
      wd_maybeRedAlert_(
        pushTok,
        "monitor_down",
        "🚨【实时哨兵失联警报】" + (recentFailures >= 2 ? "连续执行失败" : "断棒超 45 分钟"),
        "当前时间：" + info.bjStr + " 北京时间<br>" +
        "异常原因：<b>" + reason + "</b><br>" +
        "自动处理：看门狗已强制尝试重新唤醒 monitor.yml，如持续报警请打开 GitHub Actions 检查报错。"
      );
    } else if (props.getProperty("WD_MONITOR_BROKEN") === "1") {
      props.deleteProperty("WD_MONITOR_BROKEN");
      props.deleteProperty("WD_ALERT_TS_monitor_down");
      wd_sendPush_(
        pushTok,
        "🟢【实时哨兵已恢复正常】",
        "<div style='font-family:sans-serif;font-size:14px;'>监控已恢复正常接力，最新一次成功运行距今仅 <b>" + gapMins + " 分钟</b>（" + info.bjStr + " 北京时间）。</div>"
      );
    }
  }
}

function wd_maybeRedAlert_(pushTok, key, title, bodyLinesHtml) {
  if (!pushTok) return;
  const props = PropertiesService.getScriptProperties();
  const propKey = "WD_ALERT_TS_" + key;
  const lastTs = Number(props.getProperty(propKey) || "0");
  const nowMs = Date.now();
  // 同类红警 2 小时内只发 1 次，避免刷屏
  if (nowMs - lastTs < 120 * 60 * 1000) return;
  const html = [
    "<div style='font-family:sans-serif;line-height:1.65;font-size:14px;'>",
    "<p style='color:#dc2626;font-weight:700;margin:0 0 8px;'>" + title + "</p>",
    "<div style='background:#fef2f2;border-left:3px solid #dc2626;padding:8px 10px;'>" + bodyLinesHtml + "</div>",
    "<p style='font-size:12.5px;margin-top:8px;opacity:0.8;'><a href='" + WD_DESK_URL + "'>🔗 打开生科标的研究台</a></p>",
    "</div>"
  ].join("");
  if (wd_sendPush_(pushTok, title, html)) {
    props.setProperty(propKey, String(nowMs));
  }
}

/**
 * 任务 2：每天北京时间 05:20（对应美东周二至周六 16:20 收盘后）准点唤醒研究台盘后同步
 */
function wd_triggerDailySync() {
  const info = wd_etNowInfo_();
  if (info.bjDay < 2 || info.bjDay > 6) return; // 仅美东周一~五收盘后（北京时间周二~六早晨）
  const cfg = wd_readConfig_();
  if (!cfg.GITHUB_PAT) return;

  wd_cancelStaleQueued_(cfg.GITHUB_PAT, WD_DESK_REPO, WD_DESK_WF, 25);
  const res = wd_listRuns_(cfg.GITHUB_PAT, WD_DESK_REPO, WD_DESK_WF, 3);
  const runs = (res.ok && res.data && res.data.workflow_runs) || [];
  const nowMs = Date.now();
  for (let i = 0; i < runs.length; i++) {
    const r = runs[i];
    const uMs = Date.parse(r.updated_at || r.created_at || "");
    if (r.status === "in_progress") return;
    if (r.status === "completed" && r.conclusion === "success" && isFinite(uMs) && (nowMs - uMs) < 3 * 3600000) {
      return; // 近 3 小时已成功运行过
    }
  }
  wd_dispatchWorkflow_(cfg.GITHUB_PAT, WD_DESK_REPO, WD_DESK_WF);
}

function wd_calcAllowedGapDays_(etDateStr, etDayIso) {
  let maxAllowGap = etDayIso === 1 ? 3 : 1;
  // 若昨日或前几日是 NYSE 休市日，动态顺延允许缓冲天数
  const baseMs = Date.parse(etDateStr + "T00:00:00Z");
  if (isFinite(baseMs)) {
    for (let d = 1; d <= 3; d++) {
      const prevStr = new Date(baseMs - d * 86400000).toISOString().slice(0, 10);
      if (WD_NYSE_HOLIDAYS[prevStr]) {
        maxAllowGap += 1;
      }
    }
  }
  return maxAllowGap;
}

/**
 * 任务 3：每天北京时间 07:50 核查研究台最新日线日期与同步结果；停更自动补跑并发红警
 */
function wd_checkDataFreshness() {
  const info = wd_etNowInfo_();
  if (info.bjDay < 2 || info.bjDay > 6) return;
  const etTodayStr = info.etDateStr;
  if (WD_NYSE_HOLIDAYS[etTodayStr]) return; // 美股法定休市日跳过
  const cfg = wd_readConfig_();
  const pat = cfg.GITHUB_PAT;
  const pushTok = cfg.PUSHPLUS_TOKEN;
  const pxDate = cfg.DESK_LAST_PX_DATE || "";

  // 北京时间周二~六 07:50 对应美东周一~五 18:50/19:50（当晚已收盘），预期最新交易日即为当前美东日期
  const etDayIso = Number(Utilities.formatDate(new Date(), "America/New_York", "u"));
  let staleDays = 99;
  if (pxDate && /^\d{4}-\d{2}-\d{2}$/.test(pxDate)) {
    const pxMs = Date.parse(pxDate + "T00:00:00Z");
    const targetMs = Date.parse(etTodayStr + "T00:00:00Z");
    staleDays = Math.round((targetMs - pxMs) / 86400000);
  }

  let syncFailed = false;
  if (pat) {
    const res = wd_listRuns_(pat, WD_DESK_REPO, WD_DESK_WF, 2);
    const runs = (res.ok && res.data && res.data.workflow_runs) || [];
    if (runs.length && runs[0].status === "completed" && runs[0].conclusion !== "success") {
      syncFailed = true;
    }
  }

  const maxAllowGap = wd_calcAllowedGapDays_(etTodayStr, etDayIso);
  if (staleDays > maxAllowGap || syncFailed) {
    if (pat) wd_dispatchWorkflow_(pat, WD_DESK_REPO, WD_DESK_WF);
    wd_maybeRedAlert_(
      pushTok,
      "desk_stale",
      "🚨【研究台数据停更警报】" + (syncFailed ? "盘后同步任务报错" : "行情已滞后 (" + (pxDate || "未知") + ")"),
      "检测时间：" + info.bjStr + "<br>" +
      "研究台最近行情日：<b>" + (pxDate || "缺失") + "</b>（预期最新：" + etTodayStr + "）<br>" +
      "盘后状态：" + (syncFailed ? "daily_sync.yml 最近一次执行失败" : "日线连续未推新") + "<br>" +
      "自动处理：看门狗已立即补触发一次 daily_sync.yml，请于 10 分钟后刷新网页或检查报错。"
    );
  }
}

/**
 * 任务 4：每天北京时间 08:30 固定发 3 行极简早安体检简报（消除“蒙在鼓里”）
 */
function wd_sendMorningHealthBrief() {
  const cfg = wd_readConfig_();
  const pat = cfg.GITHUB_PAT;
  const pushTok = cfg.PUSHPLUS_TOKEN;
  if (!pushTok) return;

  const info = wd_etNowInfo_();
  const nowMs = Date.now();
  const dayAgoMs = nowMs - 24 * 3600 * 1000;

  let monTotal24 = 0;
  let monOk24 = 0;
  let monApiOk = false;
  if (pat) {
    for (let page = 1; page <= 2; page++) {
      const mRes = wd_ghFetch_(
        pat,
        "/repos/" + WD_MONITOR_REPO + "/actions/workflows/" + WD_MONITOR_WF + "/runs?per_page=100&page=" + page,
        "get"
      );
      if (!mRes.ok || !mRes.data || !mRes.data.workflow_runs) break;
      monApiOk = true;
      const runs = mRes.data.workflow_runs;
      if (!runs.length) break;
      let hasOlderThan24h = false;
      for (let i = 0; i < runs.length; i++) {
        const r = runs[i];
        const cMs = Date.parse(r.created_at || "");
        if (!isFinite(cMs)) continue;
        if (cMs < dayAgoMs) {
          hasOlderThan24h = true;
          continue;
        }
        if (r.status === "completed") {
          monTotal24++;
          if (r.conclusion === "success") monOk24++;
        }
      }
      if (hasOlderThan24h || runs.length < 100) break;
    }
  }

  let syncTxt = cfg.DESK_SYNC_STATUS || "未知";
  if (pat) {
    const dRes = wd_listRuns_(pat, WD_DESK_REPO, WD_DESK_WF, 2);
    const dr = (dRes.ok && dRes.data && dRes.data.workflow_runs) || [];
    if (dr.length) {
      syncTxt = dr[0].status === "completed" ? (dr[0].conclusion === "success" ? "成功 ✓" : "失败(" + dr[0].conclusion + ") ✗") : dr[0].status;
    }
  }

  const pxDate = cfg.DESK_LAST_PX_DATE || "缺失";
  const etDayIso = Number(Utilities.formatDate(new Date(), "America/New_York", "u"));
  let pxFresh = false;
  if (/^\d{4}-\d{2}-\d{2}$/.test(pxDate)) {
    const pxMs = Date.parse(pxDate + "T00:00:00Z");
    const targetMs = Date.parse(info.etDateStr + "T00:00:00Z");
    const staleDays = Math.round((targetMs - pxMs) / 86400000);
    const allowGap = wd_calcAllowedGapDays_(info.etDateStr, etDayIso) + (etDayIso >= 6 ? 2 : 0);
    pxFresh = staleDays <= allowGap;
  }
  const radarHp = cfg.DESK_RADAR_HEALTH || "—";
  const isHealthy = monApiOk && monOk24 > 0 && !/失败|failure|timed_out/i.test(syncTxt) && pxDate !== "缺失" && pxFresh;
  const headIcon = isHealthy ? "🟢" : "🚨";
  const title = headIcon + "【生科系统早安体检】" + (isHealthy ? "全部正常 · 行情至 " + pxDate : "发现异常请排查");

  const macroPulse = cfg.MACRO_MARKET_PULSE || "";
  const macroNext = cfg.MACRO_NEXT_EVENTS || "";
  const macroItemsHtml = [];
  if (macroPulse) macroItemsHtml.push("<li>市场水位：<b>" + macroPulse + "</b></li>");
  if (macroNext) macroItemsHtml.push("<li>近期宏观：" + macroNext + "</li>");

  const html = [
    "<div style='font-family:sans-serif;line-height:1.7;font-size:14px;'>",
    "<p style='margin:0 0 6px;'><b>" + title + "</b>（" + info.bjStr + "）</p>",
    "<ul style='padding-left:18px;margin:4px 0;'>",
    "<li>7×24 哨兵：过去 24h 成功 <b>" + monOk24 + "/" + monTotal24 + "</b> 轮" + (monApiOk ? "" : "（API 异常）") + "</li>",
    "<li>研究台盘后：" + syncTxt + " · 日线至 <b>" + pxDate + "</b> · 上次运行 " + (cfg.DESK_LAST_RUN_AT || "—") + "</li>",
    "<li>竞品官网/探针：<b>" + radarHp + "</b> 在线</li>",
    macroItemsHtml.join(""),
    "</ul>",
    "<p style='font-size:12px;color:#64748b;margin-top:6px;'>💡 每日 08:30 固定发出；若某日未收到本消息即代表调度中断。<br><a href='" + WD_DESK_URL + "'>🔗 打开生科标的研究台</a></p>",
    "</div>"
  ].join("");

  wd_sendPush_(pushTok, title, html);
}
