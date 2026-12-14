const $ = (id) => document.getElementById(id);
const browserUA = navigator.userAgent;
let poller = null;
let currentRunning = false;

function countLines(value) {
  return value.split(/\r?\n/).filter(x => x.trim() && !x.trim().startsWith("#")).length;
}
function updateCounts() {
  $("url-count").textContent = `${countLines($("urls").value)} 条`;
  $("proxy-count").textContent = `${countLines($("proxies").value)} 条`;
}
$("urls").addEventListener("input", updateCounts);
$("proxies").addEventListener("input", updateCounts);
updateCounts();

function setRunning(running) {
  currentRunning = running;
  $("start-btn").disabled = running;
  $("stop-btn").disabled = !running;
  $("status-message").textContent = running ? "测试进行中…" : $("status-message").textContent;
}
function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
function maskProxy(proxy) {
  // 页面隐藏代理认证密码；下载的原始结果仍保留完整代理地址。
  return String(proxy).replace(/(\/\/[^:/@\s]+):([^@\s]+)@/, "$1:••••@");
}
function renderResults(results) {
  const body = $("result-body");
  if (!results || !results.length) {
    body.innerHTML = '<tr><td colspan="5" class="empty">暂无测试结果</td></tr>';
    return;
  }
  body.innerHTML = results.map((r, i) => `
    <tr>
      <td>${i + 1}</td>
      <td class="proxy-cell" title="${escapeHtml(r.proxy)}">${escapeHtml(maskProxy(r.proxy))}</td>
      <td><b>${r.success_count}</b> / ${r.total}</td>
      <td>${Number(r.avg_time).toFixed(3)}s</td>
      <td>${r.success ? '<span class="pill good">全部成功</span>' : '<span class="pill bad">未全部成功</span>'}</td>
    </tr>`).join("");
}
async function refreshStatus() {
  try {
    const response = await fetch("/api/status", {cache: "no-store"});
    if (response.status === 401) { location.href = "/login"; return; }
    const data = await response.json();
    $("stat-total").textContent = data.total_proxies || 0;
    $("stat-done").textContent = data.completed_proxies || 0;
    $("stat-success").textContent = data.success_count || 0;
    $("stat-urls").textContent = data.total_urls || 0;
    const total = data.total_proxies || 0;
    const done = data.completed_proxies || 0;
    const pct = total ? Math.min(100, done / total * 100) : 0;
    $("progress-bar").style.width = `${pct}%`;
    $("progress-text").textContent = `${done} / ${total} (${pct.toFixed(1)}%)`;
    $("status-message").textContent = data.message || "等待开始";
    renderResults(data.results);
    setRunning(!!data.running);
    const hasRun = !!data.run_id;
    for (const id of ["download-success", "download-results"]) {
      $(id).classList.toggle("disabled", !hasRun);
      $(id).href = hasRun ? `/api/download/${id === "download-success" ? "success.txt" : "results.txt"}` : "#";
    }
    if (!data.running && poller) {
      clearInterval(poller);
      poller = null;
    }
  } catch (e) {
    $("status-message").textContent = "状态获取失败，稍后自动重试";
  }
}
$("start-btn").addEventListener("click", async () => {
  const payload = {
    urls: $("urls").value,
    proxies: $("proxies").value,
    user_agent: $("user-agent").value,
    browser_ua: browserUA,
    referer: $("referer").value,
    origin: $("origin").value,
    cookie: $("cookie").value,
    custom_headers: $("custom-headers").value,
    timeout: $("timeout").value,
    max_workers: $("workers").value,
    max_mb: $("max-mb").value,
    allow_redirects: $("redirects").checked
  };
  $("start-btn").disabled = true;
  try {
    const response = await fetch("/api/start", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": window.APP_CSRF},
      body: JSON.stringify(payload)
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "启动失败");
    $("status-message").textContent = "任务已启动";
    await refreshStatus();
    if (!poller) poller = setInterval(refreshStatus, 1000);
  } catch (e) {
    alert(e.message);
    $("start-btn").disabled = false;
  }
});
$("stop-btn").addEventListener("click", async () => {
  $("stop-btn").disabled = true;
  try {
    const response = await fetch("/api/stop", {method:"POST", headers:{"X-CSRF-Token":window.APP_CSRF}});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "停止失败");
    $("status-message").textContent = "正在停止…";
  } catch (e) { alert(e.message); }
});
$("clear-btn").addEventListener("click", () => {
  if (currentRunning) return alert("请先停止当前任务，再清空页面结果。");
  $("result-body").innerHTML = '<tr><td colspan="5" class="empty">暂无测试结果</td></tr>';
  $("stat-total").textContent = $("stat-done").textContent = $("stat-success").textContent = $("stat-urls").textContent = "0";
  $("progress-bar").style.width = "0%";
  $("progress-text").textContent = "0 / 0";
  $("status-message").textContent = "页面结果已清空；历史文件未删除";
});
refreshStatus();


// 栏目切换：两个检测流程共用同一页面，但任务状态相互独立。
let proxyCheckPoller = null;
let proxyCheckRunning = false;
document.querySelectorAll(".mode-tab").forEach(button => {
  button.addEventListener("click", () => {
    const mode = button.dataset.mode;
    document.querySelectorAll(".mode-tab").forEach(item => item.classList.toggle("active", item === button));
    $("live-panel").hidden = mode !== "live";
    $("proxy-panel").hidden = mode !== "proxy";
    if (mode === "proxy") {
      refreshProxyCheckStatus();
      if (proxyCheckRunning && !proxyCheckPoller) proxyCheckPoller = setInterval(refreshProxyCheckStatus, 1000);
    }
  });
});

function updateCheckProxyCount() {
  $("check-proxy-count").textContent = `${countLines($("check-proxies").value)} 条`;
}
$("check-proxies").addEventListener("input", updateCheckProxyCount);
updateCheckProxyCount();

function renderProxyCheckResults(results) {
  const body = $("check-result-body");
  if (!results || !results.length) {
    body.innerHTML = '<tr><td colspan="8" class="empty">暂无检测结果</td></tr>';
    return;
  }
  body.innerHTML = results.map((r, i) => {
    const location = [r.country, r.region, r.city].filter(Boolean).join(" / ") || "—";
    const provider = r.isp || r.organization || "—";
    const providerDetails = [r.organization, r.asn].filter(Boolean).join(" | ");
    const ipType = r.success ? (r.ip_type || "未知") : "—";
    return `
    <tr>
      <td>${i + 1}</td>
      <td class="proxy-cell" title="${escapeHtml(r.proxy)}">${escapeHtml(maskProxy(r.proxy))}</td>
      <td>${r.success ? escapeHtml(r.exit_ip) : "—"}</td>
      <td title="${escapeHtml(r.country_code || "")}">${r.success ? escapeHtml(location) : "—"}</td>
      <td title="${escapeHtml(providerDetails)}">${r.success ? escapeHtml(provider) : "—"}</td>
      <td>${escapeHtml(ipType)}</td>
      <td>${Number(r.latency || 0)}ms</td>
      <td>${r.success ? '<span class="pill good">有效</span>' : `<span class="pill bad" title="${escapeHtml(r.error || "")}">无效：${escapeHtml(r.error || "检测失败")}</span>`}</td>
    </tr>`;
  }).join("");
}

async function refreshProxyCheckStatus() {
  try {
    const response = await fetch("/api/proxy-check/status", {cache:"no-store"});
    if (response.status === 401) { location.href = "/login"; return; }
    const data = await response.json();
    const total = data.total || 0;
    const done = data.completed || 0;
    const success = data.success_count || 0;
    const pct = total ? Math.min(100, done / total * 100) : 0;
    $("check-stat-total").textContent = total;
    $("check-stat-done").textContent = done;
    $("check-stat-success").textContent = success;
    $("check-stat-failed").textContent = Math.max(0, done - success);
    $("check-progress-bar").style.width = `${pct}%`;
    $("check-progress-text").textContent = `${done} / ${total} (${pct.toFixed(1)}%)`;
    $("check-status-message").textContent = data.message || "等待开始";
    renderProxyCheckResults(data.results);
    proxyCheckRunning = !!data.running;
    if ((proxyCheckRunning || Number(data.geo_pending) > 0) && !proxyCheckPoller) {
      proxyCheckPoller = setInterval(refreshProxyCheckStatus, 1000);
    }
    $("check-start-btn").disabled = proxyCheckRunning;
    $("check-stop-btn").disabled = !proxyCheckRunning;
    const hasRun = !!data.run_id;
    for (const [id, kind] of [["check-download-success","success.txt"],["check-download-results","results.txt"]]) {
      $(id).classList.toggle("disabled", !hasRun);
      $(id).href = hasRun ? `/api/proxy-check/download/${kind}` : "#";
    }
    if (!proxyCheckRunning && !(Number(data.geo_pending) > 0) && proxyCheckPoller) {
      clearInterval(proxyCheckPoller);
      proxyCheckPoller = null;
    }
  } catch (e) {
    $("check-status-message").textContent = "状态获取失败，稍后重试";
  }
}

$("check-start-btn").addEventListener("click", async () => {
  const payload = {
    proxies: $("check-proxies").value,
    timeout: $("check-timeout").value,
    max_workers: $("check-workers").value
  };
  $("check-start-btn").disabled = true;
  try {
    const response = await fetch("/api/proxy-check/start", {
      method:"POST",
      headers:{"Content-Type":"application/json","X-CSRF-Token":window.APP_CSRF},
      body:JSON.stringify(payload)
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "启动失败");
    $("check-status-message").textContent = "任务已启动";
    await refreshProxyCheckStatus();
    if (!proxyCheckPoller) proxyCheckPoller = setInterval(refreshProxyCheckStatus, 1000);
  } catch (e) {
    alert(e.message);
    $("check-start-btn").disabled = false;
  }
});

$("check-stop-btn").addEventListener("click", async () => {
  $("check-stop-btn").disabled = true;
  try {
    const response = await fetch("/api/proxy-check/stop", {
      method:"POST", headers:{"X-CSRF-Token":window.APP_CSRF}
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "停止失败");
    $("check-status-message").textContent = "正在停止…";
  } catch (e) { alert(e.message); }
});

$("check-clear-btn").addEventListener("click", () => {
  if (proxyCheckRunning) return alert("请先停止当前任务，再清空页面结果。");
  $("check-result-body").innerHTML = '<tr><td colspan="5" class="empty">暂无检测结果</td></tr>';
  $("check-stat-total").textContent = $("check-stat-done").textContent = $("check-stat-success").textContent = $("check-stat-failed").textContent = "0";
  $("check-progress-bar").style.width = "0%";
  $("check-progress-text").textContent = "0 / 0";
  $("check-status-message").textContent = "页面结果已清空；历史文件未删除";
});
